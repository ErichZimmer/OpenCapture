"""
Control one capture from a validated plan and independently polled streams.

AcquisitionController owns the worker, host lock and run-ID-scoped intents.
Adapters return promptly from polls and bound their own device I/O. The
device worker owns acquisition. A single writer publishes frames in
order while the worker services the synchronizer. Consumers read frozen
snapshots.
"""

import multiprocessing
import signal
import threading
from bisect import bisect_left, bisect_right
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from inspect import signature
from pathlib import Path
from time import monotonic, perf_counter, perf_counter_ns, sleep
from typing import Protocol
from uuid import uuid4

import numpy as np
from filelock import Timeout

from .dataset import RunDataset
from .experiment import require_saved_synchronizer
from .host import capture_host_lock, start_device_operation
from .opensync_adapter import finite_waveform
from .validation import ProjectError, settings_changes


QUIESCENT = ('IDLE', 'ABORTED')
MAX_PENDING_FRAMES_PER_CAMERA = 32
MAX_QUEUED_WRITES = 64
DEFAULT_DRAIN_TIMEOUT = 5.0

_writer_dataset: RunDataset


@dataclass(frozen=True)
class Frame:
    sample: int | None
    role: str | None
    pixels: np.ndarray
    device_frame_id: int | None = None
    device_timestamp_ticks: int | None = None
    trigger_window_ns: tuple[int, int] | None = None
    timing_error: str | None = None


class StreamEvent(Enum):
    OVERTRIGGER = 'overtrigger'
    OVERFLOW = 'overflow'
    INPUT_GAP = 'input_gap'
    DISCONNECTED = 'disconnected'
    DRAINED = 'drained'


class CameraStream(Protocol):
    """
    Own one assigned camera until close. arm returns when ready.

    read_event returns a pending camera fault event, or None. Fault
    notifications must stay readable even when frame reads are paused.
    read returns the next owned array or ordered event, or None while waiting.
    A stream with blocking SDK reads can provide begin_read(), which
    returns a Future for one read. The controller collects that result
    before issuing another read, requesting a cutoff, or closing.
    finish releases buffered frames. It can return the final acquisition
    order if the stream knows how many exposures it has already accepted.
    DRAINED seals both producers: all frames have
    arrived and any remaining diagnostics are available through read_event.
    Streams that need a transfer grace may implement finish_by(deadline).
    This monotonic settlement time precedes the controller failure deadline.
    Report buffer loss with OVERFLOW. Raise when the stream disconnects.
    close is idempotent and can be retried after the worker exits.
    A camera-local counter cannot locate an edge that missed its input.
    Such streams set requires_complete_sequence. A frame with unknown
    identity remains unpaired. A trigger_window_ns brackets the trigger
    on the host performance clock for comparison across camera streams.
    """

    slot: str
    serial: str

    def arm(self) -> None: ...

    def read_event(self) -> StreamEvent | None: ...

    def read(self) -> Frame | StreamEvent | None: ...

    def finish(self) -> int | None: ...

    def close(self) -> None: ...


class CaptureDevices(Protocol):
    """
    Own the synchronizer connection and open a stream for each assignment.

    The factory opens the requested device. program receives the resolved
    plan while quiescent. status returns an observed firmware state.
    start and stop each issue one command, without assuming its outcome.
    start can return the host performance-clock timestamp in nanoseconds
    just after transmitting the command and before reading its reply.
    close is idempotent and can be retried after the worker exits. It may
    return the terminal status observed while disarming the owned device.
    """

    def status(self) -> str: ...

    def program(self, plan: dict) -> None: ...

    def open_camera(self, camera: dict) -> CameraStream: ...

    def start(self) -> int | None: ...

    def stop(self) -> None: ...

    def close(self) -> str | None: ...


@dataclass(frozen=True)
class CameraCounts:
    slot: str
    serial: str
    expected: int
    received: int
    saved: int
    overtriggers: int


@dataclass(frozen=True)
class RunSnapshot:
    run_id: str
    state: str
    outcome: str | None
    completed_samples: int
    samples: int
    output_directory: str | None
    device_status: str | None
    stop_requested: bool
    abort_source: str | None
    cameras: tuple[CameraCounts, ...]
    faults: tuple[str, ...]
    terminal_confirmed: bool
    cleanup_required: bool
    report_pending: bool
    first_image: str | None
    frames_pending: bool = False


@dataclass
class _Camera:
    slot: str
    serial: str
    expected: int
    stream: CameraStream | None = None
    received: int = 0
    saved: int = 0
    saved_through: int = 0
    overtriggers: int = 0
    drained: bool = True
    frames_ended: bool = False
    arming: Future | None = None
    cutoff: Future | None = None
    reading: Future | None = None
    read_deadline: float | None = None
    finish_requested: bool = False
    buffered_through: int | None = None
    cutoff_started: bool = False
    cutoff_failed_at: float | None = None
    pending: deque[tuple[int, Frame]] = field(default_factory=deque)
    trigger_windows: deque[tuple[int, int] | None] = field(default_factory=deque)
    last_matched_window: tuple[int, int] | None = None

    @property
    def retention_full(self):
        return len(self.pending) >= MAX_PENDING_FRAMES_PER_CAMERA

    def counts(self):
        return CameraCounts(
            self.slot,
            self.serial,
            self.expected,
            self.received,
            self.saved,
            self.overtriggers,
        )

    def poll_frame(self, timeout):
        begin = getattr(self.stream, 'begin_read', None)
        if begin is None:
            return self.stream.read()

        if self.reading is None:
            self.reading = begin()
            self.read_deadline = monotonic() + timeout

        done, _ = wait([self.reading], timeout=0.001)
        if not done:
            if monotonic() >= self.read_deadline:
                raise TimeoutError('Camera frame read is still pending.')
            return None

        result, self.reading = self.reading, None
        return result.result()


@dataclass
class _FrameWrite:
    camera: _Camera
    order: int
    frame: Frame
    future: Future | None = None

    def identity(self):
        return {
            'camera_slot': self.camera.slot,
            'acquisition_order': self.order,
            'sample': None,
            'exposure_role': None,
            'device_frame_id': self.frame.device_frame_id,
            'device_timestamp_ticks': self.frame.device_timestamp_ticks,
        }


def _timestamp():
    return datetime.now(timezone.utc).isoformat()


def _serve_writer(connection, dataset):
    global _writer_dataset

    # The CLI translates console interrupts into a single stop intent.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _writer_dataset = dataset

    last_progress = perf_counter()

    def row_completed():
        nonlocal last_progress
        now = perf_counter()
        if now - last_progress >= 0.05:
            connection.send(None)
            last_progress = now

    def send_allocation(allocated):
        connection.send(allocated)
        # The parent must hold its own descriptor before any further
        # filesystem call can stall and cause this process to be stopped.
        connection.recv()

    with connection:
        connection.send(None)
        while True:
            try:
                operation, args, kwargs = connection.recv()
            except EOFError:
                return

            if operation in (
                _indexed_samples,
                _publish_confirmed_index,
                _recover_index,
                _discard_frame_copies,
            ):
                kwargs['progress'] = row_completed
            elif operation is _allocate_dataset:
                kwargs['on_allocate'] = send_allocation

            try:
                value = operation(*args, **kwargs)
            except Exception as error:
                connection.send((False, str(error) or type(error).__name__))
            else:
                connection.send((True, value))


class _WriterDisconnected(ConnectionError):
    pass


