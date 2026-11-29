"""
Open the selected OpenSync and externally triggered Basler streams.

The acquisition controller or utility holds the capture-host lock for
the lifetime of these connections. Camera edge counters identify frames
relative to the baseline taken while the synchronizer is quiescent.
"""

import time
from collections import deque

from serial import Serial

from .acquisition import Frame, QUIESCENT, StreamEvent
from .basler_adapter import BaslerAdapter
from .discovery import scan_opensync
from .opensync_adapter import CommandRejected, apply_finite_sequence, exchange_scpi, finite_settings


class BaslerStream:
    def __init__(self, assignment, roles, pylon):
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.assignment = assignment
        self.roles = roles
        self.pylon = pylon
        self.adapter = BaslerAdapter(None, pylon)
        self.events = deque()
        self.handler = None
        self.camera = None
        self.diagnostics = {'overtrigger_supported': False, 'settings': {}}
        self.baseline = None
        self.last_edge = 0
        self.finish_deadline = None
        self.finished = False

    def _configure(self):
        camera = self.camera
        rising = self.assignment['trigger_edge'] == 'rising'
        activation = 'RisingEdge' if rising else 'FallingEdge'
        configuration = {
            'PixelFormat': self.assignment['pixel_format'],
            'ExposureTime': self.assignment['exposure_us'],
            'TriggerSource': self.assignment['trigger_input'],
            'TriggerActivation': activation,
            'TriggerMode': 'On',
            'CounterSelector': 'Counter1',
            'CounterEventSource': self.assignment['trigger_input'],
            'CounterEventActivation': activation,
            'ChunkModeActive': True,
            'ChunkSelector': 'CounterValue',
            'ChunkEnable': True,
        }
        for name, value in configuration.items():
            try:
                node = getattr(camera, name)
                if node.Value != value:
                    node.SetValue(value)
                actual = node.Value
                self.diagnostics['settings'][name] = actual
                if actual != value:
                    raise RuntimeError(f'read back {actual!r}')
            except Exception as error:
                message = f'{self.serial}: cannot confirm {name}={value}: {error}'
                raise RuntimeError(message) from error

        selector = camera.GetNodeMap().GetNode('EventSelector')
        if selector is not None and 'FrameStartOvertrigger' in selector.Symbolics:
            self._enable_overtrigger()

    def _enable_overtrigger(self):
        events = self.events
        sdk = self.pylon

        class OvertriggerHandler(sdk.CameraEventHandler):
            def OnCameraEvent(self, camera, identifier, node):
                events.append(StreamEvent.OVERTRIGGER)

        self.handler = OvertriggerHandler()
        self.camera.EventSelector.SetValue('FrameStartOvertrigger')
        self.camera.RegisterCameraEventHandler(
            self.handler,
            'EventFrameStartOvertriggerData',
            1,
            sdk.RegistrationMode_Append,
            sdk.Cleanup_None,
            sdk.CameraEventAvailability_Mandatory,
        )
        self.camera.EventNotification.SetValue('On')
        self.diagnostics['overtrigger_supported'] = True

    def arm(self):
        assigned = [{'deviceId': self.slot, 'serial': self.serial}]
        self.adapter.open_devices(assigned, camera_events=True)
        self.camera = self.adapter.devices[self.slot]
        self._configure()

        camera = self.camera
        camera.StartGrabbing(self.pylon.GrabStrategy_OneByOne)
        if camera.CounterStatus.Value != 'CounterActive':
            raise RuntimeError(f'{self.serial}: Counter1 must count physical trigger edges.')
        self.baseline = int(camera.CounterValue.Value)

        ready = camera.CanWaitForFrameTriggerReady() and camera.WaitForFrameTriggerReady(
            1500, self.pylon.TimeoutHandling_Return,
        )
        if not ready:
            raise RuntimeError(f'{self.serial}: cannot confirm FrameTriggerWait readiness.')

    def read_event(self):
        if self.events:
            return self.events.popleft()
        return None

    def read(self):
        if self.finished or self.camera is None or not self.camera.IsGrabbing():
            return StreamEvent.DRAINED
        if self.camera.IsCameraDeviceRemoved():
            raise RuntimeError(f'Basler {self.serial} disconnected.')

        if not self.camera.GetGrabResultWaitObject().Wait(0):
            if self.finish_deadline is None:
                return None

            observed = int(self.camera.CounterValue.Value) - (self.baseline or 0)
            if observed > self.last_edge and time.monotonic() < self.finish_deadline:
                return None
            if observed != self.last_edge:
                self.events.append(StreamEvent.OVERFLOW)

            self.camera.StopGrabbing()
            self.finished = True
            return StreamEvent.DRAINED

        with self.camera.RetrieveResult(100, self.pylon.TimeoutHandling_ThrowException) as result:
            if not result.GrabSucceeded():
                return StreamEvent.OVERFLOW
            pixels = result.Array.copy()
            frame_id = result.GetBlockID()
            timestamp = result.GetTimeStamp()
            try:
                if result.ChunkCounterSelector.Value != 'Counter1':
                    result.ChunkCounterSelector.SetValue('Counter1')
                edge = int(result.ChunkCounterValue.Value) - self.baseline
            except Exception:
                self.events.append(StreamEvent.OVERFLOW)
                return Frame(None, None, pixels)

            if edge != self.last_edge + 1 or result.GetNumberOfSkippedImages():
                self.events.append(StreamEvent.OVERFLOW)
            self.last_edge = edge
            if edge < 1:
                return Frame(None, None, pixels)

            sample, role = divmod(edge - 1, len(self.roles))
            return Frame(sample + 1, self.roles[role], pixels, frame_id, timestamp)

    def finish(self):
        if self.camera is None or not self.camera.IsGrabbing():
            self.finished = True
        self.finish_deadline = time.monotonic() + 1 + self.assignment['exposure_us'] / 1_000_000

    def close(self):
        self.adapter.close()


