"""
Control one capture from a validated plan and independently polled streams.

AcquisitionController owns the worker, host lock and run-ID-scoped intents.
Adapters return promptly from polls and bound their own device I/O. Only
the worker calls adapters or writes frames. Consumers read frozen snapshots.
"""

import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol

import numpy as np
from filelock import Timeout

from .dataset import RunDataset
from .host import capture_host_lock
from .validation import ProjectError


QUIESCENT = ('IDLE', 'ABORTED')


@dataclass(frozen=True)
class Frame:
    sample: int | None
    role: str | None
    pixels: np.ndarray


class StreamEvent(Enum):
    OVERTRIGGER = 'overtrigger'
    OVERFLOW = 'overflow'
    DRAINED = 'drained'


class CameraStream(Protocol):
    """
    Own one assigned camera until close. arm returns when ready.

    read returns the next owned array or event, or None while waiting.
    After finish signals the last trigger, return DRAINED only when all
    in-flight frames have arrived. Report buffer loss with OVERFLOW so
    recoverable frames can be drained. Raise when the stream disconnects.
    """

    slot: str
    serial: str

    def arm(self) -> None: ...

    def read(self) -> Frame | StreamEvent | None: ...

    def finish(self) -> None: ...

    def close(self) -> None: ...


class CaptureDevices(Protocol):
    """
    Own the synchronizer connection and open a stream for each assignment.

    The factory opens the requested device. program receives the resolved
    plan while quiescent. status returns an observed firmware state.
    start and stop each issue one command, without assuming its outcome.
    """

    def status(self) -> str: ...

    def program(self, plan: dict) -> None: ...

    def open_camera(self, camera: dict) -> CameraStream: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...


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


@dataclass
class _Camera:
    slot: str
    serial: str
    expected: int
    stream: CameraStream | None = None
    received: int = 0
    saved: int = 0
    overtriggers: int = 0
    drained: bool = True
    pending: list[tuple[int, Frame]] = field(default_factory=list)

    def counts(self):
        return CameraCounts(
            self.slot,
            self.serial,
            self.expected,
            self.received,
            self.saved,
            self.overtriggers,
        )


def _timestamp():
    return datetime.now(timezone.utc).isoformat()


