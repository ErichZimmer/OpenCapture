import tempfile
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from PIL import Image

from .camera_adapter import DEFAULT_DRAIN_TIMEOUT, CameraAdapter, Frame, StreamEvent
from .capture_rig import SynchronizationLost
from .validation import ProjectError


class PylonCamera:
    def __init__(self, pylon, serial):
        self.pylon = pylon
        self.serial = serial
        self.camera = None
        self.folder = None
        self.snapshot = None

    def _attach(self, *, camera_events):
        factory = self.pylon.TlFactory.GetInstance()
        devices = factory.EnumerateDevices()
        matches = [info for info in devices if info.GetSerialNumber() == self.serial]
        if len(matches) != 1:
            if self.snapshot is not None:
                raise RuntimeError(
                    f'Cannot locate Basler {self.serial} to restore its settings. '
                    'Reconnect it and retry cleanup.'
                )
            raise RuntimeError(f'Basler serial {self.serial} is unavailable or ambiguous.')

        camera = self.pylon.InstantCamera(factory.CreateDevice(matches[0]))
        self.camera = camera
        # The default pylon configuration changes trigger mode on open.
        camera.RegisterConfiguration(
            self.pylon.ConfigurationEventHandler(),
            self.pylon.RegistrationMode_ReplaceAll,
            self.pylon.Cleanup_Delete,
        )
        if camera_events:
            camera.GrabCameraEvents.SetValue(True)
        camera.Open()
        return camera

    def open(self, *, calibration=False):
        camera = self._attach(camera_events=True)
        self.folder = tempfile.TemporaryDirectory(prefix='opencapture-camera-settings-')
        snapshot = Path(self.folder.name) / 'camera.pfs'
        self.pylon.FeaturePersistence.Save(str(snapshot), camera.GetNodeMap())
        self.snapshot = snapshot

        monochrome = ('Mono8', 'Mono10', 'Mono12', 'Mono16')
        if calibration and camera.PixelFormat.Value not in monochrome:
            raise RuntimeError(f'{self.serial} requires an unpacked monochrome pixel format.')

        if camera.GetNodeMap().GetNode('ExposureAuto') is not None:
            camera.ExposureAuto.SetValue('Off')
        camera.ExposureMode.SetValue('Timed')
        camera.AcquisitionMode.SetValue('Continuous')

        for selector in camera.TriggerSelector.Symbolics:
            camera.TriggerSelector.SetValue(selector)
            if camera.TriggerMode.Value != 'Off':
                camera.TriggerMode.SetValue('Off')

        camera.TriggerSelector.SetValue('FrameStart')
        return camera

    def _discard(self):
        if self.camera is not None:
            self.camera.DestroyDevice()
            self.camera = None

    def close(self):
        if self.camera is not None and self.camera.IsCameraDeviceRemoved():
            self._discard()

        try:
            if self.camera is None and self.snapshot is not None:
                self._attach(camera_events=False)

            if self.camera is not None and self.camera.IsGrabbing():
                self.camera.StopGrabbing()
            if self.snapshot is not None:
                if not self.camera.IsOpen():
                    self.camera.Open()
                self.pylon.FeaturePersistence.Load(
                    str(self.snapshot),
                    self.camera.GetNodeMap(),
                    True,
                )
                self.snapshot = None
        except Exception as error:
            # The transport can fail before pylon reports removal.
            self._discard()
            raise RuntimeError(str(error)) from error

        if self.camera is not None:
            self.camera.Close()
            self.camera = None
        if self.folder is not None:
            self.folder.cleanup()
            self.folder = None