class HardwareDevices:
    def __init__(self, selector, transcript=None):
        self.transcript = [] if transcript is None else transcript
        self.owns_sequence = False
        self.diagnostics = {}
        found, issues = scan_opensync()
        matches = [device for device in found if device['id'] == selector]
        if len(matches) != 1:
            detail = ' '.join(issues)
            raise RuntimeError(f'OpenSync {selector!r} is unavailable. {detail}'.strip())

        device = matches[0]
        self.port = Serial(device['port'], baudrate=19200, timeout=0.75, write_timeout=0.75)
        try:
            identity = exchange_scpi(self.port, '*IDN?', self.transcript)
            if identity != device['identity']:
                raise RuntimeError('OpenSync identity changed after discovery.')

            for command in (':SYST:FIRM:VERS?', ':SYST:COMM:VERS?'):
                exchange_scpi(self.port, command, self.transcript)
        except Exception:
            self.port.close()
            raise

    def program(self, plan):
        self.roles = plan['sequence']['frame_roles']
        settings = finite_settings(plan)
        status = exchange_scpi(self.port, ':DEV:STAT?', self.transcript)
        if status not in QUIESCENT:
            raise RuntimeError(f'The selected OpenSync must be idle. It reported {status}.')

        self.owns_sequence = True
        apply_finite_sequence(self.port, settings, self.transcript)

    def arm_sequence(self):
        if self.status() not in QUIESCENT:
            raise RuntimeError('OpenSync left idle before the cameras were ready.')

        exchange_scpi(self.port, ':PULS0:STAT 1', self.transcript)
        if exchange_scpi(self.port, ':PULS0:STAT?', self.transcript) != '1':
            raise RuntimeError('OpenSync did not confirm the armed clock.')

    def apply_idle(self, plan):
        try:
            self.program(plan)
        except Exception:
            try:
                self.close()
            finally:
                self.port.close()
            raise
        else:
            self.port.close()

    def open_camera(self, assignment):
        try:
            from pypylon import pylon
        except ImportError as error:
            raise RuntimeError('Install the OpenCapture hardware extra and Basler pylon.') from error

        stream = BaslerStream(assignment, self.roles, pylon)
        self.diagnostics[stream.slot] = stream.diagnostics
        return stream

    def status(self):
        return exchange_scpi(self.port, ':DEV:STAT?')

    def start(self):
        exchange_scpi(self.port, ':DEV:START', self.transcript)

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

        status = self.status()
        if status not in QUIESCENT:
            raise RuntimeError(f'OpenSync has not confirmed stop: {status}.')

        exchange_scpi(self.port, ':PULS0:STAT 0', self.transcript)
        if exchange_scpi(self.port, ':PULS0:STAT?', self.transcript) != '0':
            raise RuntimeError('OpenSync clock disable could not be confirmed.')
        self.owns_sequence = False

    def close(self):
        if self.port.is_open:
            self.disarm_sequence()
            self.port.close()