class _DatasetWriter:
    """
    Serialize dataset requests over one connection to a killable process.

    The transport thread keeps large pixel transfers off the device worker.
    Only the child writes files. Its exit confirms the end of all writes.
    """

    def __init__(self, dataset):
        context = multiprocessing.get_context('spawn')
        self.connection, child = context.Pipe()
        self.process = context.Process(target=_serve_writer, args=(child, dataset))
        self.transport = ThreadPoolExecutor(max_workers=1)
        self.last_index_progress = 0.0
        self.allocated_dataset = None

        try:
            self.process.start()
        except BaseException:
            self.connection.close()
            self.transport.shutdown(wait=False)
            raise
        finally:
            child.close()

    def wait_ready(self):
        try:
            if not self.connection.poll(10):
                raise RuntimeError('Frame writer did not become ready.')
            self.connection.recv()
        except (EOFError, OSError) as error:
            message = 'Dataset writer disconnected before it was ready.'
            raise _WriterDisconnected(message) from error

    def exchange(self, operation, args, kwargs):
        try:
            self.connection.send((operation, args, kwargs))
            reply = self.connection.recv()
            while reply is None or isinstance(reply, RunDataset):
                if reply is None:
                    self.last_index_progress = perf_counter()
                else:
                    self.allocated_dataset = reply
                    self.connection.send(None)

                reply = self.connection.recv()

            ok, value = reply
        except (EOFError, OSError) as error:
            raise _WriterDisconnected('Lost the dataset writer connection.') from error

        if not ok:
            raise RuntimeError(value)

        return value

    def submit(self, operation, *args, **kwargs):
        return self.transport.submit(self.exchange, operation, args, kwargs)

    def close(self, terminate, timeout):
        if self.process is None:
            return

        if not terminate and self.process.is_alive():
            # With all exchanges acknowledged, EOF asks the child to exit.
            self.connection.close()
            self.process.join(timeout)

        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(timeout)
        if self.process.is_alive():
            raise RuntimeError('Dataset writer exit could not be confirmed.')

        self.transport.shutdown(wait=False, cancel_futures=True)
        self.connection.close()
        self.process.close()
        self.process = None


def _allocate_dataset(plan, roots, image_layout, allocation_id, *, on_allocate=None):
    global _writer_dataset

    _writer_dataset = RunDataset(
        plan,
        roots,
        image_layout,
        initialize_images=False,
        on_allocate=on_allocate,
        allocation_id=allocation_id,
    )
    return _writer_dataset


def _initialize_images():
    _writer_dataset.initialize_images()


def _allocation_identity():
    return _writer_dataset.verify_directory()


def _reclaim_staging():
    _writer_dataset.reclaim_staging()


def _write_frame(pixels, identity):
    return _writer_dataset.save_frame(pixels, **identity)


def _prepare_confirmed_frame(slot, order):
    _writer_dataset.prepare_confirmed_frame(slot, order)


def _indexed_samples(through, progress=None):
    return _writer_dataset.complete_samples(through, progress)


def _publish_confirmed_index(samples, progress=None):
    return _writer_dataset.publish_confirmed_index(samples, progress)


def _discard_frame_copies(copies, confirmed, progress=None):
    failed = set()
    first_error = None
    for slot, order in copies:
        try:
            _writer_dataset.discard_frame_copy(slot, order, confirmed=confirmed)
        except OSError as error:
            failed.add((slot, order))
            if first_error is None:
                first_error = f'{slot}/{order}: {error}'

        if progress is not None:
            progress()

    return failed, first_error


def _recover_index(outstanding, progress=None):
    counts = _writer_dataset.reconcile_writes(outstanding, progress)
    return *counts, _writer_dataset.first_image


def _write_metadata(name, document):
    _writer_dataset.write_yaml(name, document)


def _report_matches(report):
    return _writer_dataset.report_matches(report)


