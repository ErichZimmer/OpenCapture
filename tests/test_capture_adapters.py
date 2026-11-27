import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from opencapture.basler_adapter import BaslerAdapter
from opencapture.capture_rig import SynchronizationLost
from opencapture.hardware import load_wiring
from opencapture.opensync_adapter import OpenSyncAdapter


class SerialFixture:
    def __init__(self):
        self.history = []
        self.values = {"*IDN": "Test,OpenSync,S123,F1", ":SYST:FIRM:VERS": "F1",
                       ":SYST:COMM:VERS": "C1", ":DEV:STAT": "IDLE"}

    def write(self, message):
        assert message.endswith(b";:SYST:ERR?\r\n")
        command = message.decode("ascii").split(";", 1)[0]
        self.history.append(command)
        result = ""
        if command.endswith("?"):
            result = self.values[command[:-1]] + ";"
        elif command == ":DEV:START":
            self.values[":DEV:STAT"] = "RUNNING"
        elif command == ":DEV:STOP":
            self.values[":DEV:STAT"] = "ABORTED"
        elif " " in command:
            key, value = command.split(" ", 1)
            if key.endswith(":STAT"):
                value = {"ON": "1", "OFF": "0"}[value]
            elif key == ":PULS0:PER":
                value = str(float(value.removesuffix("US")) / 1000000)
            self.values[key] = value
        self.response = (result + '0,"No error"\r\n').encode("ascii")

    def readline(self):
        return self.response

    def close(self):
        pass


