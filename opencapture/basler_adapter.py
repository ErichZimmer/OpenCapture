import tempfile
import time
from pathlib import Path

from PIL import Image

from .capture_rig import SynchronizationLost


class BaslerAdapter:
    def __init__(self, wiring, pylon):
        self.wiring = wiring
        self.pylon = pylon
        self.devices = {}
        self.settings = {}
        self.serials = {}
        self.snapshots = None
        self.pending = {}
        self.baselines = {}
        self.anchors = {}
        self.epoch = 0
        self.deadline = None

    def open(self, cameras):
        for record in cameras:
            if record['serial'] not in self.wiring['cameras']:
                raise RuntimeError(f"No calibration wiring for Basler serial {record['serial']}.")

        self.open_devices(cameras)

    def open_devices(self, cameras, *, camera_events=False):
        factory = self.pylon.TlFactory.GetInstance()
        detected = {info.GetSerialNumber(): info for info in factory.EnumerateDevices()}
        self.snapshots = tempfile.TemporaryDirectory(prefix='opencapture-camera-settings-')

        for index, record in enumerate(cameras):
            device = record['deviceId']
            serial = record['serial']
            if serial not in detected:
                message = f'Basler serial {serial} is unavailable through pypylon.'
                raise RuntimeError(message)

            sdk_device = factory.CreateDevice(detected[serial])
            camera = self.pylon.InstantCamera(sdk_device)
            self.devices[device] = camera
            self.serials[device] = serial

            # The SDK's default OnOpened handler programs continuous free run.
            # Suppress it so the snapshot below reflects the incoming experiment.
            camera.RegisterConfiguration(
                self.pylon.ConfigurationEventHandler(),
                self.pylon.RegistrationMode_ReplaceAll,
                self.pylon.Cleanup_Delete,
            )
            if camera_events:
                camera.GrabCameraEvents.SetValue(True)
            camera.Open()

            snapshot = Path(self.snapshots.name) / f'camera-{index}.pfs'
            self.pylon.FeaturePersistence.Save(str(snapshot), camera.GetNodeMap())
            self.settings[device] = snapshot

            monochrome = ('Mono8', 'Mono10', 'Mono12', 'Mono16')
            if self.wiring is not None and camera.PixelFormat.Value not in monochrome:
                message = f'{serial} requires an unpacked monochrome pixel format.'
                raise RuntimeError(message)

            if camera.GetNodeMap().GetNode('ExposureAuto') is not None:
                camera.ExposureAuto.SetValue('Off')
            camera.ExposureMode.SetValue('Timed')
            camera.AcquisitionMode.SetValue('Continuous')

            for selector in camera.TriggerSelector.Symbolics:
                camera.TriggerSelector.SetValue(selector)
                if camera.TriggerMode.Value != 'Off':
                    camera.TriggerMode.SetValue('Off')

            camera.TriggerSelector.SetValue('FrameStart')

    def exposures(self):
        return {device: camera.ExposureTime.Value for device, camera in self.devices.items()}

    def exposure_limits(self):
        return {
            device: (camera.ExposureTime.Min, camera.ExposureTime.Max)
            for device, camera in self.devices.items()
        }

    def set_exposures(self, values):
        before = self.exposures()

        try:
            for device, value in values.items():
                self.devices[device].ExposureTime.SetValue(value)
        except Exception:
            for device, value in before.items():
                self.devices[device].ExposureTime.SetValue(value)
            raise

    @staticmethod
    def image(result):
        if not result.GrabSucceeded():
            reason = result.GetErrorDescription()
            message = f'Basler rejected the frame: {reason}'
            raise SynchronizationLost(message)

        return Image.fromarray(result.Array).copy()

    def preview(self, device):
        camera = self.devices[device]
        camera.TriggerMode.SetValue('Off')
        timeout = 1000 + int(camera.ExposureTime.Value / 1000)

        with camera.GrabOne(timeout) as result:
            frame = self.image(result)
            frame.info['sensorBits'] = int(camera.PixelFormat.Value.removeprefix('Mono'))
            return frame

    def _latch(self, device):
        camera = self.devices[device]

        # The exposure timestamp and this latch use the same camera clock. Bracket
        # the completed latch on the host, including transport/driver uncertainty.
        candidates = []
        for _ in range(3):
            before = time.perf_counter_ns()
            camera.TimestampLatch.Execute()

            while not camera.TimestampLatch.IsDone():
                if time.perf_counter_ns() - before > 100000000:
                    raise RuntimeError('The Basler timestamp latch did not complete.')
                time.sleep(0.0002)

            ticks = int(camera.TimestampLatchValue.Value)
            after = time.perf_counter_ns()
            candidates.append((after - before, before, after, ticks))

        span, before, after, ticks = min(candidates)
        if span > self.wiring['maxFrameSkewUs'] * 1000:
            message = 'Camera timestamp latch uncertainty exceeds the qualified frame skew.'
            raise RuntimeError(message)

        self.anchors[device] = before, after, ticks

    def _trigger_window(self, device, ticks):
        if ticks <= 0:
            raise RuntimeError('This camera supplied no exposure-start timestamp.')

        before, after, anchor = self.anchors[device]
        if time.perf_counter_ns() - after > 1000000000:
            self._latch(device)
            before, after, anchor = self.anchors[device]

        timing = self.wiring['cameras'][self.serials[device]]
        elapsed_ns = (ticks - anchor) * 1_000_000_000 / timing['timestampHz']
        offset_ns = elapsed_ns - timing['triggerDelayUs'] * 1_000
        uncertainty_ns = (
            abs(elapsed_ns) * self.wiring['clockDriftPpm'] / 1_000_000
            + timing['triggerJitterUs'] * 1_000
        )

        earliest = int(before + offset_ns - uncertainty_ns)
        latest = int(after + offset_ns + uncertainty_ns) + 1

        return earliest, latest

    def arm(self, cameras):
        self.pending.clear()
        self.deadline = None
        self.epoch += 1
        self.expected = 1
        self.armed_ns = time.perf_counter_ns()
        self.tolerance = 1 + max(self.exposures().values()) / 1_000_000

        for record in cameras:
            device = record['deviceId']
            serial = record['serial']
            line = self.wiring['cameras'][serial]['input']
            camera = self.devices[device]

            camera.TriggerSelector.SetValue('FrameStart')
            camera.TriggerMode.SetValue('Off')
            camera.TriggerSource.SetValue(line)
            camera.TriggerActivation.SetValue('RisingEdge')
            camera.TriggerMode.SetValue('On')

            # A camera-local image number cannot detect a hardware edge missed by one camera.
            camera.CounterSelector.SetValue('Counter1')
            camera.CounterEventSource.SetValue(line)
            camera.CounterEventActivation.SetValue('RisingEdge')
            camera.ChunkModeActive.SetValue(True)
            camera.ChunkSelector.SetValue('CounterValue')
            camera.ChunkEnable.SetValue(True)
            camera.StartGrabbing(self.pylon.GrabStrategy_OneByOne)
            if camera.CounterStatus.Value != 'CounterActive':
                message = f'Counter1 on {serial} must be active and count the wired trigger input.'
                raise RuntimeError(message)

            self.baselines[device] = int(camera.CounterValue.Value)
            self._latch(device)

        self.next_counter_check = time.monotonic()

    def poll_trigger_group(self):
        for device, camera in self.devices.items():
            if device in self.pending or not camera.GetGrabResultWaitObject().Wait(0):
                continue

            with camera.RetrieveResult(50, self.pylon.TimeoutHandling_ThrowException) as result:
                frame = self.image(result)
                frame.info['sensorBits'] = int(camera.PixelFormat.Value.removeprefix('Mono'))

                if result.ChunkCounterSelector.Value != 'Counter1':
                    result.ChunkCounterSelector.SetValue('Counter1')

                edge = int(result.ChunkCounterValue.Value) - self.baselines[device]
                if edge != self.expected or result.GetNumberOfSkippedImages():
                    raise SynchronizationLost('A camera skipped or repeated a trigger edge.')

                window = self._trigger_window(device, result.GetTimeStamp())
                self.pending[device] = {
                    'triggerId': f'{self.epoch}/{edge}',
                    'triggerWindowNs': window,
                    'exposureUs': camera.ExposureTime.Value,
                    'image': frame,
                }

        if self.pending and len(self.pending) == len(self.devices):
            frames = self.pending
            windows = [frame['triggerWindowNs'] for frame in frames.values()]
            first = min(window[0] for window in windows)
            last = max(window[1] for window in windows)

            if (
                last < self.armed_ns
                or first > time.perf_counter_ns()
                or last - first > self.wiring['maxFrameSkewUs'] * 1000
            ):
                message = 'Camera exposure timestamps do not verify a single common trigger.'
                raise SynchronizationLost(message)

            identity = f'{self.epoch}/{self.expected}'
            self.expected += 1
            self.pending = {}
            self.deadline = None

            return identity, frames

        now = time.monotonic()
        if self.deadline is None and (self.pending or now >= self.next_counter_check):
            self.next_counter_check = now + 0.1
            if self.pending or self._camera_counted_edge():
                self.deadline = now + self.tolerance

        if self.deadline is not None and now >= self.deadline:
            message = 'The common trigger did not produce a frame from every camera.'
            raise SynchronizationLost(message)

        return None

    def _camera_counted_edge(self):
        for device, camera in self.devices.items():
            edges = int(camera.CounterValue.Value) - self.baselines[device]
            if edges >= self.expected:
                return True

        return False

    def disarm_and_drain(self):
        for camera in self.devices.values():
            if camera.IsGrabbing():
                camera.StopGrabbing()

        self.pending.clear()
        self.deadline = None

    def drain_trigger_groups(self):
        # OpenSync is already quiet. A latched physical edge may still be exposing
        # or transferring, even when no grab result is ready yet.
        while self.pending or self._camera_counted_edge():
            packet = self.poll_trigger_group()
            if packet is None:
                time.sleep(0.002)
            else:
                yield packet

    def close(self):
        self.disarm_and_drain()

        for device in list(self.devices):
            camera = self.devices[device]
            if device in self.settings and camera.IsOpen():
                self.pylon.FeaturePersistence.Load(
                    str(self.settings[device]),
                    camera.GetNodeMap(),
                    True,
                )
            camera.Close()
            del self.devices[device]

        if self.snapshots is not None:
            self.snapshots.cleanup()
            self.snapshots = None