class _Run:
    def __init__(self, run_id, plan, controller):
        self.run_id = run_id
        self.plan = plan
        self.controller = controller
        self.document = plan.as_dict()
        self.capture = self.document['capture']
        self.roles = self.document['sequence']['frame_roles']
        self.cameras = [
            _Camera(row['alias'], row['serial'], row['expected_frames'])
            for row in self.document['cameras']
        ]

        self.stop_requested = threading.Event()
        self.devices: CaptureDevices | None = None
        self.dataset = None

        self.state = 'Preparing'
        self.timestamps = {'Preparing': _timestamp()}
        self.outcome = None
        self.faults = []

        self.first_status = None
        self.status = None
        self.abort_source = None
        self.started = False
        self.stop_needed = False
        self.stop_sent = False
        self.terminal = False

        self.aligned = True
        self.completed = 0

    def snapshot(self):
        folder = str(self.dataset.folder) if self.dataset else None
        return RunSnapshot(
            self.run_id,
            self.state,
            self.outcome,
            self.completed,
            self.capture['samples'],
            folder,
            self.status,
            self.stop_requested.is_set(),
            self.abort_source,
            tuple(camera.counts() for camera in self.cameras),
            tuple(self.faults),
        )

    def report(self):
        snapshot = self.snapshot()
        return {
            'schema_version': 1,
            'run_id': self.run_id,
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
        status = self.devices.status()
        if not isinstance(status, str) or not status:
            raise ValueError('Missing synchronizer status.')

        self.status = status
        if self.first_status is None:
            self.first_status = self.status
        return self.status

    def save(self, camera, order, frame, verified):
        try:
            self.dataset.save_frame(
                frame.pixels,
                camera_slot=camera.slot,
                acquisition_order=order,
                sample=frame.sample if verified else None,
                exposure_role=frame.role if verified else None,
            )
        except Exception as error:
            self.fault(f'{camera.slot} write failed at frame {order}: {error}')
            return False

        camera.saved += 1
        return True

    def flush_sample(self, verified):
        complete = verified
        for camera in self.cameras:
            for order, frame in camera.pending:
                if not self.save(camera, order, frame, verified):
                    complete = False
            camera.pending.clear()

        if complete:
            self.completed += 1
        elif verified:
            self.aligned = False

    def lose_alignment(self):
        self.aligned = False
        self.flush_sample(False)

    def receive(self, camera, frame):
        camera.received += 1
        if camera.received > camera.expected:
            self.fault(f'{camera.slot} supplied extra frames.')
            self.lose_alignment()

        if not self.aligned:
            self.save(camera, camera.received, frame, False)
            return

        sample = self.completed + 1
        role = self.roles[len(camera.pending)]
        camera.pending.append((camera.received, frame))
        if type(frame.sample) is not int or (frame.sample, frame.role) != (sample, role):
            message = (
                f'{camera.slot} frame {camera.received} supplied sample {frame.sample} '
                f'role {frame.role}, expected sample {sample} role {role}.'
            )
            self.fault(message)
            self.lose_alignment()
        elif all(len(item.pending) == len(self.roles) for item in self.cameras):
            self.flush_sample(True)

    def poll_cameras(self):
        received = False
        had_event = False
        for camera in self.cameras:
            if camera.drained or camera.stream is None:
                continue
            if self.aligned and len(camera.pending) == len(self.roles):
                continue

            try:
                packet = camera.stream.read()
                if isinstance(packet, StreamEvent):
                    had_event = True

                if packet is StreamEvent.DRAINED:
                    camera.drained = True
                    if not self.terminal:
                        self.fault(f'{camera.slot} ended before the synchronizer stopped.')
                    if camera.received < camera.expected:
                        self.lose_alignment()
                elif packet is StreamEvent.OVERTRIGGER:
                    camera.overtriggers += 1
                    stop = self.capture['on_overtrigger'] == 'stop'
                    self.fault(f'{camera.slot} reported an overtrigger.', stop=stop)
                    self.lose_alignment()
                elif packet is StreamEvent.OVERFLOW:
                    self.fault(f'{camera.slot} reported buffer overflow.')
                    self.lose_alignment()
                elif packet is not None:
                    self.receive(camera, packet)
                    received = True
            except Exception as error:
                self.fault(f'{camera.slot} stream failed: {error}')
                camera.drained = True
                self.lose_alignment()

        return received, had_event

    def preserve_available_frames(self):
        # Resume streams whose next read was waiting on another camera.
        if not any(len(camera.pending) == len(self.roles) for camera in self.cameras):
            return

        deadline = self.controller.clock() + self.controller.drain_timeout
        self.lose_alignment()

        while self.controller.clock() < deadline:
            received, had_event = self.poll_cameras()
            if not (received or had_event):
                break
            self.controller._publish(self.snapshot())

    def confirm_terminal(self):
        self.terminal = True
        for camera in self.cameras:
            if camera.stream is None or camera.drained:
                continue

            try:
                camera.stream.finish()
            except Exception as error:
                self.fault(f'{camera.slot} drain failed: {error}')
                camera.drained = True
                self.lose_alignment()

    def observe_execution(self, received):
        previous = self.status
        try:
            status = self.observe()
        except Exception as error:
            self.fault(f'Cannot confirm synchronizer status: {error}')
            status = None

        active = status in ('ARMING', 'RUNNING', 'DISARMING')
        if not self.started and (active or received):
            self.started = True
            if self.state == 'Armed':
                self.transition('Acquiring')

        # An ABORTED latch can outlive the previous run. Wait for evidence
        # from this arm before attributing an unchanged latch to this run.
        if previous == status == 'ABORTED' and not (self.started or self.stop_sent):
            return

        aborting = status in ('ABORT_REQUESTED', 'ABORTING', 'ABORTED')
        if aborting and not self.stop_sent:
            self.abort_source = self.abort_source or 'synchronizer'

        execution_ended = self.started or self.stop_sent or self.abort_source == 'synchronizer'
        if status == 'ABORTED' or (status == 'IDLE' and execution_ended):
            self.confirm_terminal()
        elif status not in (None, 'IDLE') and not (active or aborting):
            self.fault(f'Unexpected synchronizer status: {status}')

    def request_stop(self):
        self.stop_sent = True
        try:
            self.devices.stop()
        except Exception as error:
            self.fault(f'Cannot confirm stop command: {error}')

    def monitor(self):
        clock = self.controller.clock
        start_deadline = clock() + self.controller.start_timeout
        drain_deadline = None

        while True:
            waiting_for_start = self.state == 'Armed' and not self.started
            if self.stop_requested.is_set():
                self.abort_source = self.abort_source or 'operator'

            received, _ = self.poll_cameras()
            if not self.terminal:
                self.observe_execution(received)
            elif received:
                self.started = True

            now = clock()
            if waiting_for_start and now >= start_deadline and not self.abort_source:
                self.fault('Start deadline expired without timely execution evidence.')

            stopping = self.stop_needed or self.stop_requested.is_set()
            if stopping and not (self.stop_sent or self.terminal):
                self.request_stop()

            all_received = all(camera.received >= camera.expected for camera in self.cameras)
            finishing = self.terminal or self.status == 'DISARMING' or all_received
            if finishing or stopping or self.abort_source:
                if drain_deadline is None:
                    drain_deadline = now + self.controller.drain_timeout
                    self.transition('Draining')

            if drain_deadline is not None and now >= drain_deadline:
                if not self.terminal and not self.stop_sent:
                    self.fault('Synchronizer did not reach a confirmed terminal state.')
                    drain_deadline = now + self.controller.drain_timeout
                    continue

                self.fault('Drain deadline expired before all devices confirmed completion.')
                self.preserve_available_frames()
                break
            if self.terminal and all(camera.drained for camera in self.cameras):
                break

            self.controller._publish(self.snapshot())
            self.controller.pause(0 if received else 0.005)

    def acquire(self, image_layout):
        self.dataset = RunDataset(self.plan, self.controller.roots, image_layout)
        self.dataset.write_yaml('experiment.yaml', self.document)
        self.dataset.write_yaml('run.yaml', self.report())

        if self.stop_requested.is_set():
            return

        self.devices = self.controller.device_factory(self.document['opensync']['device'])
        if self.observe() not in QUIESCENT:
            raise RuntimeError(f'Synchronizer is not quiescent: {self.status}')

        try:
            self.devices.program(self.plan.as_dict())
            for camera, assignment in zip(self.cameras, self.document['cameras'], strict=True):
                stream = self.devices.open_camera(assignment)
                camera.stream = stream
                identity = (camera.slot, camera.serial)
                if (stream.slot, stream.serial) != identity:
                    raise RuntimeError(f'Camera identity does not match {identity}.')
                stream.arm()
                camera.drained = False

            self.transition('Armed')
            if self.capture['start'] == 'software':
                if self.observe() not in QUIESCENT:
                    raise RuntimeError(f'Unexpected status before start: {self.status}')
                with self.controller.condition:
                    if not self.stop_requested.is_set():
                        self.devices.start()
        except Exception as error:
            self.fault(f'Could not prepare or start devices: {error}')
            self.lose_alignment()

        try:
            self.monitor()
        finally:
            if not (self.terminal or self.stop_sent):
                self.request_stop()

    def close_devices(self):
        self.flush_sample(False)

        devices = [camera.stream for camera in self.cameras]
        devices.append(self.devices)
        for device in devices:
            if device is None:
                continue

            try:
                device.close()
            except Exception as error:
                self.fault(f'Device cleanup failed: {error}')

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
        if self.dataset is not None:
            try:
                self.dataset.write_yaml('run.yaml', self.report())
            finally:
                self.dataset.close()


class AcquisitionController:
    """
    Start one worker per new run ID, using a validated plan and trusted roots.

    Concurrent and repeated intents for an existing ID return its snapshot.
    stop signals the worker and wait returns after cleanup and publication.
    Snapshots remain available during the lifetime of this controller.
    """

    def __init__(
        self,
        roots,
        device_factory,
        lock_path=None,
        *,
        start_timeout=5.0,
        drain_timeout=5.0,
        clock=time.monotonic,
        pause=time.sleep,
    ):
        self.roots = dict(roots)
        self.device_factory = device_factory
        self.host = capture_host_lock(lock_path)
        self.start_timeout = start_timeout
        self.drain_timeout = drain_timeout
        self.clock = clock
        self.pause = pause

        self.condition = threading.Condition()
        self._active = None
        self._snapshots = {}

    def _publish(self, snapshot):
        with self.condition:
            if self._active is not None and self._active.stop_requested.is_set():
                snapshot = replace(snapshot, stop_requested=True)
            if self._snapshots.get(snapshot.run_id) != snapshot:
                self._snapshots[snapshot.run_id] = snapshot
                self.condition.notify_all()

    def start(self, run_id, plan, *, image_layout='Per camera'):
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

            try:
                self.host.acquire()
            except Timeout as error:
                raise ProjectError('The capture host is busy.', 409) from error

            try:
                self._active = run
                initial = run.snapshot()
                self._publish(initial)
                threading.Thread(
                    target=self._work,
                    args=(run, image_layout),
                    name='capture-acquisition',
                ).start()
            except BaseException:
                self._active = None
                self._snapshots.pop(run_id, None)
                self.host.release()
                raise

            return initial

    def _work(self, run, image_layout):
        try:
            run.acquire(image_layout)
        except Exception as error:
            run.fault(str(error) or type(error).__name__)
        finally:
            if run.state != 'Draining':
                run.transition('Draining')
            run.close_devices()

            with self.condition:
                try:
                    run.finalize()
                except Exception as error:
                    run.fault(f'Could not finalize dataset: {error}')
                    run.outcome = 'failure'
                finally:
                    self.host.release()
                    self._active = None
                    self._publish(run.snapshot())

    def snapshot(self, run_id):
        with self.condition:
            if run_id not in self._snapshots:
                raise ProjectError('Unknown capture run.', 404)
            return self._snapshots[run_id]

    def stop(self, run_id):
        with self.condition:
            snapshot = self.snapshot(run_id)
            if self._active is not None and self._active.run_id == run_id:
                self._active.stop_requested.set()
                self._publish(snapshot)
            return self._snapshots[run_id]

    def wait(self, run_id):
        with self.condition:
            self.condition.wait_for(lambda: self.snapshot(run_id).state == 'Finalized')
            return self.snapshot(run_id)

    def wait_for_change(self, snapshot):
        with self.condition:
            if snapshot.state != 'Finalized':
                self.condition.wait_for(lambda: self.snapshot(snapshot.run_id) != snapshot)
            return self.snapshot(snapshot.run_id)