class AdapterTests(unittest.TestCase):
    def test_camera_open_preserves_preexisting_trigger_mode(self):
        camera = Mock()
        camera.TriggerMode.Value = "On"
        camera.TriggerMode.SetValue.side_effect = lambda mode: setattr(camera.TriggerMode, "Value", mode)
        camera.PixelFormat.Value = "Mono8"
        camera.Open.side_effect = lambda: None if camera.RegisterConfiguration.called else camera.TriggerMode.SetValue("Off")
        info = Mock()
        info.GetSerialNumber.return_value = "111"
        pylon = Mock()
        pylon.TlFactory.GetInstance.return_value.EnumerateDevices.return_value = [info]
        pylon.InstantCamera.return_value = camera
        settings = []
        pylon.FeaturePersistence.Save.side_effect = lambda *_: settings.append(camera.TriggerMode.Value)
        pylon.FeaturePersistence.Load.side_effect = lambda *_: camera.TriggerMode.SetValue(settings[0])
        basler = BaslerAdapter({"cameras": {"111": {}}}, pylon)
        try:
            basler.open([{"deviceId": "left", "serial": "111"}])
            self.assertEqual(settings, ["On"])
            self.assertEqual(camera.TriggerMode.Value, "Off")
        finally:
            basler.close()
        self.assertEqual(camera.TriggerMode.Value, "On")

    def test_opensync_common_camera_sequence_and_verified_firmware(self):
        transport = SerialFixture()
        wiring = {"syncIdentity": "Test,OpenSync,S123,F1", "outputLevel": "LVTTL", "pulseWidthUs": 8,
                  "maxFrameSkewUs": 1500,
                  "cameras": {"111": {"input": "Line1", "output": 5}, "222": {"input": "Line3", "output": 5}}}
        catalog = {"devices": [{"id": "sync", "port": "COM5"}]}
        adapter = OpenSyncAdapter(wiring, catalog, lambda *args, **kwargs: transport)
        outputs = ["flashlamp-1", "q-switch-1", "flashlamp-2", "q-switch-2", "camera-0", "unassigned"]
        adapter.open({"deviceId": "sync", "outputs": outputs})
        cameras = [{"serial": "111", "slot": "cam0"}, {"serial": "222", "slot": "cam1"}]
        self.assertEqual(adapter.commands(), set())
        with self.assertRaisesRegex(RuntimeError, "qualified"):
            adapter.trigger()
        self.assertNotIn("*TRG", transport.history)
        adapter.prepare_camera_triggers(cameras, "timed", 2)
        self.assertEqual(transport.values[":PULS0:PER"], "0.5")
        self.assertEqual(transport.values[":PULS0:TRIG:MOD"], "DIS")
        self.assertEqual([transport.values[f":PULS{n}:STAT"] for n in range(1, 9)],
                         ["0", "0", "0", "0", "1", "0", "0", "0"])
        adapter.start()
        adapter.stop_and_verify()
        self.assertEqual(transport.values[":PULS0:STAT"], "0")
        wiring["softwareTriggerBuilds"] = [["F1", "C1"]]
        adapter.prepare_camera_triggers(cameras, "triggered", 1)
        self.assertEqual(transport.values[":PULS0:TRIG:MOD"], "TRIG")
        adapter.start()
        adapter.trigger()
        self.assertIn("*TRG", transport.history)
        adapter.stop_and_verify()
        wiring["cameras"]["111"]["output"] = 1
        with self.assertRaisesRegex(ValueError, "participating camera"):
            adapter.prepare_camera_triggers(cameras, "timed", 1)
        self.assertNotIn(":PULS1:STAT ON", transport.history)

    def test_chunk_identity_mismatch_and_missing_camera(self):
        class GrayBuffer(bytearray):
            __array_interface__ = {"shape": (6, 6), "typestr": "|u1", "version": 3}

        def camera(counter, pixel):
            grab = Mock()
            grab.GrabSucceeded.return_value = True
            grab.GetNumberOfSkippedImages.return_value = 0
            grab.Array = GrayBuffer([pixel] * 36)
            grab.ChunkCounterSelector.Value = "Counter1"
            grab.ChunkCounterValue.Value = counter
            grab.GetTimeStamp.return_value = 100
            device = Mock()
            device.CounterValue.Value = counter
            device.ExposureTime.Value = 25
            device.PixelFormat.Value = "Mono8"
            device.GetGrabResultWaitObject.return_value.Wait.return_value = True
            device.RetrieveResult.return_value = nullcontext(grab)
            return device, grab
        timing = {"timestampHz": 1000000, "triggerDelayUs": 0, "triggerJitterUs": 1}
        basler = BaslerAdapter({"clockDriftPpm": 50, "maxFrameSkewUs": 1000,
                                "cameras": {"111": timing, "222": timing}},
                               SimpleNamespace(TimeoutHandling_ThrowException=1))
        left, first = camera(31, 8)
        right, second = camera(91, 15)
        basler.devices = {"left": left, "right": right}
        basler.baselines = {"left": 30, "right": 90}
        basler.serials = {"left": "111", "right": "222"}
        now = time.perf_counter_ns()
        basler.armed_ns = now - 1000000
        basler.anchors = dict.fromkeys(basler.devices, (now - 1000, now, 100))
        basler.expected, basler.epoch, basler.tolerance = 1, 2, .2
        basler.next_counter_check = 0
        identity, frames = basler.poll_trigger_group()
        self.assertEqual(identity, "2/1")
        self.assertEqual(frames["right"]["image"].getpixel((0, 0)), 15)
        first.ChunkCounterValue.Value = 32
        second.ChunkCounterValue.Value = 93
        with self.assertRaises(SynchronizationLost):
            basler.poll_trigger_group()
        right.GetGrabResultWaitObject.return_value.Wait.return_value = False
        basler.deadline = 0
        with self.assertRaisesRegex(SynchronizationLost, "every camera"):
            basler.poll_trigger_group()
        # Both local counters say "second edge", but the right camera physically
        # missed one pulse and caught a later pose.
        right.GetGrabResultWaitObject.return_value.Wait.return_value = True
        second.ChunkCounterValue.Value = 92
        second.GetTimeStamp.return_value = 20100
        with self.assertRaisesRegex(SynchronizationLost, "timestamps"):
            basler.poll_trigger_group()

    def test_wiring_rejects_an_unknown_logic_level(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "wiring.json"
            path.write_text('{"syncIdentity":"OpenSync","pulseWidthUs":2,"outputLevel":"unknown"}')
            with self.assertRaisesRegex(ValueError, "logic level"):
                load_wiring(path)
