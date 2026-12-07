import math
import tempfile
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from ..calibration.rig import SynchronizationLost
from ..validation import ProjectError
from .camera import (
    DEFAULT_DRAIN_TIMEOUT,
    CameraAdapter,
    Frame,
    StreamEvent,
    sensor_requested,
)

BINNING_AXES = ('BinningHorizontal', 'BinningVertical')


class PylonCamera:
    def __init__(self, pylon, serial):
        self.pylon = pylon
        self.serial = serial
        self.camera = None
        self.folder = None
        self.snapshot = None
        self.reset_sensor = None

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

    def open(self):
        camera = self._attach(camera_events=True)
        self.folder = tempfile.TemporaryDirectory(prefix='opencapture-camera-settings-')
        snapshot = Path(self.folder.name) / 'camera.pfs'
        self.pylon.FeaturePersistence.Save(str(snapshot), camera.GetNodeMap())
        self.snapshot = snapshot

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

                # Restore full dimensions before replaying a saved ROI.
                if self.reset_sensor is not None:
                    self.reset_sensor(self.camera)

                self.pylon.FeaturePersistence.Load(
                    str(self.snapshot),
                    self.camera.GetNodeMap(),
                    True,
                )

                # Some snapshots include the binning factors themselves.
                if self.reset_sensor is not None:
                    self.reset_sensor(self.camera)
                    self.reset_sensor = None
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
    overtrigger_node = 'EventFrameStartOvertriggerData'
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
        sensor_requested(assignment)
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.assignment = assignment
        self.roles = roles
        self.cancel_preparation = cancel_preparation
        self.pylon = pylon
        self.connection = None
        self.events = deque()
        self.handler = None
        self.camera = camera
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
        if self.assignment.get('shutter_mode') != 'piv_fixed':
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

        self._set_feature('EventSelector', 'FrameStartOvertrigger')
        handler = OvertriggerHandler()
        self.camera.RegisterCameraEventHandler(
            handler,
            self.overtrigger_node,
            1,
            sdk.RegistrationMode_Append,
            sdk.Cleanup_None,
            sdk.CameraEventAvailability_Mandatory,
        )
        self.handler = handler
        self._set_feature('EventNotification', 'On')
        self.diagnostics['overtrigger_supported'] = True

    def arm(self):
        if self.camera is None:
            if self.pylon is None:
                self.pylon = _pylon(self.assignment)

            # Retain the connection for cleanup even if open fails partway.
            self.connection = PylonCamera(self.pylon, self.serial)
            self.camera = self.connection.open()
            adapter = GenICamAdapter()
            adapter.connection = self.connection
            adapter.camera = self.camera
            adapter.configure_output(self.assignment)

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
            settling = self.input_edges is None or missing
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

        camera = self.camera
        if camera is not None:
            if not camera.IsCameraDeviceRemoved() and camera.IsGrabbing():
                camera.StopGrabbing()

            # Cleanup_None borrows the Python handler. Keep both objects
            # alive until deregistration succeeds, even on a partial arm.
            if self.handler is not None:
                removed = camera.DeregisterCameraEventHandler(
                    self.handler,
                    self.overtrigger_node,
                )
                if removed is False:
                    message = f'{self.serial}: overtrigger handler removal failed.'
                    raise RuntimeError(message)

                self.handler = None
            self.camera = None

        if self.connection is not None:
            self.connection.close()
            self.connection = None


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
        self.camera = self.connection.open()

    def _check_bit_depth(self, pixel_format):
        feature = self.camera.PixelFormat
        if pixel_format not in feature.Symbolics:
            raise ValueError(f'PixelFormat {pixel_format} is unavailable.')
        if feature.Value != pixel_format:
            feature.SetValue(pixel_format)
        if feature.Value != pixel_format:
            raise ValueError(f'PixelFormat did not accept {pixel_format}.')

    def _feature(self, name, value, *, verify=False):
        node = self.camera.GetNodeMap().GetNode(name)
        if node is None:
            raise ValueError(f'{name} is unavailable.')
        try:
            if not verify and node.Value != value:
                node.SetValue(value)
            if node.Value != value:
                raise ValueError(f'read back {node.Value!r}')
        except Exception as error:
            raise ValueError(f'{name}={value}: {error}') from error

    def _check_gain(self, gain_db):
        nodes = self.camera.GetNodeMap()
        auto = nodes.GetNode('GainAuto')
        if auto is not None:
            self._feature('GainAuto', 'Off')

        gain = nodes.GetNode('Gain')
        if gain is None:
            if gain_db != 0:
                raise ValueError('Manual Gain is unavailable.')
            return
        if not gain.Min <= gain_db <= gain.Max:
            message = f'{gain_db} dB outside {gain.Min} to {gain.Max} dB.'
            raise ValueError(message)

        if gain.Value != gain_db:
            gain.SetValue(gain_db)
        if auto is not None:
            self._feature('GainAuto', 'Off', verify=True)

        # Float nodes may quantize without advertising an increment.
        step = 0.1
        if not hasattr(gain, 'HasInc') or gain.HasInc():
            increment = getattr(gain, 'Inc', None)
            if increment and math.isfinite(increment) and increment > 0:
                step = increment
        actual = gain.Value
        if not math.isclose(actual, gain_db, abs_tol=step / 2 + 1e-6):
            raise ValueError(f'{gain_db} dB read back {actual} dB.')

    def _select_sensor(self):
        selector = self.camera.GetNodeMap().GetNode('BinningSelector')
        if selector is None or not self._readable(selector):
            raise ValueError('BinningSelector is unavailable or unreadable.')
        if 'Sensor' not in selector.Symbolics:
            raise ValueError('The Sensor stage is unavailable.')

        self._feature('BinningSelector', 'Sensor')

    @staticmethod
    def _readable(node):
        if hasattr(node, 'IsValid') and not node.IsValid():
            return False
        if hasattr(node, 'IsAvailable') and not node.IsAvailable():
            return False
        if hasattr(node, 'IsReadable'):
            return node.IsReadable()

        # Older pypylon returns raw GenApi nodes instead of parameters.
        from pypylon import genicam

        return genicam.IsAvailable(node) and genicam.IsReadable(node)

    def _set_factors(self, factor):
        nodes = self.camera.GetNodeMap()
        axes = [nodes.GetNode(name) for name in BINNING_AXES]
        if any(node is None or not self._readable(node) for node in axes):
            raise ValueError('Sensor Binning needs both axes.')

        # Own cleanup before a factor or mode write can partially succeed.
        if factor == 2:
            self.connection.reset_sensor = self._reset_sensor

        if any(node.Value != factor for node in axes):
            # A previous crop can obstruct changing the factors.
            self._check_resolution()
            for size in ('Width', 'Height'):
                self._set_dimension(size, getattr(self.camera, size).Min)

            for axis in BINNING_AXES:
                self._feature(axis, factor)

        for axis in BINNING_AXES:
            self._feature(axis, factor, verify=True)

    def _sensor_sum(self, *, verify=False):
        nodes = self.camera.GetNodeMap()
        for axis in BINNING_AXES:
            name = axis + 'Mode'
            mode = nodes.GetNode(name)
            # Ace 2 sensor binning is fixed to Sum without mode nodes.
            if mode is None:
                continue
            if hasattr(mode, 'IsValid') and not mode.IsValid():
                continue
            self._feature(name, 'Sum', verify=verify)

    def _enable_sensor_binning(self):
        self._select_sensor()
        self._set_factors(2)
        self._sensor_sum()

    def _verify_binning(self):
        self._feature('BinningSelector', 'Sensor', verify=True)
        for axis in BINNING_AXES:
            self._feature(axis, 2, verify=True)
        self._sensor_sum(verify=True)

    def _reset_sensor(self, camera):
        # Cleanup may have reattached the same serial after a disconnect.
        self.camera = camera
        try:
            self._select_sensor()
            self._set_factors(1)
        except Exception as error:
            serial = self.connection.serial
            message = f'{serial}: cannot restore 1×1 Sensor Binning: {error}'
            raise RuntimeError(message) from error

    def _set_dimension(self, name, value):
        try:
            node = getattr(self.camera, name)
            low, high, step = node.Min, node.Max, node.Inc
            if not low <= value <= high or (value - low) % step:
                message = f'expected {low} to {high} in steps of {step}'
                raise ValueError(message)

            if node.Value != value:
                node.SetValue(value)
            if node.Value != value:
                raise ValueError(f'read back {node.Value}')
        except Exception as error:
            raise ValueError(f'{name}={value}: {error}') from error

    def _check_resolution(self):
        # Size maxima depend on the current origin.
        self._set_dimension('OffsetX', 0)
        self._set_dimension('OffsetY', 0)
        return self.camera.Width.Max, self.camera.Height.Max

    def _check_roi(self, roi, resolution):
        width, height = resolution
        x = y = 0
        if roi is not None:
            if roi['xEnd'] > width:
                raise ValueError(f'X end exceeds {width}.')
            if roi['yEnd'] > height:
                raise ValueError(f'Y end exceeds {height}.')
            x, y = roi['xStart'], roi['yStart']
            width = roi['xEnd'] - x
            height = roi['yEnd'] - y

        # Size determines the available offset range. Later writes may
        # change an earlier feature, so verify the complete rectangle.
        requested = {
            'Width': width,
            'Height': height,
            'OffsetX': x,
            'OffsetY': y,
        }
        for name, value in requested.items():
            self._set_dimension(name, value)

        for name, value in requested.items():
            actual = getattr(self.camera, name).Value
            if actual != value:
                raise ValueError(f'{name}={value} read back {actual}.')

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
