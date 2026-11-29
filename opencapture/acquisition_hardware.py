"""
Open the selected OpenSync and externally triggered Basler streams.

The acquisition controller or utility holds the capture-host lock for
the lifetime of these connections. Camera edge counters identify frames
relative to each camera's own input. Sample confirmation also requires
timing evidence from the armed streams.
"""

import math
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from fractions import Fraction

from serial import Serial

from .acquisition import DEFAULT_DRAIN_TIMEOUT, Frame, QUIESCENT, StreamEvent
from .basler_adapter import BaslerAdapter
from .discovery import opensync_identity, scan_opensync
from .opensync_adapter import CommandRejected, apply_finite_sequence, exchange_scpi, finite_settings


class BaslerStream:
    requires_complete_sequence = True

    def __init__(
        self,
        assignment,
        roles,
        pylon,
        capture=None,
        cancel_preparation=None,
        *,
        sync_period_ppm=None,
    ):
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.assignment = assignment
        self.roles = roles
        self.capture = capture
        self.cancel_preparation = cancel_preparation
        self.clock_anchor = None
        self.timestamp_hz = None
        self.previous_ticks = None
        self.sync_period_ppm = sync_period_ppm
        self.pair_ticks = None
        self.timing_fault = False
        self.pylon = pylon
        self.adapter = BaslerAdapter(None, pylon)
        self.events = deque()
        self.handler = None
        self.camera = None
        self.session = None
        self.reader = None
        self.diagnostics = {'overtrigger_supported': False, 'settings': {}}
        self.frame_start_counter = False
        self.baseline = None
        self.last_edge = 0
        self.finish_deadline = None
        self.finished = False
        self.cutoff_requested = False
        self.input_edges = None
        self.disconnected = False

    def _set_feature(self, name, value):
        try:
            feature = getattr(self.camera, name)
            if feature.Value != value:
                feature.SetValue(value)

            actual = feature.Value
            self.diagnostics['settings'][name] = actual
            if actual != value:
                raise RuntimeError(f'read back {actual!r}')
        except Exception as error:
            message = f'{self.serial}: cannot confirm {name}={value}: {error}'
            raise RuntimeError(message) from error

    def _configure(self):
        camera = self.camera
        rising = self.assignment['trigger_edge'] == 'rising'
        activation = 'RisingEdge' if rising else 'FallingEdge'
        trigger = self.assignment['trigger_input']
        self._set_feature('PixelFormat', self.assignment['pixel_format'])
        self._set_feature('ExposureTime', self.assignment['exposure_us'])
        self._set_feature('TriggerSource', trigger)
        self._set_feature('TriggerActivation', activation)
        self._set_feature('TriggerMode', 'On')

        self._set_feature('CounterSelector', 'Counter1')
        sources = camera.CounterEventSource.Symbolics
        if trigger in sources or 'FrameStart' not in sources:
            self._set_feature('CounterEventSource', trigger)
            self._set_feature('CounterEventActivation', activation)
        else:
            # FrameStart counts accepted exposures. It cannot identify a
            # missed input edge or establish the phase of an A/B sequence.
            if len(self.roles) != 1:
                message = (
                    f'{self.serial}: Double Exposure requires a counter '
                    f'on {trigger}. Available sources: {list(sources)}.'
                )
                raise RuntimeError(message)

            self._set_feature('CounterEventSource', 'FrameStart')
            self.frame_start_counter = True

        self._set_feature('ChunkModeActive', True)
        self._set_feature('ChunkSelector', 'CounterValue')
        self._set_feature('ChunkEnable', True)

        selector = camera.GetNodeMap().GetNode('EventSelector')
        if selector is not None and 'FrameStartOvertrigger' in selector.Symbolics:
            self._enable_overtrigger()
        elif self.frame_start_counter:
            raise RuntimeError(f'{self.serial}: FrameStartOvertrigger events are required.')

    def _enable_overtrigger(self):
        events = self.events
        sdk = self.pylon

        class OvertriggerHandler(sdk.CameraEventHandler):
            def OnCameraEvent(self, camera, identifier, node):
                events.append(StreamEvent.OVERTRIGGER)

        self.handler = OvertriggerHandler()
        self._set_feature('EventSelector', 'FrameStartOvertrigger')
        self.camera.RegisterCameraEventHandler(
            self.handler,
            'EventFrameStartOvertriggerData',
            1,
            sdk.RegistrationMode_Append,
            sdk.Cleanup_None,
            sdk.CameraEventAvailability_Mandatory,
        )
        self._set_feature('EventNotification', 'On')
        self.diagnostics['overtrigger_supported'] = True

    @contextmanager
    def camera_session(self):
        assigned = [{'deviceId': self.slot, 'serial': self.serial}]
        # The run owns this stream before opening. Its bounded close also
        # restores a partial configuration if open_devices raises.
        self.adapter.open_devices(assigned, camera_events=True)
        try:
            yield self.adapter.devices[self.slot]
        finally:
            self.adapter.close()

    def arm(self):
        session = ExitStack()
        self.camera = session.enter_context(self.camera_session())
        self.session = session
        if self.cancel_preparation is not None and self.cancel_preparation.is_set():
            return

        self._configure()

        camera = self.camera
        if self.capture is not None:
            profile = self.assignment['profile']
            if profile['triggerDelayUs'] is None or profile['triggerJitterUs'] is None:
                message = (
                    f'{self.serial}: qualify trigger delay and jitter in the '
                    'camera profile to align hardware samples.'
                )
                raise RuntimeError(message)

            if profile.get('clockDriftPpm') is None:
                message = (
                    f'{self.serial}: qualify the camera clock rate bound '
                    'in the camera profile before arming.'
                )
                raise RuntimeError(message)

            if self.sync_period_ppm is None:
                raise RuntimeError('Qualify the OpenSync to host period tolerance before arming.')

            if len(self.roles) == 2:
                self._configure_pair_timing()

            try:
                self.clock_anchor = self.adapter.timestamp_latch(self.slot)
            except Exception as error:
                message = f'{self.serial}: cannot latch the camera timestamp: {error}'
                raise RuntimeError(message) from error

        if self.cancel_preparation is not None and self.cancel_preparation.is_set():
            return

        camera.StartGrabbing(self.pylon.GrabStrategy_OneByOne)
        if not self.frame_start_counter:
            if camera.CounterStatus.Value != 'CounterActive':
                raise RuntimeError(f'{self.serial}: Counter1 must count physical trigger edges.')
            self.baseline = int(camera.CounterValue.Value)

        ready = camera.CanWaitForFrameTriggerReady() and camera.WaitForFrameTriggerReady(
            1500, self.pylon.TimeoutHandling_Return,
        )
        if not ready:
            raise RuntimeError(f'{self.serial}: cannot confirm FrameTriggerWait readiness.')

    def _configure_pair_timing(self):
        nodes = self.camera.GetNodeMap()
        for name in ('GevTimestampTickFrequency', 'TimestampTickFrequency'):
            node = nodes.GetNode(name)
            if node is not None and node.Value > 0:
                self.timestamp_hz = int(node.Value)
                self.diagnostics['settings'][name] = self.timestamp_hz
                break
        else:
            message = f'{self.serial}: Double Exposure requires a readable timestamp frequency.'
            raise RuntimeError(message)

        profile = self.assignment['profile']
        camera_drift = Fraction(str(profile['clockDriftPpm'])) / 1_000_000
        sync_drift = Fraction(str(self.sync_period_ppm)) / 1_000_000
        jitter = 2 * Fraction(str(profile['triggerJitterUs']))
        ticks_per_us = Fraction(self.timestamp_hz, 1_000_000)

        def tick_range(gap):
            # OpenSync bounds duration on the host clock. Each camera
            # timestamp can shift by trigger jitter and rounds to a tick.
            shortest = max(0, gap * (1 - sync_drift) - jitter)
            longest = gap * (1 + sync_drift) + jitter
            return (
                math.floor(shortest * (1 - camera_drift) * ticks_per_us),
                math.ceil(longest * (1 + camera_drift) * ticks_per_us),
            )

        spacing = Fraction(str(self.capture['interframe_us']))
        self.pair_ticks = tick_range(spacing)
        frequency = self.capture['repetition_frequency_hz']
        if frequency and self.capture['samples'] > 1:
            period = 1_000_000 / Fraction(str(frequency))
            gap_low, gap_high = tick_range(period - spacing)
            pair_low, pair_high = self.pair_ticks
            if gap_low <= pair_high and pair_low <= gap_high:
                message = (
                    f'{self.serial}: A/B timing cannot distinguish the '
                    'interframe interval from the interval between pairs.'
                )
                raise RuntimeError(message)

    def read_event(self):
        if self.events:
            return self.events.popleft()
        return None

    def _trigger_window(self, ticks):
        first_lo, first_hi, first_ticks = self.clock_anchor
        last_lo, last_hi, last_ticks = self.adapter.timestamp_latch(self.slot)
        if not first_ticks < ticks <= last_ticks:
            raise RuntimeError('Exposure timestamp is outside the camera clock latches.')

        profile = self.assignment['profile']
        bound = profile.get('clockDriftPpm')
        if bound is None:
            raise RuntimeError('Qualify the camera clock rate bound in the camera profile.')

        # For the earliest exposure, ticks accrue at the fastest allowed
        # rate before exposure and the slowest afterwards. Reverse those
        # rates for the latest exposure. The unknown nominal rate cancels.
        drift = Fraction(str(bound)) / 1_000_000
        before = ticks - first_ticks
        after = last_ticks - ticks
        # Subtracting two integer timestamps leaves up to one tick of
        # uncertainty in either direction. The final latch follows exposure.
        short = (before - 1) * (1 - drift)
        long = (before + 1) * (1 + drift)
        earliest = short / (short + (after + 1) * (1 + drift))
        latest = long / (long + max(0, after - 1) * (1 - drift))
        early = first_lo + math.floor((last_lo - first_lo) * earliest)
        late = first_hi + math.ceil((last_hi - first_hi) * latest)

        delay = profile['triggerDelayUs'] * 1000
        jitter = profile['triggerJitterUs'] * 1000
        return math.floor(early - delay - jitter), math.ceil(late - delay + jitter)

    def _pair_identity(self, edge, ticks):
        if self.pair_ticks is None or self.timing_fault:
            return None, None

        sample, phase = divmod(edge - 1, 2)
        previous = self.previous_ticks
        self.previous_ticks = ticks
        if previous is not None:
            interval = ticks - previous
            low, high = self.pair_ticks
            within_pair = low <= interval <= high
            if interval <= 0 or within_pair != bool(phase):
                spacing = self.capture['interframe_us']
                elapsed = interval * 1_000_000 / self.timestamp_hz
                self.timing_fault = True
                self.diagnostics['pairing_error'] = (
                    f'Edge {edge}: measured interval {elapsed:g} µs does not '
                    f'distinguish the programmed A/B spacing of {spacing:g} µs.'
                )

        if self.timing_fault or ticks <= 0:
            return None, None
        return sample + 1, self.roles[phase]

    def begin_read(self):
        # A timestamp latch or grab can block inside the SDK. Keep at most
        # one outstanding read for this camera until its result is collected.
        if self.reader is None:
            self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.slot)
        return self.reader.submit(self.read)

    def read(self):
        if self.finished or self.camera is None:
            return StreamEvent.DRAINED
        if not self.disconnected and self.camera.IsCameraDeviceRemoved():
            self.disconnected = True
            self.events.append(StreamEvent.DISCONNECTED)

        grabbing = not self.disconnected and self.camera.IsGrabbing()
        draining = self.disconnected or self.cutoff_requested or self.input_edges is not None
        if not grabbing and not draining:
            return StreamEvent.DRAINED

        if not self.camera.GetGrabResultWaitObject().Wait(0):
            if grabbing and self.finish_deadline is None:
                return None

            live_counter = not (self.frame_start_counter or self.cutoff_requested)
            if grabbing and live_counter and self.baseline is not None:
                observed = int(self.camera.CounterValue.Value) - self.baseline
                if observed < max(self.last_edge, self.input_edges or 0):
                    self.events.append(StreamEvent.OVERFLOW)
                self.input_edges = max(observed, self.input_edges or 0)

            missing = self.input_edges is not None and self.input_edges > self.last_edge
            settling = self.frame_start_counter or self.cutoff_requested or missing
            if grabbing and settling and time.monotonic() < self.finish_deadline:
                return None

            if missing:
                self.events.append(StreamEvent.INPUT_GAP)
            self.finished = True
            return StreamEvent.DRAINED

        with self.camera.RetrieveResult(100, self.pylon.TimeoutHandling_ThrowException) as result:
            if not result.GrabSucceeded():
                return StreamEvent.OVERFLOW
            pixels = result.Array.copy()

            frame_id = None
            timestamp = None
            try:
                frame_id = result.GetBlockID()
                timestamp = result.GetTimeStamp()
                skipped = result.GetNumberOfSkippedImages()
                if not self.frame_start_counter:
                    if result.ChunkCounterSelector.Value != 'Counter1':
                        result.ChunkCounterSelector.SetValue('Counter1')

                count = int(result.ChunkCounterValue.Value)
                if self.baseline is None and self.frame_start_counter:
                    self.baseline = count - 1
                edge = count - self.baseline
            except Exception as error:
                self.timing_fault = True
                message = f'Cannot identify grab from {self.serial}: {error}'
                self.diagnostics['pairing_error'] = message
                self.events.append(StreamEvent.OVERFLOW)
                return Frame(
                    None,
                    None,
                    pixels,
                    frame_id,
                    timestamp,
                    timing_error=message,
                )

            if skipped or edge <= self.last_edge:
                self.events.append(StreamEvent.OVERFLOW)
            elif edge > self.last_edge + 1:
                event = StreamEvent.OVERFLOW if self.frame_start_counter else StreamEvent.INPUT_GAP
                self.events.append(event)
                self.timing_fault = True

            self.last_edge = edge
            window = None
            if self.clock_anchor is not None and not self.timing_fault:
                try:
                    window = self._trigger_window(timestamp)
                except Exception as error:
                    self.timing_fault = True
                    self.diagnostics['pairing_error'] = str(error)

            if len(self.roles) == 1 and window is not None:
                return Frame(edge, self.roles[0], pixels, frame_id, timestamp, window)

            sample, role = self._pair_identity(edge, timestamp)
            error = self.diagnostics.get('pairing_error')
            return Frame(sample, role, pixels, frame_id, timestamp, window, error)

    def stop_accepting_triggers(self):
        if self.camera is None or not self.camera.IsGrabbing():
            return

        # Ignore external edges after AcquisitionStop, but retain the last
        # input count for comparison with the final transferred chunk.
        if not self.frame_start_counter and self.baseline is not None:
            try:
                observed = int(self.camera.CounterValue.Value) - self.baseline
            except Exception as error:
                self.diagnostics['counter_error'] = str(error)
                self.events.append(StreamEvent.OVERFLOW)
            else:
                self.input_edges = max(self.input_edges or 0, observed)

        self.cutoff_requested = True
        try:
            # Stop exposures on the device while leaving pylon's host
            # grab queue available to RetrieveResult during the drain.
            self.camera.AcquisitionStop.Execute()
        except Exception as error:
            message = f'{self.serial}: cannot confirm the camera trigger cutoff: {error}'
            raise RuntimeError(message) from error

    def finish_by(self, deadline):
        # An empty host queue cannot prove a FrameStart transfer is over.
        self.finish_deadline = deadline

    def finish(self):
        self.finish_by(time.monotonic() + DEFAULT_DRAIN_TIMEOUT)

    def close(self):
        if self.reader is not None:
            self.reader.shutdown()
            self.reader = None

        session, self.session = self.session, None
        if session is None:
            # Opening or a previous settings restoration may have failed.
            self.adapter.close()
        else:
            session.close()