class BaslerStream:
    requires_complete_sequence = True

    def __init__(
        self,
        assignment,
        roles,
        pylon=None,
        cancel_preparation=None,
        *,
        camera=None,
    ):
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.assignment = assignment
        self.roles = roles
        self.cancel_preparation = cancel_preparation
        self.pylon = pylon
        self.borrowed = camera is not None
        self.connection = None
        self.events = deque()
        self.handler = None
        self.camera = camera
        self.session = None
        self.reader = None
        self.diagnostics = {'overtrigger_supported': False, 'settings': {}}
        self.frame_start_counter = False
        self.baseline = None
        self.last_edge = 0
        self.sequence_intact = True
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
        if self.pylon is None:
            self.pylon = _pylon(self.assignment)
        self.connection = PylonCamera(self.pylon, self.serial)
        # After a partial open the controller retries restoration in its
        # bounded cleanup worker, so a stalled restore cannot block arm().
        camera = self.connection.open()
        try:
            yield camera
        finally:
            self.connection.close()

    def arm(self):
        if self.camera is None:
            session = ExitStack()
            self.camera = session.enter_context(self.camera_session())
            self.session = session

        if self.cancel_preparation is not None and self.cancel_preparation.is_set():
            return

        self._set_feature('TriggerMode', 'Off')
        self._configure()

        camera = self.camera
        if self.cancel_preparation is not None and self.cancel_preparation.is_set():
            return

        camera.StartGrabbing(self.pylon.GrabStrategy_OneByOne)
        if not self.frame_start_counter:
            if camera.CounterStatus.Value != 'CounterActive':
                raise RuntimeError(f'{self.serial}: Counter1 must count physical trigger edges.')
            self.baseline = int(camera.CounterValue.Value)

        self.verify_ready()

    def verify_ready(self):
        camera = self.camera
        disconnected = f'Basler {self.serial} disconnected before start.'
        if camera is None or camera.IsCameraDeviceRemoved():
            raise RuntimeError(disconnected)
        if not camera.IsGrabbing():
            raise RuntimeError(f'Basler {self.serial} stopped grabbing before start.')

        ready = (
            camera.CanWaitForFrameTriggerReady()
            and camera.WaitForFrameTriggerReady(
                1500, self.pylon.TimeoutHandling_Return,
            )
        )
        if camera.IsCameraDeviceRemoved():
            raise RuntimeError(disconnected)
        if not ready:
            message = f'{self.serial}: cannot confirm FrameTriggerWait readiness.'
            raise RuntimeError(message)
        if self.events:
            fault = self.events[0].value.replace('_', ' ')
            raise RuntimeError(f'Basler {self.serial} reported {fault} before start.')

        queued = camera.GetGrabResultWaitObject().Wait(0)
        edges = self.counted_input_edges()
        if queued or (edges is not None and edges != 0):
            message = (
                f'Basler {self.serial} received a camera trigger '
                'before capture start.'
            )
            raise RuntimeError(message)

    def frame_size_bytes(self):
        mono8 = self.assignment['pixel_format'] == 'Mono8'
        bytes_per_pixel = 1 if mono8 else 2
        width = self.camera.Width.Value
        height = self.camera.Height.Value
        return width * height * bytes_per_pixel

    def read_event(self):
        if self.events:
            return self.events.popleft()
        return None

    @property
    def identifies_trigger_edges(self):
        return not self.frame_start_counter

    def counted_input_edges(self):
        if self.frame_start_counter or self.baseline is None:
            return None

        return int(self.camera.CounterValue.Value) - self.baseline

    def begin_read(self):
        # Keep one outstanding read per camera while the SDK owns the grab.
        if self.reader is None:
            self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.slot)
        return self.reader.submit(self.read)

    def _observe_disconnect(self):
        if not self.disconnected and self.camera.IsCameraDeviceRemoved():
            self.disconnected = True
            self.events.append(StreamEvent.DISCONNECTED)

        return self.disconnected

    def read(self):
        if self.finished or self.camera is None:
            return StreamEvent.DRAINED

        self._observe_disconnect()
        try:
            return self._read_grab()
        except Exception:
            if not self._observe_disconnect():
                raise

            self.finished = True
            return StreamEvent.DRAINED

    def _read_grab(self):
        grabbing = not self.disconnected and self.camera.IsGrabbing()
        draining = self.disconnected or self.cutoff_requested or self.input_edges is not None
        if not grabbing and not draining:
            return StreamEvent.DRAINED

        if not self.camera.GetGrabResultWaitObject().Wait(0):
            if grabbing and self.finish_deadline is None:
                return None

            if grabbing and not self.cutoff_requested:
                observed = self.counted_input_edges()
                if observed is not None:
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
                frame_id = int(result.GetBlockID())
                timestamp = int(result.GetTimeStamp())
            except Exception as error:
                self.diagnostics['frame_metadata_error'] = str(error)

            try:
                skipped = result.GetNumberOfSkippedImages()
                if not self.frame_start_counter:
                    selector = result.ChunkCounterSelector
                    if selector.Value != 'Counter1':
                        selector.SetValue('Counter1')

                count = int(result.ChunkCounterValue.Value)
                if self.baseline is None:
                    self.baseline = count - 1

                edge = count - self.baseline
            except Exception as error:
                self.sequence_intact = False
                self.diagnostics['counter_error'] = str(error)
                self.events.append(StreamEvent.OVERFLOW)
                return Frame(None, None, pixels, frame_id, timestamp)

            if skipped or edge <= self.last_edge:
                self.sequence_intact = False
                self.events.append(StreamEvent.OVERFLOW)
            elif edge > self.last_edge + 1:
                self.sequence_intact = False
                event = (
                    StreamEvent.OVERFLOW if self.frame_start_counter
                    else StreamEvent.INPUT_GAP
                )
                self.events.append(event)

            self.last_edge = max(self.last_edge, edge)
            if not self.sequence_intact:
                return Frame(None, None, pixels, frame_id, timestamp)

            sample, phase = divmod(edge - 1, len(self.roles))
            return Frame(
                sample + 1, self.roles[phase], pixels, frame_id, timestamp,
            )

    def stop_accepting_triggers(self):
        if self.camera is None or self._observe_disconnect():
            return
        if not self.camera.IsGrabbing():
            return

        # Ignore external edges after AcquisitionStop, but retain the last
        # input count for comparison with the final transferred chunk.
        try:
            observed = self.counted_input_edges()
        except Exception as error:
            self.diagnostics['counter_error'] = str(error)
            self.events.append(StreamEvent.OVERFLOW)
        else:
            if observed is not None:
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

        if self.borrowed:
            camera = self.camera
            if not camera.IsCameraDeviceRemoved() and camera.IsGrabbing():
                camera.StopGrabbing()
            if self.handler is not None:
                camera.DeregisterCameraEventHandler(
                    self.handler, 'EventFrameStartOvertriggerData',
                )
                self.handler = None
            return

        session, self.session = self.session, None
        if session is not None:
            session.close()
        elif self.connection is not None:
            self.connection.close()