class _Run:
    def __init__(self, run_id, plan, controller):
        self.run_id = run_id
        self.plan = plan
        self.controller = controller
        self.document = plan.as_dict()
        self.capture = self.document['capture']
        self.stop_on_frame_fault = self.capture['on_overtrigger'] == 'stop'
        self.roles = self.document['sequence']['frame_roles']

        events = self.document['sequence']['events_per_sample']
        camera_edges = [event['offset_us'] for event in events if event['camera_outputs']]
        first_edge_us = min(camera_edges)
        self.role_offsets_ns = [(edge - first_edge_us) * 1000 for edge in camera_edges]
        waveform = finite_waveform(self.document)
        self.first_edge_ns = (waveform.event_shift_us + first_edge_us) * 1000
        last_edge_us = waveform.event_shift_us + max(camera_edges)
        remaining_us = waveform.end_us - last_edge_us

        self.cameras = [
            _Camera(row['alias'], row['serial'], row['expected_frames'])
            for row in self.document['cameras']
        ]

        self.stop_requested = threading.Event()
        self.cancel_preparation = threading.Event()
        self.devices: CaptureDevices | None = None
        self.opening = None
        self.unclosed_devices = []
        self.close_futures = {}
        self.drain_deferred = False
        self.source_quiet = False
        self.dataset = None
        self.dataset_closed = False
        self.report_pending = False
        self.first_image = None

        self.state = 'Preparing'
        self.timestamps = {'Preparing': _timestamp()}
        self.outcome = None
        self.faults = []
        self.apply_log = []
        self.diagnostics = {}

        self.first_status = None
        self.status = None
        self.abort_source = None
        self.started = False
        self.stop_needed = False
        self.stop_sent = False
        self.terminal = False

        self.requires_complete_sequence = False
        self.unverified_slots = set()
        self.sample_end_times_ns = []
        self.sample_start_windows = []
        self.last_quiet_ns = None
        self.software_start_sent = False
        self.prestart_quiet_queries = []
        self.last_active_query_ns = None
        self.status_lost = False
        self.first_waveform_ns = None
        self.terminal_observed_ns = None
        self.terminal_drain_deadline = None
        self.previous_trigger_end_ns = None
        self.previous_sample_window = None
        sync_profile = self.document['opensync']['profile']
        drift = sync_profile.get('clockDriftPpm')
        if controller.capture_source == 'hardware':
            require_saved_synchronizer(self.document)
            if drift is None:
                message = (
                    'Qualify the OpenSync to host period tolerance (ppm) '
                    'in the synchronizer profile before capture.'
                )
                raise ProjectError(message)

        self.period_tolerance = drift / 1_000_000 if drift is not None else 0.0
        self.waveform_tail_ns = remaining_us * 1000 * (1 + self.period_tolerance)
        self.match_through = self.capture['samples']
        self.matched = 0
        self.completed = 0

        self.writer = None
        self.writer_closing = False
        self.writer_expired = False
        self.writer_restarted = False
        self.write_failed = False
        self.index_pending = False
        self.failed_identities = []
        self.failed_frames = []
        self.frame_copies = set()
        self.writes = deque()
        self.last_write_progress = None

    def snapshot(self):
        folder = str(self.dataset.folder) if self.dataset else None
        owns_host = self.controller._active is self and self.controller.host.is_locked

        completed = self.completed
        if self.state != 'Finalized' and not self.requires_complete_sequence:
            saved_through = min(camera.saved_through for camera in self.cameras)
            completed = min(self.matched, saved_through // len(self.roles))

        return RunSnapshot(
            self.run_id,
            self.state,
            self.outcome,
            completed,
            self.capture['samples'],
            folder,
            self.status,
            self.stop_requested.is_set(),
            self.abort_source,
            tuple(camera.counts() for camera in self.cameras),
            tuple(self.faults),
            self.terminal,
            self.state == 'Finalized' and owns_host,
            self.state == 'Finalized' and (self.report_pending or self.index_pending),
            self.first_image,
            self.index_pending,
        )

    def report(self):
        snapshot = self.snapshot()
        return {
            'schema_version': 1,
            'run_id': self.run_id,
            'capture_source': self.controller.capture_source,
            'opensync_apply': self.apply_log,
            'camera_diagnostics': self.diagnostics,
            'state': self.state,
            'outcome': self.outcome,
            'completed_samples': self.completed,
            'samples': snapshot.samples,
            'cameras': {item.slot: asdict(item) for item in snapshot.cameras},
            'timestamps': self.timestamps.copy(),
            'started': self.started,
            'first_device_status': self.first_status,
            'last_device_status': self.status,
            'terminal_confirmed': self.terminal,
            'stop_requested': self.stop_requested.is_set(),
            'abort_source': self.abort_source,
            'faults': self.faults.copy(),
            'experiment': 'experiment.yaml',
            'frame_index': 'frames.csv',
        }

    def transition(self, state):
        self.state = state
        self.timestamps[state] = _timestamp()

        self.controller._publish(self.snapshot())

    def fault(self, message, *, stop=True):
        if message not in self.faults:
            self.faults.append(message)
        self.stop_needed |= stop

    def observe(self):
        before_query = perf_counter_ns()
        status = self.devices.status()
        if not isinstance(status, str) or not status:
            raise ValueError('Missing synchronizer status.')

        self.status = status
        if self.first_status is None:
            self.first_status = self.status
            if status in QUIESCENT:
                self.last_quiet_ns = before_query
        return self.status

    def submit_frame(self, write):
        write.future = self.writer.submit(
            _write_frame,
            write.frame.pixels,
            write.identity(),
        )

        if not self.writes:
            self.last_write_progress = perf_counter()
        self.writes.append(write)

    def collect_writes(self):
        if self.writer_expired:
            return

        while self.writes and self.writes[0].future.done():
            write = self.writes[0]
            try:
                path = write.future.result()
            except _WriterDisconnected as error:
                self.fault(str(error))
                self.writer_expired = True
                return
            except Exception as error:
                self.fault(f'{write.camera.slot} write failed at frame {write.order}: {error}')
                self.write_failed = True
                if len(self.failed_frames) >= MAX_QUEUED_WRITES:
                    # Leave this array in the write queue and backpressure the cameras.
                    self.writer_expired = True
                    return

                self.failed_identities.append(write.identity())
                self.failed_frames.append(write)
            else:
                write.camera.saved += 1
                if write.order == write.camera.saved_through + 1:
                    write.camera.saved_through = write.order

                if self.first_image is None and path is not None:
                    self.first_image = str(path)

            self.writes.popleft()
            self.last_write_progress = perf_counter()

        if self.writes:
            elapsed = perf_counter() - self.last_write_progress
            if elapsed >= self.controller.write_timeout:
                self.fault('Writer deadline expired without a completed frame.')
                self.writer_expired = True

    def check_trigger_windows(self, phase):
        windows = [camera.trigger_windows[phase] for camera in self.cameras]
        if not any(windows):
            if phase == 0 and self.requires_complete_sequence:
                self.sample_start_windows.append(None)
            return False
        if not all(windows):
            raise ValueError('Missing camera timing evidence for a common sample.')

        earliest = max(start for start, end in windows)
        latest = min(end for start, end in windows)
        first_possible = min(start for start, end in windows)
        last_possible = max(end for start, end in windows)
        previous_end = self.previous_trigger_end_ns
        overlaps_previous = previous_end is not None and first_possible <= previous_end
        if earliest > latest or overlaps_previous:
            message = 'Camera timestamps do not identify a common, distinct sample trigger.'
            raise ValueError(message)

        if self.terminal_observed_ns is not None and last_possible > self.terminal_observed_ns:
            raise ValueError('Camera trigger was not confirmed before OpenSync stopped.')

        self.previous_trigger_end_ns = last_possible
        if phase:
            return True

        frequency = self.capture['repetition_frequency_hz']
        period = 1_000_000_000 / frequency if frequency else 0
        tolerance = period * self.period_tolerance
        first_sample = self.previous_sample_window is None
        if first_sample:
            if self.last_quiet_ns is None:
                raise ValueError('OpenSync clock enable was not confirmed.')

            warm_up = self.capture['warm_up_triggers'] or 0
            first_lead = self.first_edge_ns + warm_up * period
            first = self.last_quiet_ns + first_lead * (1 - self.period_tolerance)
            if first_possible < first:
                raise ValueError('Camera exposure precedes the first programmed trigger.')

            self.first_waveform_ns = first_possible - first_lead * (1 + self.period_tolerance)

        if not frequency or self.capture['samples'] == 1:
            lower = first if first_sample else previous_end
            self.sample_start_windows.append((lower, float('inf')))
            self.previous_sample_window = earliest, latest
            return True

        # Separate even the longest single interval from two short ones.
        separation = period - 3 * tolerance
        if any(2 * (end - start) >= separation for start, end in windows):
            raise ValueError('Camera timestamp uncertainty cannot distinguish adjacent samples.')

        if first_sample:
            next_trigger = first + period - tolerance
            if self.capture['start'] == 'software' and last_possible >= next_trigger:
                raise ValueError('The first sample could belong to a later trigger.')
            lower, upper = first, next_trigger
        else:
            # Propagate only between successive observations so a bounded
            # clock-rate difference can accumulate over a long sequence.
            start, end = self.previous_sample_window
            lower, upper = start + period - tolerance, end + period + tolerance
            earliest = max(earliest, lower)
            latest = min(latest, upper)
            if earliest > latest:
                message = 'Measured camera timing conflicts with the programmed sample period.'
                raise ValueError(message)

        self.sample_start_windows.append((lower, upper))
        self.previous_sample_window = earliest, latest
        return True

    def queue_pending(self):
        roles = len(self.roles)
        while self.matched < self.match_through:
            if any(len(camera.trigger_windows) < roles for camera in self.cameras):
                break

            try:
                measured = [self.check_trigger_windows(phase) for phase in range(roles)]
            except ValueError as error:
                self.match_through = self.matched
                self.fault(str(error))
                break

            self.matched += 1
            for camera in self.cameras:
                for _ in self.roles:
                    camera.last_matched_window = camera.trigger_windows.popleft()

            if all(measured) and len(self.sample_end_times_ns) == self.matched - 1:
                end_ns = self.previous_trigger_end_ns + self.waveform_tail_ns
                self.sample_end_times_ns.append(end_ns)

        if self.writer_expired or self.writer_closing:
            return

        for camera in self.cameras:
            while camera.pending:
                order, frame = camera.pending.popleft()
                self.submit_frame(_FrameWrite(camera, order, frame))

    def receive(self, camera, frame):
        camera.received += 1
        try:
            self.dataset.validate_pixels(camera.slot, frame.pixels)
        except ValueError as error:
            self.fault(f'{camera.slot} invalid frame {camera.received}: {error}')
            prefix = (camera.received - 1) // len(self.roles)
            self.match_through = min(self.match_through, prefix)
        else:
            camera.pending.append((camera.received, frame))

        provisional = getattr(camera.stream, 'requires_complete_sequence', False)
        if provisional or camera.received <= self.match_through * len(self.roles):
            camera.trigger_windows.append(frame.trigger_window_ns)

        if frame.timing_error:
            self.fault(f'{camera.slot} trigger timing conflict: {frame.timing_error}')

        if camera.received > camera.expected:
            self.fault(
                f'{camera.slot} supplied extra frames.',
                stop=self.stop_on_frame_fault,
            )
            return

        if provisional and frame.sample is None and frame.role is None:
            self.unverified_slots.add(camera.slot)
            offset = (camera.received - 1) // len(self.roles)
            self.match_through = min(self.match_through, offset)
            return

        offset, role_index = divmod(camera.received - 1, len(self.roles))
        sample = offset + 1
        role = self.roles[role_index]

        stopping = self.abort_source or self.stop_requested.is_set() or self.stop_sent
        # An interrupted exposure may carry either part of its identity.
        # A supplied index or role must still agree with the stream.
        needs_identity = not stopping and sample <= self.match_through
        check_sample = needs_identity or frame.sample is not None
        check_role = needs_identity or frame.role is not None
        wrong_sample = type(frame.sample) is not int or frame.sample != sample
        if (check_sample and wrong_sample) or (check_role and frame.role != role):
            message = (
                f'{camera.slot} frame {camera.received} supplied sample {frame.sample} '
                f'role {frame.role}, expected sample {sample} role {role}.'
            )
            self.fault(message)
            self.match_through = min(self.match_through, offset)
        elif stopping and (
            self.controller.capture_source == 'hardware' or frame.sample is None or frame.role is None
        ):
            self.match_through = min(self.match_through, offset)

    def camera_fault(self, camera, event, *, ordered):
        if event is StreamEvent.OVERTRIGGER:
            camera.overtriggers += 1
            message = f'{camera.slot} reported an overtrigger.'
            self.fault(message, stop=self.stop_on_frame_fault)
        elif event is StreamEvent.INPUT_GAP:
            message = f'{camera.slot} counted input edges without a frame.'
            self.fault(message, stop=self.stop_on_frame_fault)
        elif event is StreamEvent.OVERFLOW:
            self.fault(f'{camera.slot} reported buffer overflow.')
        elif event is StreamEvent.DISCONNECTED:
            self.fault(f'Basler {camera.serial} disconnected.')
        else:
            raise ValueError('Unknown camera stream event.')

        # Only an in-stream event establishes which frames preceded it.
        prefix = camera.received // len(self.roles) if ordered else self.matched
        self.match_through = min(self.match_through, prefix)

    @property
    def writer_full(self):
        return not self.writer_expired and len(self.writes) >= MAX_QUEUED_WRITES

    def stream_failed(self, camera, error):
        self.fault(f'{camera.slot} stream failed: {error}')

        # A failed poll does not seal the camera queue. Keep draining
        # until the stream confirms its end or the drain deadline expires.
        complete = camera.received // len(self.roles)
        self.match_through = min(self.match_through, complete)

    def poll_cameras(self, *, observe_device=False):
        packets = []
        budget = max(1, MAX_QUEUED_WRITES - len(self.writes))
        batch = min(16, max(1, budget // len(self.cameras)))

        for camera in self.cameras:
            if camera.drained or camera.stream is None:
                continue
            if camera.arming is not None or camera.cutoff is not None:
                continue

            reads = batch if observe_device else 1
            if self.writer_closing or self.writer_expired:
                available = MAX_PENDING_FRAMES_PER_CAMERA - len(camera.pending)
                reads = min(reads, max(0, available))
            elif self.writer_full:
                # Collect a grab that already owns a buffer so its camera
                # can accept a cutoff even while the writer is full.
                reads = int(camera.reading is not None)

            # Amortize serial status latency across ready grab results. During
            # drain, charge each read against the individual stream deadline.
            deadline = perf_counter() + 0.01 / len(self.cameras)
            for _ in range(max(1, reads)):
                packet = None
                try:
                    if reads and not camera.frames_ended:
                        packet = camera.poll_frame(self.controller.drain_timeout)
                    event = camera.stream.read_event()
                except Exception as error:
                    packets.append((camera, packet, error))
                    break

                packets.append((camera, packet, event))
                if not isinstance(packet, Frame) or event or packet.timing_error:
                    break
                if self.stop_requested.is_set() or perf_counter() >= deadline:
                    break

        frames = [packet for _, packet, _ in packets if isinstance(packet, Frame)]
        if observe_device:
            self.observe_execution(frames)

        for camera, packet, event in packets:
            if packet is StreamEvent.DRAINED:
                camera.frames_ended = True
                if not (self.terminal or self.stop_sent or self.abort_source):
                    self.fault(f'{camera.slot} ended before the synchronizer stopped.')
                complete = camera.received // len(self.roles)
                self.match_through = min(self.match_through, complete)
            elif isinstance(packet, Frame):
                self.receive(camera, packet)
                if self.terminal_drain_deadline is not None:
                    self.check_terminal_drain(camera, packet)
            elif packet is not None:
                self.camera_fault(camera, packet, ordered=True)

            if isinstance(event, Exception):
                self.stream_failed(camera, event)
            elif event is not None:
                self.camera_fault(camera, event, ordered=False)
            elif camera.frames_ended:
                camera.drained = True

        return bool(frames)

    def check_terminal_drain(self, camera, frame):
        if camera.buffered_through is not None:
            if camera.received <= camera.buffered_through:
                return
            prefix = camera.buffered_through // len(self.roles)
            self.match_through = min(self.match_through, prefix)

        window = frame.trigger_window_ns
        if (
            camera.received <= camera.expected
            and window
            and window[1] <= self.terminal_observed_ns
        ):
            return

        # A camera cutoff leaves a finite queue of accepted exposures.
        # Keep reading it even if timestamp evidence was lost. For streams
        # without a cutoff, finish() or the trigger time must bound input.
        if getattr(camera.stream, 'stop_accepting_triggers', None) is not None:
            if camera.cutoff_failed_at is None:
                return
            deadline = camera.cutoff_failed_at + self.controller.drain_timeout
        else:
            deadline = self.terminal_drain_deadline

        if monotonic() >= deadline:
            self.fault(f'{camera.slot} supplied frames past the terminal drain deadline.')
            camera.drained = True

    def finish_poll(self, received):
        self.queue_pending()
        self.collect_writes()
        if self.state != 'Finalized':
            self.controller._publish(self.snapshot())

        if self.writer_full:
            before = monotonic()
            wait([self.writes[0].future], timeout=0.005)
            sleep(0 if received else 0.005)
            return monotonic() - before

        sleep(0 if received else 0.005)
        return 0.0

    def finish_streams(self, transfer_deadline):
        for camera in self.cameras:
            if camera.drained or camera.arming is not None or camera.reading is not None:
                continue

            grace_elapsed = (
                self.terminal_drain_deadline is not None
                and monotonic() >= self.terminal_drain_deadline
            )
            cutoff = getattr(camera.stream, 'stop_accepting_triggers', None)
            stop_input = not self.source_quiet or grace_elapsed
            if cutoff is not None and stop_input and not camera.cutoff_started:
                camera.cutoff_started = True
                camera.cutoff = start_device_operation(
                    cutoff,
                    f'capture-cutoff-{camera.slot}',
                )

            if camera.cutoff is not None:
                if not camera.cutoff.done():
                    continue

                completed, camera.cutoff = camera.cutoff, None
                try:
                    completed.result()
                except Exception as error:
                    message = (
                        f'{camera.slot} trigger cutoff failed: {error}. '
                        'Draining available grab results.'
                    )
                    self.fault(message)
                    self.match_through = self.matched
                    camera.cutoff_failed_at = monotonic()

            if camera.finish_requested:
                continue

            camera.finish_requested = True
            try:
                finish_by = getattr(camera.stream, 'finish_by', None)
                if finish_by is None:
                    camera.buffered_through = camera.stream.finish()
                else:
                    camera.buffered_through = finish_by(transfer_deadline)
            except Exception as error:
                self.fault(f'{camera.slot} drain failed: {error}')
                self.match_through = self.matched

    def execution_frame(self, frame, cutoff):
        if frame.trigger_window_ns is None:
            return self.controller.capture_source != 'hardware'

        earliest, latest = frame.trigger_window_ns
        if self.last_quiet_ns is None:
            return False
        return self.last_quiet_ns <= earliest <= latest <= cutoff

    def observe_execution(self, frames=()):
        previous = self.status

        # Firmware can return status and its error acknowledgement on
        # separate lines. Only triggers before the query are known to
        # precede the terminal observation.
        before_query_ns = perf_counter_ns()
        try:
            status = self.observe()
        except Exception as error:
            self.fault(f'Cannot confirm synchronizer status: {error}')
            self.status_lost = True
            status = None

        active = status in ('ARMING', 'RUNNING', 'DISARMING')
        latched_abort = previous == status == 'ABORTED' and not self.stop_sent
        if (
            (status == 'IDLE' or latched_abort)
            and (self.capture['start'] == 'physical' or self.software_start_sent)
            and self.state in ('Armed', 'Acquiring', 'Draining')
            and not self.started
        ):
            # The status applied somewhere between request and reply. A
            # buffered waveform must fit wholly between quiet queries.
            self.prestart_quiet_queries.append((before_query_ns, perf_counter_ns()))

        if active:
            if not self.status_lost:
                self.last_active_query_ns = before_query_ns
            self.terminal_observed_ns = None
        elif status == 'IDLE' and self.software_start_sent and self.terminal_observed_ns is None:
            # START can finish between polls. Later IDLE replies cannot
            # extend the trigger window for this software command.
            self.terminal_observed_ns = before_query_ns

        cutoff = self.terminal_observed_ns or before_query_ns
        if not self.started and (
            active or any(self.execution_frame(frame, cutoff) for frame in frames)
        ):
            self.started = True
            if self.state == 'Armed':
                self.transition('Acquiring')

        # An ABORTED latch can outlive the previous run. Wait for evidence
        # from this arm before attributing an unchanged latch to this run.
        if latched_abort and not self.started:
            return

        aborting = status in ('ABORT_REQUESTED', 'ABORTING', 'ABORTED')
        if aborting and not self.stop_sent:
            self.abort_source = self.abort_source or 'synchronizer'

        execution_ended = self.started or self.stop_sent or self.abort_source == 'synchronizer'
        if status == 'ABORTED' or (status == 'IDLE' and execution_ended):
            if self.terminal_observed_ns is None:
                self.terminal_observed_ns = before_query_ns
            if self.terminal_drain_deadline is None:
                self.terminal_drain_deadline = monotonic() + self.controller.drain_timeout
            self.terminal = True
        elif status not in (None, 'IDLE') and not (active or aborting):
            self.status_lost = True
            self.fault(f'Unexpected synchronizer status: {status}')

    def request_stop(self):
        deadline = monotonic() + self.controller.drain_timeout
        self.stop_sent = True
        try:
            self.devices.stop()
        except Exception as error:
            self.fault(f'Cannot confirm stop command: {error}')

        return deadline

    def drain_streams(self):
        if self.state not in ('Draining', 'Finalized'):
            self.transition('Draining')

        transfer_deadline = monotonic() + self.controller.drain_timeout
        deadline = transfer_deadline
        if any(getattr(camera.stream, 'finish_by', None) for camera in self.cameras):
            # FrameStart has no live edge counter. Give the SDK a bounded
            # polling interval after its exposure and transfer grace.
            deadline += self.controller.drain_timeout
        recovering = not self.terminal
        if recovering:
            self.match_through = self.matched

        if not self.drain_deferred:
            self.source_quiet = self.terminal
            disarm = getattr(self.devices, 'disarm_sequence', None)
            if self.source_quiet and disarm is not None:
                try:
                    disarm()
                except Exception as error:
                    self.source_quiet = False
                    self.fault(f'Synchronizer disarm failed: {error}')
                    self.match_through = self.matched

        deferred = 0
        while not self.terminal or not all(camera.drained for camera in self.cameras):
            self.finish_streams(transfer_deadline)
            if not self.terminal:
                self.observe_execution()
                if self.terminal:
                    deadline = monotonic() + self.controller.drain_timeout

            self.collect_writes()
            if self.writer_expired and not (self.writer_restarted or self.writer_closing):
                before = monotonic()
                self.recover_writer()
                if self.terminal:
                    deadline += monotonic() - before

            paused_at = monotonic() if self.writer_full else None
            received = self.poll_cameras()

            now = monotonic()
            if self.terminal and paused_at is not None:
                deadline += now - paused_at

            unread = [camera for camera in self.cameras if not camera.drained]
            storage_blocked = self.writer_closing or self.writer_expired
            deferred = sum(
                camera.arming is not None
                or (camera.reading is not None and now >= deadline)
                or (camera.cutoff is not None and now >= deadline)
                or (storage_blocked and camera.retention_full)
                for camera in unread
            )

            if now > deadline and (unread or not self.terminal):
                for camera in unread:
                    if camera.reading is not None:
                        self.fault(f'Camera frame read still pending for {camera.slot}.')
                    if camera.cutoff is not None:
                        self.fault(f'Camera trigger cutoff still pending for {camera.slot}.')
                self.fault('Drain deadline expired before all cameras confirmed completion.')
                self.match_through = self.matched
                if recovering:
                    break
                recovering = True
                deadline = now + self.controller.drain_timeout

            if self.terminal and len(unread) == deferred:
                break

            # Match only after charging the frame read against its deadline.
            capacity_wait = self.finish_poll(received)
            if self.terminal:
                if paused_at is not None:
                    capacity_wait = monotonic() - now
                deadline += capacity_wait

        self.drain_deferred = deferred > 0 or any(
            camera.cutoff_started and camera.cutoff_failed_at is None and not camera.drained
            for camera in self.cameras
        )

    def monitor(self):
        start_deadline = monotonic() + self.controller.start_timeout
        completion_deadline = None
        terminal_deadline = None
        final_event_due = None

        while not self.terminal:
            waiting_for_start = self.state == 'Armed' and not self.started
            self.collect_writes()

            if self.stop_requested.is_set():
                self.abort_source = self.abort_source or 'operator'
            if (self.stop_needed or self.stop_requested.is_set()) and not self.stop_sent:
                terminal_deadline = self.request_stop()

            received = self.poll_cameras(observe_device=True)

            now = monotonic()
            if waiting_for_start and now >= start_deadline and not self.abort_source:
                self.fault('Start deadline expired without timely execution evidence.')

            if self.started and self.capture['timing'] == 'free_run':
                if completion_deadline is None:
                    periods = self.capture['samples'] + (self.capture['warm_up_triggers'] or 0)
                    duration = periods / self.capture['repetition_frequency_hz']
                    duration *= 1 + self.period_tolerance
                    completion_deadline = now + duration + self.controller.drain_timeout
                elif now > completion_deadline and terminal_deadline is None:
                    self.fault('Free-run completion deadline expired.')

            if self.terminal:
                if terminal_deadline is not None and now > terminal_deadline:
                    self.fault('Synchronizer terminal state observed after the deadline.')
                    self.match_through = self.matched
                self.queue_pending()
                break

            stopping = self.stop_needed or self.stop_requested.is_set()
            if terminal_deadline is not None and now >= terminal_deadline:
                if self.stop_sent:
                    self.fault('Drain deadline expired without a confirmed synchronizer stop.')
                    break
                if not stopping:
                    self.fault('Synchronizer did not reach a confirmed terminal state.')
                    stopping = True

            all_received = all(camera.received >= camera.expected for camera in self.cameras)
            if final_event_due is None and all_received:
                final_event_due = now + self.waveform_tail_ns / 1_000_000_000

            sequence_due = final_event_due is not None and now >= final_event_due
            finishing = self.status == 'DISARMING' or sequence_due or self.abort_source
            if stopping and not self.stop_sent:
                terminal_deadline = self.request_stop()
            elif finishing and terminal_deadline is None:
                terminal_deadline = now + self.controller.drain_timeout

            if terminal_deadline is not None and self.state != 'Draining':
                self.transition('Draining')

            self.finish_poll(received)

        self.drain_streams()

    def arm_camera(self, camera):
        camera.arming = start_device_operation(camera.stream.arm, f'capture-arm-{camera.slot}')

        done, _ = wait([camera.arming], timeout=self.controller.start_timeout)
        if not done:
            self.cancel_preparation.set()
            raise RuntimeError(f'Camera arming deadline expired for {camera.slot}.')

        armed, camera.arming = camera.arming, None
        armed.result()

    def prepare_devices(self):
        if self.stop_requested.is_set():
            return

        program = getattr(self.devices, 'program_until_stopped', None)
        if program is None:
            self.devices.program(self.plan.as_dict())
        else:
            program(self.plan.as_dict(), self.cancel_preparation)

        if self.stop_requested.is_set():
            return

        software = self.capture['start'] == 'software'
        arm_sequence = getattr(self.devices, 'arm_sequence', None)
        if software or arm_sequence is not None:
            if not self.check_start_status():
                return
        else:
            self.observe_execution()
            if self.abort_source or self.stop_needed:
                return

        for camera, assignment in zip(self.cameras, self.document['cameras'], strict=True):
            if self.stop_requested.is_set():
                return

            stream = self.devices.open_camera(assignment)
            camera.stream = stream
            identity = (camera.slot, camera.serial)
            if (stream.slot, stream.serial) != identity:
                raise RuntimeError(f'Camera identity does not match {identity}.')

            if self.stop_requested.is_set():
                return

            # A lost arm acknowledgement can leave an active camera.
            camera.drained = False
            self.arm_camera(camera)
            if getattr(stream, 'requires_complete_sequence', False):
                self.requires_complete_sequence = True

        if arm_sequence is not None and not self.stop_requested.is_set():
            if not software:
                self.last_quiet_ns = None

            enabled_ns = arm_sequence()
            if not software:
                # Older adapters confirm enable only when arm_sequence returns.
                if enabled_ns is None:
                    enabled_ns = perf_counter_ns()
                self.last_quiet_ns = enabled_ns

        with self.controller.condition:
            if self.stop_requested.is_set():
                return
            self.transition('Armed')
            if self.started:
                self.transition('Acquiring')

        if software and self.check_start_status():
            # This decision orders start against stop. A later stop intent
            # remains observable throughout the adapter's acknowledgement.
            with self.controller.condition:
                if self.stop_requested.is_set():
                    return

            self.last_quiet_ns = None
            transmitted_ns = self.devices.start()
            self.software_start_sent = True

            # Without a transport timestamp, the acknowledgement is the
            # first safe boundary for attributing a camera exposure.
            self.last_quiet_ns = (
                perf_counter_ns() if transmitted_ns is None else transmitted_ns
            )

    def check_start_status(self):
        previous = self.status
        before_query_ns = perf_counter_ns()
        status = self.observe()
        aborting = status in ('ABORT_REQUESTED', 'ABORTING')
        new_abort = status == 'ABORTED' and previous != 'ABORTED'
        if aborting or new_abort:
            self.abort_source = 'synchronizer'
            self.terminal = new_abort
            if new_abort:
                self.terminal_observed_ns = before_query_ns
                self.terminal_drain_deadline = monotonic() + self.controller.drain_timeout
            return False

        if status not in QUIESCENT:
            raise RuntimeError(f'Unexpected status before start: {status}')

        return True

    def open_writer(self):
        self.writer = _DatasetWriter(self.dataset)
        try:
            self.writer.wait_ready()
            if self.dataset is not None:
                cleanup = self.writer.submit(_reclaim_staging)
                cleanup.result(timeout=self.controller.write_timeout)
        except Exception:
            self.close_writer(terminate=True)
            raise

    def close_writer(self, *, terminate):
        if self.writer is not None:
            self.writer_closing = True
            self.writer.close(terminate, self.controller.write_timeout)
            receipt = getattr(self.writer, 'allocated_dataset', None)
            if self.dataset is None and receipt is not None:
                self.dataset = receipt
                self.report_pending = True

            self.writer = None
            self.writer_closing = False

    def open_devices(self):
        selector = self.document['opensync']['device']
        factory = self.controller.device_factory
        if self.controller.capture_source != 'hardware':
            self.devices = factory(selector)
            return

        def connect():
            # Existing host factories take just the selector. Negotiate
            # before opening so a failed handshake is never retried here.
            try:
                signature(factory).bind(selector, transcript=self.apply_log)
            except (TypeError, ValueError):
                return factory(selector)
            return factory(selector, transcript=self.apply_log)

        self.opening = start_device_operation(connect, 'capture-open-opensync')
        deadline = perf_counter() + self.controller.start_timeout
        while not self.opening.done():
            if self.stop_requested.is_set():
                return

            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise RuntimeError('OpenSync discovery or connection timed out.')
            wait([self.opening], timeout=min(remaining, 0.05))

        opening, self.opening = self.opening, None
        self.devices = opening.result()
        self.apply_log = self.devices.transcript
        self.diagnostics = self.devices.diagnostics

    def run_metadata_io(self, operation, *args):
        if self.writer_closing:
            raise RuntimeError('Dataset writer exit could not be confirmed.')
        if self.writer is None:
            self.open_writer()

        timeout = self.controller.write_timeout
        started = perf_counter()
        result = self.writer.submit(operation, *args)
        try:
            remaining = timeout
            while not result.done():
                wait([result], timeout=remaining)
                progress = self.writer.last_index_progress
                remaining = max(started, progress) + timeout - perf_counter()
                if remaining <= 0 and not result.done():
                    raise RuntimeError('Dataset I/O deadline expired.')

            return result.result()
        except Exception as error:
            try:
                self.close_writer(terminate=True)
            except Exception as close_error:
                message = f'{error}. Dataset writer cleanup failed: {close_error}'
                raise RuntimeError(message) from close_error
            raise

    def acquire(self, image_layout):
        # A console interrupt can terminate a spawning child before it
        # installs its signal handler. No dataset request has been sent.
        for attempt in range(2):
            try:
                self.open_writer()
                break
            except _WriterDisconnected:
                if self.stop_requested.is_set():
                    return
                if attempt:
                    raise

        allocation_id = uuid4()
        try:
            self.dataset = self.run_metadata_io(
                _allocate_dataset,
                self.plan,
                self.controller.roots,
                image_layout,
                allocation_id,
            )
        except Exception as error:
            parent = Path(self.document['destination']['path'])
            intended = parent / f'run_{allocation_id.hex}'
            raise RuntimeError(f'Could not allocate {intended}: {error}') from error

        self.controller._publish(self.snapshot())

        self.run_metadata_io(_initialize_images)
        self.run_metadata_io(_write_metadata, 'experiment.yaml', self.document)
        if self.stop_requested.is_set():
            return

        self.run_metadata_io(_write_metadata, 'run.yaml', self.report())
        if self.stop_requested.is_set():
            return

        self.open_devices()
        if self.stop_requested.is_set():
            return

        if self.observe() not in QUIESCENT:
            raise RuntimeError(f'Synchronizer is not quiescent: {self.status}')

        try:
            self.prepare_devices()
        except Exception as error:
            self.fault(f'Could not prepare or start devices: {error}')
            self.match_through = self.matched

        try:
            self.monitor()
        finally:
            if not (self.terminal or self.stop_sent):
                self.request_stop()

    def close_devices(self, devices):
        owned = [device for device in devices if device is not None]
        self.unclosed_devices = []
        if not owned:
            return []

        # Keep each in-flight close across retries. A stalled settings
        # restore must not prevent the synchronizer or other cameras closing.
        for device in owned:
            if id(device) in self.close_futures:
                continue

            self.close_futures[id(device)] = start_device_operation(
                device.close,
                'capture-device-cleanup',
            )

        wait(self.close_futures.values(), timeout=self.controller.drain_timeout)
        errors = []
        for device in owned:
            future = self.close_futures[id(device)]
            if not future.done():
                self.unclosed_devices.append(device)
                name = getattr(device, 'slot', 'OpenSync')
                errors.append(f'Device cleanup still pending for {name}.')
                continue

            del self.close_futures[id(device)]
            try:
                status = future.result()
                if device is self.devices and status in QUIESCENT:
                    self.status = status
                    self.terminal = True
            except Exception as error:
                self.unclosed_devices.append(device)
                errors.append(f'Device cleanup failed: {error}')

        return errors

    def close_capture_devices(self):
        streams = [camera.stream for camera in self.cameras]
        errors = self.close_devices([*streams, self.devices])
        for message in errors:
            self.fault(message)

        return errors

    def reconcile_index(self, outstanding=()):
        identities = self.failed_identities + [write.identity() for write in outstanding]
        try:
            saved, self.completed, unpublished, first_image = self.run_metadata_io(
                _recover_index,
                identities,
            )
        except Exception as error:
            self.index_pending = True
            unresolved = {
                (item['camera_slot'], item['acquisition_order']): item
                for item in identities
            }
            self.failed_identities = list(unresolved.values())
            self.fault(f'Could not reconcile frames.csv: {error}')
            return None

        self.index_pending = False
        self.first_image = str(first_image) if first_image is not None else None
        for camera in self.cameras:
            camera.saved = saved[camera.slot]

        return unpublished

    def recover_writer(self):
        outstanding = list(self.writes)
        for write in outstanding:
            write.future.cancel()

        try:
            self.close_writer(terminate=True)
        except Exception as error:
            self.fault(f'Could not close frame writer: {error}')
            self.writer_expired = True
            return

        self.writer_restarted = True
        unpublished = self.reconcile_index(outstanding)
        if unpublished is None:
            self.writer_expired = True
            return

        self.writes.clear()
        self.writer_expired = False
        self.write_failed = True
        for write in outstanding:
            if (write.camera.slot, write.order) in unpublished:
                self.submit_frame(write)

    def finish_writes(self):
        if self.writer is None or self.writer_closing:
            return

        try:
            while True:
                if self.writer_expired:
                    if self.writer_restarted:
                        self.fault('Writer recovery deadline expired.')
                        break
                    self.recover_writer()
                    if self.writer_expired:
                        return

                self.queue_pending()
                if not self.writes:
                    break

                wait([self.writes[0].future], timeout=0.05)
                self.collect_writes()
                if self.state != 'Finalized':
                    self.controller._publish(self.snapshot())
        finally:
            if not self.writer_closing and (self.writes or self.writer_expired):
                self.close_writer(terminate=True)

        if not (self.writer_expired or self.write_failed):
            return

        queued = list(self.writes)
        for camera in self.cameras:
            for order, frame in camera.pending:
                queued.append(_FrameWrite(camera, order, frame))

        retained = [*self.failed_frames, *queued]
        unpublished = self.reconcile_index(retained)
        if unpublished is None:
            return

        for camera in self.cameras:
            camera.pending.clear()

        self.failed_frames = [
            write
            for write in retained
            if (write.camera.slot, write.order) in unpublished
        ]
        self.writes.clear()

        # Keep the pixels until reconciliation confirms publication.
        for write in self.failed_frames:
            try:
                self.run_metadata_io(_write_frame, write.frame.pixels, write.identity())
            except Exception as error:
                self.fault(f'Frame retry failed for {write.camera.slot}/{write.order}: {error}')

        if self.failed_frames:
            missing = self.reconcile_index(self.failed_frames)
            if missing is not None:
                self.failed_frames = [
                    write
                    for write in self.failed_frames
                    if (write.camera.slot, write.order) in missing
                ]
                self.index_pending = bool(self.failed_frames)

    def discard_frame_copies(self):
        # The atomic index replacement selects one set of paths for all
        # prepared frames. A recount after a lost reply restores completed.
        discard_confirmed = self.completed == 0
        try:
            self.frame_copies, error = self.run_metadata_io(
                _discard_frame_copies,
                self.frame_copies,
                discard_confirmed,
            )
        except Exception as cause:
            # Unlink is idempotent. Keep every identity if the reply was lost.
            error = str(cause) or type(cause).__name__

        if self.frame_copies:
            self.fault(f'Could not remove unused TIFF copies: {error}')
            self.index_pending = True

    def competing_samples(self, samples):
        # Unmatched grab results remain in camera order. A missing latch
        # can bound an exposure only by the preceding grab and device stop.
        cutoff = self.terminal_observed_ns
        if cutoff is None:
            cutoff = float('inf')

        intervals = []
        for camera in self.cameras:
            previous = camera.last_matched_window
            for window in camera.trigger_windows:
                if window is None:
                    lower = previous[0] if previous else float('-inf')
                    upper = cutoff
                else:
                    lower, upper = window
                    previous = window

                if lower <= cutoff:
                    intervals.append((lower, min(upper, cutoff)))

        if not intervals:
            return set()

        starts = sorted(lower for lower, upper in intervals)
        ends = sorted(upper for lower, upper in intervals)

        ambiguous = set()
        for sample in samples:
            start_window = self.sample_start_windows[sample - 1]
            if start_window is None:
                continue

            lower, upper = start_window
            for offset in self.role_offsets_ns:
                first = lower + offset * (1 - self.period_tolerance)
                last = upper + offset * (1 + self.period_tolerance)
                started_by_last = bisect_right(starts, last)
                ended_before_first = bisect_left(ends, first)
                if started_by_last > ended_before_first:
                    ambiguous.add(sample)
                    break

        return ambiguous

    def confirm_complete_sequence(self):
        if self.writer_closing or self.index_pending or self.drain_deferred:
            return
        if self.frame_copies:
            self.discard_frame_copies()
            return

        through = self.matched
        if self.requires_complete_sequence:
            timed = len(self.sample_end_times_ns)
            cutoff = self.terminal_observed_ns
            if self.status_lost or cutoff is None:
                # A later STOP acknowledgement cannot establish how far
                # the waveform ran while the status link was unavailable.
                observed = self.last_active_query_ns or 0
                cutoff = observed if cutoff is None else min(cutoff, observed)

            for requested, received in self.prestart_quiet_queries:
                if self.first_waveform_ns is None or received < self.first_waveform_ns:
                    continue

                if self.last_active_query_ns is not None:
                    self.fault('Camera timing precedes the observed OpenSync execution.')
                    through = 0
                else:
                    # A complete short run can fit between idle polls.
                    cutoff = min(requested, cutoff)
                break

            ended = bisect_right(self.sample_end_times_ns, cutoff)
            if ended < timed:
                if not (self.abort_source or self.stop_requested.is_set()):
                    self.fault('OpenSync stopped before the sample waveform was confirmed.')
                timed = ended
                through = min(through, ended)

            complete = (
                self.started
                and self.terminal
                and self.status == 'IDLE'
                and not self.abort_source
                and not self.stop_requested.is_set()
                and not self.faults
                and all(
                    camera.saved == camera.received == camera.expected
                    for camera in self.cameras
                )
            )
            if not complete:
                # Without software START and a fixed cadence, an unseen
                # external trigger can shift the index of a whole sample.
                anchored = (
                    self.capture['start'] == 'software'
                    and self.capture['timing'] == 'free_run'
                )
                through = min(through, timed) if anchored else 0

            if self.unverified_slots and not self.abort_source:
                slots = ', '.join(sorted(self.unverified_slots))
                self.fault(f'Sample trigger timing was not confirmed for {slots}.')

        if not through or self.completed:
            return

        roles = len(self.roles)
        samples = self.run_metadata_io(_indexed_samples, through)
        if self.requires_complete_sequence and self.sample_start_windows:
            samples -= self.competing_samples(samples)
        if not samples:
            return

        replacing_index = False
        try:
            for camera in self.cameras:
                for sample in samples:
                    for phase in range(roles):
                        order = (sample - 1) * roles + phase + 1
                        self.frame_copies.add((camera.slot, order))
                        self.run_metadata_io(_prepare_confirmed_frame, camera.slot, order)

            replacing_index = True
            first_image = self.run_metadata_io(_publish_confirmed_index, samples)
            self.first_image = str(first_image)
            self.completed = len(samples)
        except Exception as error:
            self.fault(f'Could not confirm frame identities: {error}')
            if replacing_index and self.reconcile_index() is None:
                return

        self.discard_frame_copies()

    def finalize(self):
        if self.stop_requested.is_set():
            self.abort_source = self.abort_source or 'operator'
        if not self.abort_source:
            for camera in self.cameras:
                counts = camera.counts()
                if counts.received != counts.expected or counts.saved != counts.expected:
                    self.fault(f'{counts.slot} frame counts differ from the plan.')
            if self.completed != self.capture['samples']:
                self.fault('Missing valid samples at the end of acquisition.')

        if self.faults:
            self.outcome = 'failure'
        elif self.abort_source:
            self.outcome = 'abort'
        elif self.started and self.terminal and self.status == 'IDLE':
            self.outcome = 'success'
        else:
            self.fault('Synchronizer completion was not confirmed.')
            self.outcome = 'failure'

        self.state = 'Finalized'
        self.timestamps[self.state] = _timestamp()

    def close_dataset(self):
        if self.dataset is not None and not self.dataset_closed:
            if self.dataset.directory_id is None:
                self.dataset.directory_id = self.run_metadata_io(_allocation_identity)
                self.close_writer(terminate=False)

            self.dataset.close()
            self.dataset_closed = True

    def verify_report(self, report):
        try:
            return self.run_metadata_io(_report_matches, report)
        except Exception:
            if self.writer_closing:
                raise

        # Read once more on a fresh connection after a transient I/O error.
        return self.run_metadata_io(_report_matches, report)

    def persist_report(self):
        try:
            if self.dataset is None:
                return

            # A rename can succeed even if its acknowledgement is lost.
            # Only publish a revised failure after observing a mismatch.
            for attempt in range(2):
                report = self.report()
                try:
                    self.run_metadata_io(_write_metadata, 'run.yaml', report)
                    return
                except Exception as error:
                    if self.writer_closing:
                        raise
                    write_error = error

                try:
                    if self.verify_report(report):
                        return
                except Exception as read_error:
                    message = f'{write_error}. Could not verify run.yaml: {read_error}'
                    raise RuntimeError(message) from read_error

                if attempt:
                    raise write_error

                self.fault(f'Could not finalize dataset: {write_error}')
                self.outcome = 'failure'
        finally:
            if not self.writer_closing:
                self.close_writer(terminate=False)


class AcquisitionController:
    """
    Start one worker per new run ID, using a validated plan and trusted roots.

    Concurrent and repeated intents for an existing ID return its snapshot.
    stop signals the worker and wait returns the published final outcome.
    retry_cleanup releases a reservation held after a cleanup failure.
    Snapshots remain available during the lifetime of this controller.
    """

    def __init__(
        self,
        roots,
        device_factory,
        lock_path=None,
        *,
        capture_source='unspecified',
        start_timeout=5.0,
        drain_timeout=DEFAULT_DRAIN_TIMEOUT,
        write_timeout=5.0,
    ):
        self.roots = dict(roots)
        self.device_factory = device_factory
        self.capture_source = capture_source
        self.host = capture_host_lock(lock_path)
        self.start_timeout = start_timeout
        self.drain_timeout = drain_timeout
        self.write_timeout = write_timeout

        self.condition = threading.Condition()
        self._active = None
        self._pending_reports = {}
        self._snapshots = {}
        self._cleanup_lock = threading.Lock()

    def _publish(self, snapshot):
        with self.condition:
            if (
                self._active is not None
                and self._active.run_id == snapshot.run_id
                and self._active.stop_requested.is_set()
            ):
                snapshot = replace(snapshot, stop_requested=True)
            if self._snapshots.get(snapshot.run_id) != snapshot:
                self._snapshots[snapshot.run_id] = snapshot
                self.condition.notify_all()

    def start(self, run_id, plan, *, image_layout=None):
        if not isinstance(run_id, str) or not run_id:
            raise ProjectError('Supply a capture run ID.')

        with self.condition:
            if run_id in self._snapshots:
                return self._snapshots[run_id]
            if self._active is not None:
                raise ProjectError('The capture host is busy.', 409)

            run = _Run(run_id, plan, self)

            if not run.capture['save_tiffs']:
                raise ProjectError('Enable Save TIFFs to run a recorded capture.')

            if image_layout is None:
                image_layout = run.document.get('image_layout', 'Per camera')
            image_layout = settings_changes({'imageLayout': image_layout})['imageLayout']
            run.document['image_layout'] = image_layout

            initial = run.snapshot()
            worker = threading.Thread(
                target=self._work,
                args=(run, image_layout),
                name='capture-acquisition',
            )

            try:
                self.host.acquire()
                self._active = run
                self._publish(initial)
                worker.start()
            except Timeout as error:
                raise ProjectError('The capture host is busy.', 409) from error
            except BaseException:
                if worker.ident is None:
                    self._active = None
                    self._snapshots.pop(run_id, None)
                    self.host.release()
                else:
                    run.cancel_preparation.set()
                    run.stop_requested.set()
                    self._publish(initial)
                raise

            return initial

    def _work(self, run, image_layout):
        # An interrupt may revoke this reservation before the native
        # thread publishes its ident. Only the admitted worker owns cleanup.
        with self.condition:
            if self._active is not run:
                return

        try:
            run.acquire(image_layout)
        except Exception as error:
            run.fault(str(error) or type(error).__name__)
        finally:
            if run.state != 'Draining':
                run.transition('Draining')

            if not run.drain_deferred:
                run.close_capture_devices()
            elif any(camera.arming or camera.cutoff or camera.reading for camera in run.cameras):
                drained = [camera for camera in run.cameras if camera.drained and camera.stream]
                for error in run.close_devices([camera.stream for camera in drained]):
                    run.fault(error)

                for camera in drained:
                    camera.stream = None

            try:
                run.finish_writes()
                run.confirm_complete_sequence()
            except Exception as error:
                run.fault(f'Could not drain writer: {error}')

            if not (run.writer_closing or run.index_pending or run.drain_deferred):
                try:
                    run.close_dataset()
                except Exception as error:
                    run.fault(f'Could not close dataset: {error}')

            with self.condition:
                run.finalize()

            self._save_final_report(run)

            released = False
            storage_only = run.dataset is None or run.dataset_closed or run.index_pending
            devices_closed = not (run.opening or run.unclosed_devices or run.drain_deferred)
            if devices_closed and run.writer is None and storage_only:
                try:
                    self.host.release()
                    released = True
                except Exception as error:
                    run.fault(f'Capture host release failed: {error}')
                    run.outcome = 'failure'
                    self._save_final_report(run)

            with self.condition:
                if released:
                    self._active = None
                    if run.report_pending or run.index_pending:
                        self._pending_reports[run.run_id] = run
                self._publish(run.snapshot())

    def _save_final_report(self, run):
        try:
            run.persist_report()
            run.report_pending = False
        except Exception as error:
            run.fault(f'Could not finalize dataset: {error}')
            run.outcome = 'failure'
            run.report_pending = True

    def retry_cleanup(self, run_id):
        """
        Retry idempotent close and release after a finalized cleanup fault.

        A successful return confirms release. An unsuccessful retry raises
        ProjectError and keeps this host reserved for another cleanup attempt.
        """
        with self._cleanup_lock:
            with self.condition:
                snapshot = self.snapshot(run_id)
                if snapshot.state != 'Finalized':
                    raise ProjectError('Wait for the run to finalize before cleanup.', 409)

                pending = self._pending_reports.get(run_id)
                run = self._active
                if pending is None and (run is None or run.run_id != run_id):
                    return

            if pending is not None:
                try:
                    pending.close_writer(terminate=True)
                    if pending.index_pending:
                        pending.recover_writer()
                        if pending.writer_expired:
                            raise RuntimeError('Outstanding frames could not be reconciled.')

                        pending.finish_writes()
                        pending.confirm_complete_sequence()
                        if pending.index_pending:
                            pending.persist_report()
                            raise RuntimeError('Frame storage recovery is still pending.')

                    pending.close_dataset()
                    pending.persist_report()
                except Exception as error:
                    message = f'Could not publish the final report: {error}'
                    self._publish(pending.snapshot())
                    raise ProjectError(message, 409) from error

                with self.condition:
                    pending.report_pending = False
                    del self._pending_reports[run_id]
                    self._publish(pending.snapshot())
                return

            for camera in run.cameras:
                if camera.reading is not None:
                    done, _ = wait([camera.reading], timeout=self.drain_timeout)
                    if not done:
                        raise ProjectError(f'Camera read still pending for {camera.slot}.', 409)

                if camera.cutoff is not None:
                    done, _ = wait([camera.cutoff], timeout=self.drain_timeout)
                    if not done:
                        message = f'Camera trigger cutoff still pending for {camera.slot}.'
                        raise ProjectError(message, 409)

                if camera.arming is None:
                    continue
                done, _ = wait([camera.arming], timeout=self.drain_timeout)
                if not done:
                    raise ProjectError(f'Camera setup still pending for {camera.slot}.', 409)

                try:
                    camera.arming.result()
                except Exception as error:
                    run.fault(f'{camera.slot} arm failed: {error}')
                camera.arming = None

            if run.opening is not None:
                done, _ = wait([run.opening], timeout=self.drain_timeout)
                if not done:
                    raise ProjectError('OpenSync connection is still pending.', 409)

                opening, run.opening = run.opening, None
                run.report_pending = True
                try:
                    run.devices = opening.result()
                except Exception as error:
                    run.fault(f'OpenSync connection failed: {error}')
                    run.outcome = 'failure'
                else:
                    run.unclosed_devices.append(run.devices)
                    run.apply_log = run.devices.transcript

            if run.unclosed_devices:
                run.report_pending = True
            errors = run.close_devices(run.unclosed_devices)
            if errors:
                raise ProjectError(' '.join(errors), 409)

            try:
                has_frames = run.writes or run.drain_deferred or run.index_pending
                if has_frames and not run.dataset_closed:
                    run.recover_writer()
                    if run.writer_expired:
                        message = 'Outstanding frame writes could not be reconciled.'
                        raise RuntimeError(message)

                    if run.drain_deferred:
                        # Free retained storage capacity before reading more from the cameras.
                        if run.failed_frames:
                            run.finish_writes()
                            if run.index_pending or run.writer_expired:
                                raise RuntimeError('Frame storage recovery is still pending.')

                        run.queue_pending()
                        run.drain_streams()
                        if run.drain_deferred:
                            raise RuntimeError('Camera buffers still await the dataset writer.')
                        errors = run.close_capture_devices()

                    run.report_pending = True
                    run.finish_writes()
                    run.confirm_complete_sequence()
                    if run.index_pending:
                        raise RuntimeError('The frame index is still unavailable.')
                    if errors:
                        raise RuntimeError(' '.join(errors))
                else:
                    run.close_writer(terminate=True)

                run.close_dataset()
                if run.report_pending:
                    run.persist_report()
                    run.report_pending = False
                self.host.release()
            except Exception as error:
                raise ProjectError(f'Capture host cleanup failed: {error}', 409) from error

            with self.condition:
                self._publish(run.snapshot())
                self._active = None

    def snapshot(self, run_id):
        with self.condition:
            if run_id not in self._snapshots:
                raise ProjectError('Unknown capture run.', 404)
            return self._snapshots[run_id]

    def stop(self, run_id):
        with self.condition:
            snapshot = self.snapshot(run_id)
            run = self._active
            if run is not None and run.run_id == run_id and run.state != 'Finalized':
                run.cancel_preparation.set()
                run.stop_requested.set()
                self._publish(snapshot)
            return self._snapshots[run_id]

    def wait(self, run_id):
        with self.condition:
            self.condition.wait_for(lambda: self.snapshot(run_id).state == 'Finalized')
            return self.snapshot(run_id)

    def wait_for_change(self, snapshot, timeout=None):
        with self.condition:
            if snapshot.state != 'Finalized':
                self.condition.wait_for(
                    lambda: self.snapshot(snapshot.run_id) != snapshot,
                    timeout=timeout,
                )
            return self.snapshot(snapshot.run_id)