class HardwareDevices:
    def __init__(self, selector, transcript=None, *, registry=None):
        self.selector = selector
        self.registry = registry
        self.identity = None
        self.transcript = [] if transcript is None else transcript
        self.owns_sequence = False
        self.cleanup_status = None
        self.diagnostics = {}
        self.session = ExitStack()
        self.port = self.session.enter_context(self.serial_session())

    @contextmanager
    def serial_session(self):
        scan = self.registry.load('opensync').scan if self.registry is not None else scan_opensync
        found, issues = scan()
        matches = []
        native = self.selector.startswith('opensync:')
        for device in found:
            serial = device.get('serial')
            canonical = f'opensync:{serial}' if serial else device['id']
            legacy = not native and self.selector in (device['id'], device['port'])
            same_identity = self.identity is not None and device['identity'] == self.identity
            if canonical == self.selector or legacy or same_identity:
                matches.append(device)

        if len(matches) != 1:
            detail = ' '.join(issues)
            message = (
                f'OpenSync {self.selector!r} is unavailable or ambiguous. '
                'Refresh Assign Synchronizers and save the identified device.'
            )
            raise RuntimeError(f'{message} {detail}'.strip())

        device = matches[0]
        port = Serial(device['port'], baudrate=19200, timeout=0.75, write_timeout=0.75)
        try:
            identity = exchange_scpi(port, '*IDN?', self.transcript)
            changed = self.identity is not None and identity != self.identity
            reported = opensync_identity(identity)
            if reported is None:
                raise RuntimeError('The selected port did not identify as OpenSync.')

            canonical = f'opensync:{reported[0]}'
            wrong_serial = native and self.selector != canonical
            if changed or wrong_serial or identity != device['identity']:
                raise RuntimeError('OpenSync identity changed after discovery.')

            for command in (':SYST:FIRM:VERS?', ':SYST:COMM:VERS?'):
                exchange_scpi(port, command, self.transcript)

            self.identity = identity
            self.selector = canonical
            yield port
        finally:
            port.close()

    def program(self, plan):
        self.program_until_stopped(plan, None)

    def program_until_stopped(self, plan, stop_requested):
        self.cancel_preparation = stop_requested
        self.roles = plan['sequence']['frame_roles']
        self.capture = plan['capture']
        self.sync_period_ppm = plan['opensync']['profile'].get('clockDriftPpm')

        external = self.capture['timing'] == 'hardware'
        lone_stream = len(plan['cameras']) == 1
        if external and lone_stream and self.capture['samples'] > 1:
            message = (
                'One Basler camera cannot verify repeated external sample triggers. '
                'Select free-run timing, one sample, or a second wired camera.'
            )
            raise RuntimeError(message)

        settings = finite_settings(plan)
        status = exchange_scpi(self.port, ':DEV:STAT?', self.transcript)
        if status not in QUIESCENT:
            raise RuntimeError(f'The selected OpenSync must be idle. It reported {status}.')

        self.owns_sequence = True
        apply_finite_sequence(
            self.port,
            settings,
            self.transcript,
            stop_requested,
        )

    def arm_sequence(self):
        if self.status() not in QUIESCENT:
            raise RuntimeError('OpenSync left idle before the cameras were ready.')

        exchange_scpi(self.port, ':PULS0:STAT 1', self.transcript)
        enabled_ns = time.perf_counter_ns()
        if exchange_scpi(self.port, ':PULS0:STAT?', self.transcript) != '1':
            raise RuntimeError('OpenSync did not confirm the armed clock.')

        return enabled_ns

    def apply_idle(self, plan):
        try:
            self.program(plan)
        finally:
            self.close()

    def open_camera(self, assignment):
        try:
            from pypylon import pylon
        except ImportError as error:
            raise RuntimeError('Install the OpenCapture hardware extra and Basler pylon.') from error

        stream = BaslerStream(
            assignment,
            self.roles,
            pylon,
            self.capture,
            self.cancel_preparation,
            sync_period_ppm=self.sync_period_ppm,
        )
        self.diagnostics[stream.slot] = stream.diagnostics
        return stream

    def status(self):
        return exchange_scpi(self.port, ':DEV:STAT?')

    def start(self):
        exchange_scpi(self.port, ':DEV:START', self.transcript)
        return self.transcript[-1]['write_completed_ns']

    def stop(self):
        if not self.owns_sequence:
            return

        try:
            exchange_scpi(self.port, ':DEV:STOP', self.transcript)
        except CommandRejected:
            # The firmware may acknowledge with an error while aborting or already idle.
            if self.status() not in (*QUIESCENT, 'ABORT_REQUESTED', 'ABORTING'):
                raise

    def disarm_sequence(self):
        if not self.owns_sequence:
            return

        status = exchange_scpi(self.port, ':DEV:STAT?', self.transcript)
        if status not in QUIESCENT:
            raise RuntimeError(f'OpenSync has not confirmed stop: {status}.')

        exchange_scpi(self.port, ':PULS0:STAT 0', self.transcript)
        if exchange_scpi(self.port, ':PULS0:STAT?', self.transcript) != '0':
            raise RuntimeError('OpenSync clock disable could not be confirmed.')
        self.owns_sequence = False
        return status

    def close(self):
        reconnect = self.owns_sequence and not self.port.is_open
        if reconnect:
            self.port = self.session.enter_context(self.serial_session())

        try:
            if reconnect:
                status = self.status()
                if status in ('ARMING', 'RUNNING', 'DISARMING'):
                    self.stop()

                deadline = time.monotonic() + 4
                while status not in QUIESCENT and time.monotonic() < deadline:
                    time.sleep(0.025)
                    status = self.status()

            if self.owns_sequence:
                self.cleanup_status = self.disarm_sequence()
            return self.cleanup_status
        finally:
            self.session.close()
            if self.port.is_open:
                # A failed close can leave the serial driver holding the port.
                self.port.close()