def _pylon(assignment):
    device = assignment.get('device_id', '')
    if device and not device.startswith('gentl:'):
        raise ProjectError(f'The GenICam adapter cannot open camera ID {device!r}.')
    if device:
        vendor = device.split(':', 2)[1]
        if vendor.casefold().split(' ', 1)[0] != 'basler':
            raise ProjectError(
                'The bundled GenICam capture driver supports Basler cameras. '
                f'Select a camera adapter for {vendor}.'
            )

    try:
        from pypylon import pylon
    except (ImportError, OSError) as error:
        message = f'Cannot load the Basler pypylon runtime: {error}'
        raise RuntimeError(message) from error

    return pylon


class GenICamAdapter(CameraAdapter):
    def __init__(self):
        self.connection = None
        self.camera = None

    @classmethod
    def scan(cls, producers=None):
        from .discovery import scan_genicam

        return scan_genicam(producers)

    @staticmethod
    def producer_paths(state=None):
        from .discovery import basler_producers

        return basler_producers(state)

    def create_stream(self, assignment, roles, cancelled=None):
        pylon = self.connection.pylon if self.connection else None
        return BaslerStream(
            assignment,
            roles,
            pylon,
            cancelled,
            camera=self.camera,
        )

    def connect(self, assignment):
        self.connection = PylonCamera(_pylon(assignment), assignment['serial'])
        self.camera = self.connection.open(calibration=True)

    @property
    def exposure_us(self):
        return self.camera.ExposureTime.Value

    @property
    def exposure_limits(self):
        exposure = self.camera.ExposureTime
        return exposure.Min, exposure.Max

    @property
    def pixel_format(self):
        return self.camera.PixelFormat.Value

    def set_exposure(self, exposure_us):
        self.camera.ExposureTime.SetValue(exposure_us)

    def preview(self):
        self.camera.TriggerMode.SetValue('Off')
        timeout = 1000 + int(self.exposure_us / 1000)

        with self.camera.GrabOne(timeout) as result:
            if not result.GrabSucceeded():
                reason = result.GetErrorDescription()
                raise SynchronizationLost(f'Basler rejected the frame: {reason}')

            frame = Image.fromarray(result.Array).copy()
            frame.info['sensorBits'] = int(self.pixel_format.removeprefix('Mono'))
            return frame

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.camera = None
            self.connection = None


# Previously deployed GenICam registration files import this name.
BaslerAdapter = GenICamAdapter
