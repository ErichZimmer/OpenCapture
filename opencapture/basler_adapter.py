"""pypylon acquisition using a camera input edge counter to verify common trigger groups."""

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
        self.epoch = 0
        self.deadline = None

    def open(self, cameras):
        factory = self.pylon.TlFactory.GetInstance()
        detected = {info.GetSerialNumber(): info for info in factory.EnumerateDevices()}
        self.snapshots = tempfile.TemporaryDirectory(prefix="opencapture-camera-settings-")
        for index, record in enumerate(cameras):
            device, serial = record["deviceId"], record["serial"]
            if serial not in self.wiring["cameras"] or serial not in detected:
                raise RuntimeError(f"Basler serial {serial} is unavailable or has no calibration wiring.")
            camera = self.pylon.InstantCamera(factory.CreateDevice(detected[serial]))
            self.devices[device] = camera
            self.serials[device] = serial
            camera.Open()
            path = Path(self.snapshots.name) / f"camera-{index}.pfs"
            self.pylon.FeaturePersistence.Save(str(path), camera.GetNodeMap())
            self.settings[device] = path
            if camera.PixelFormat.Value not in ("Mono8", "Mono10", "Mono12", "Mono16"):
                raise RuntimeError(f"{serial} requires an unpacked monochrome pixel format.")
            camera.ExposureAuto.SetValue("Off")
            camera.ExposureMode.SetValue("Timed")
            camera.AcquisitionMode.SetValue("Continuous")
            camera.TriggerSelector.SetValue("FrameStart")
            camera.TriggerMode.SetValue("Off")

    def exposures(self):
        return {device: camera.ExposureTime.Value for device, camera in self.devices.items()}

    def exposure_limits(self):
        return {device: (camera.ExposureTime.Min, camera.ExposureTime.Max) for device, camera in self.devices.items()}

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
            raise SynchronizationLost(f"Basler rejected the frame: {result.GetErrorDescription()}")
        return Image.fromarray(result.Array).copy()

    def preview(self, device):
        camera = self.devices[device]
        camera.TriggerMode.SetValue("Off")
        timeout = 1000 + int(camera.ExposureTime.Value / 1000)
        with camera.GrabOne(timeout) as result:
            return self.image(result)

    def arm(self, cameras):
        self.pending.clear()
        self.deadline = None
        self.epoch += 1
        self.expected = 1
        self.tolerance = 1 + max(self.exposures().values()) / 1000000
        for record in cameras:
            device = record["deviceId"]
            line = self.wiring["cameras"][record["serial"]]["input"]
            camera = self.devices[device]
            camera.TriggerSelector.SetValue("FrameStart")
            camera.TriggerMode.SetValue("Off")
            camera.TriggerSource.SetValue(line)
            camera.TriggerActivation.SetValue("RisingEdge")
            camera.TriggerMode.SetValue("On")
            # A camera-local image number cannot detect a hardware edge missed by one camera.
            camera.CounterSelector.SetValue("Counter1")
            camera.CounterEventSource.SetValue(line)
            camera.CounterEventActivation.SetValue("RisingEdge")
            camera.ChunkModeActive.SetValue(True)
            camera.ChunkSelector.SetValue("CounterValue")
            camera.ChunkEnable.SetValue(True)
            camera.StartGrabbing(self.pylon.GrabStrategy_OneByOne)
            if camera.CounterStatus.Value != "CounterActive":
                raise RuntimeError(f"Counter1 on {record['serial']} must be active and count the wired trigger input.")
            self.baselines[device] = int(camera.CounterValue.Value)
        self.next_counter_check = time.monotonic()

    def poll_trigger_group(self):
        for device, camera in self.devices.items():
            if device in self.pending or not camera.GetGrabResultWaitObject().Wait(0):
                continue
            with camera.RetrieveResult(50, self.pylon.TimeoutHandling_ThrowException) as result:
                frame = self.image(result)
                if result.ChunkCounterSelector.Value != "Counter1":
                    result.ChunkCounterSelector.SetValue("Counter1")
                edge = int(result.ChunkCounterValue.Value) - self.baselines[device]
                if edge != self.expected or result.GetNumberOfSkippedImages():
                    raise SynchronizationLost("A camera skipped or repeated a trigger edge.")
                self.pending[device] = {"triggerId": f"{self.epoch}/{edge}", "exposureUs": camera.ExposureTime.Value,
                                        "image": frame}

        if self.pending and len(self.pending) == len(self.devices):
            frames = self.pending
            identity = f"{self.epoch}/{self.expected}"
            self.expected += 1
            self.pending = {}
            self.deadline = None
            return identity, frames

        now = time.monotonic()
        if self.deadline is None and (self.pending or now >= self.next_counter_check):
            self.next_counter_check = now + .1
            if self.pending or any(int(cam.CounterValue.Value) - self.baselines[key] >= self.expected
                                   for key, cam in self.devices.items()):
                self.deadline = now + self.tolerance
        if self.deadline is not None and now >= self.deadline:
            raise SynchronizationLost("The common trigger did not produce a frame from every camera.")
        return None

    def disarm_and_drain(self):
        for camera in self.devices.values():
            if camera.IsGrabbing():
                camera.StopGrabbing()
        self.pending.clear()
        self.deadline = None

    def close(self):
        self.disarm_and_drain()
        for device in list(self.devices):
            camera = self.devices[device]
            if device in self.settings and camera.IsOpen():
                self.pylon.FeaturePersistence.Load(str(self.settings[device]), camera.GetNodeMap(), True)
            camera.Close()
            del self.devices[device]
        if self.snapshots is not None:
            self.snapshots.cleanup()
            self.snapshots = None
