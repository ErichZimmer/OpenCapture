import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from opencapture.acquisition.controller import Frame
from opencapture.adapters.genicam import GenICamAdapter
from opencapture.calibration.cameras import CalibrationCameras
from opencapture.calibration.hardware import load_wiring
from opencapture.calibration.rig import HardwareCaptureRig, SynchronizationLost
from opencapture.calibration.synchronizer import CalibrationSynchronizer


class SerialFixture:
    def __init__(self):
        self.history = []
        self.is_open = True
        self.values = {"*IDN": "OpenPIV,OpenSync,S123,F1", ":SYST:FIRM:VERS": "F1",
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
                value = {"ON": "1", "OFF": "0"}.get(value, value)
            elif key == ":PULS0:PER":
                value = str(float(value.removesuffix("US")) / 1000000)
            self.values[key] = value
        self.response = (result + '0,"No error"\r\n').encode("ascii")

    def read(self, size):
        chunk = self.response[:size]
        self.response = self.response[size:]
        return chunk

    def close(self):
        self.is_open = False


class AdapterTests(unittest.TestCase):
    def test_camera_open_preserves_preexisting_trigger_mode(self):
        camera = Mock()
        camera.IsCameraDeviceRemoved.return_value = False
        modes = {"FrameStart": "On", "FrameBurstStart": "On"}
        camera.TriggerSelector.Symbolics = list(modes)
        def select(name):
            camera.TriggerSelector.Value = name
            camera.TriggerMode.Value = modes[name]
        def configure(mode):
            modes[camera.TriggerSelector.Value] = mode
            camera.TriggerMode.Value = mode
        def restore(*_):
            modes.update(settings[0])
            select("FrameStart")
        select("FrameStart")
        camera.TriggerSelector.SetValue.side_effect = select
        camera.TriggerMode.SetValue.side_effect = configure
        camera.PixelFormat.Value = "Mono8"
        camera.Open.side_effect = lambda: None if camera.RegisterConfiguration.called else camera.TriggerMode.SetValue("Off")
        info = Mock()
        info.GetSerialNumber.return_value = "111"
        pylon = Mock()
        pylon.TlFactory.GetInstance.return_value.EnumerateDevices.return_value = [info]
        pylon.InstantCamera.return_value = camera
        settings = []
        pylon.FeaturePersistence.Save.side_effect = lambda *_: settings.append(modes.copy())
        pylon.FeaturePersistence.Load.side_effect = restore
        adapter = GenICamAdapter()
        record = {'alias': 'cam0', 'serial': '111'}
        with patch('opencapture.adapters.genicam._pylon', return_value=pylon):
            with adapter.open(record):
                self.assertEqual(settings, [{"FrameStart": "On", "FrameBurstStart": "On"}])
                self.assertEqual(modes, {"FrameStart": "Off", "FrameBurstStart": "Off"})
        self.assertEqual(modes, {"FrameStart": "On", "FrameBurstStart": "On"})

    @patch('opencapture.adapters.opensync.scan_opensync')
    def test_opensync_common_camera_sequence_and_verified_firmware(self, scan):
        transport = SerialFixture()
        scan.return_value = ([{
            'id': 'opensync:S123',
            'identity': transport.values['*IDN'],
            'port': 'COM5',
        }], [])
        wiring = {"syncIdentity": "OpenPIV,OpenSync,S123,F1", "outputLevel": "LVTTL", "pulseWidthUs": 8,
                  "cameras": {"111": {"input": "Line1", "output": 5}, "222": {"input": "Line3", "output": 5}}}
        catalog = {
            'devices': [{'id': 'sync', 'port': 'COM5'}],
            'profiles': [{'id': 'sync', 'adapter': 'opensync'}],
        }
        adapter = CalibrationSynchronizer(wiring, catalog)
        self.enterContext(patch('opencapture.adapters.opensync.Serial', return_value=transport))
        self.addCleanup(adapter.close)
        outputs = ["flashlamp-1", "q-switch-1", "flashlamp-2", "q-switch-2", "camera-0", "unassigned"]
        adapter.open({"deviceId": "sync", "profileId": "sync", "outputs": outputs})
        cameras = [{"serial": "111", "slot": "cam0"}, {"serial": "222", "slot": "cam1"}]
        self.assertFalse(adapter.supports_trigger)
        with self.assertRaisesRegex(RuntimeError, "software trigger"):
            adapter.trigger()
        self.assertNotIn("*TRG", transport.history)

        history = list(transport.history)
        with patch.dict(wiring, pulseWidthUs=111_111.111111):
            with self.assertRaisesRegex(ValueError, 'sample period'):
                adapter.prepare_camera_triggers(cameras, 'timed', 9)
        self.assertEqual(transport.history, history)

        adapter.prepare_camera_triggers(cameras, "timed", 2)
        self.assertEqual(transport.values[":PULS0:PER"], "0.5")
        self.assertEqual(transport.values[":PULS0:TRIG:MOD"], "DIS")
        self.assertEqual(transport.values[':PULS0:BCO'], '0')
        self.assertEqual(transport.values[':PULS5:BCO'], '0')
        self.assertEqual(transport.values[':PULS5:BUF'], 'ON,8US,OFF,0.044US')
        self.assertEqual(transport.values[':PULS0:STAT'], '0')
        self.assertEqual([transport.values[f":PULS{n}:STAT"] for n in range(1, 9)],
                         ["0", "0", "0", "0", "1", "0", "0", "0"])
        adapter.start()
        adapter.stop_and_verify()
        self.assertEqual(transport.values[":PULS0:STAT"], "0")
        adapter.close()
        wiring['softwareTriggerBuilds'] = [['F1', 'C1']]
        transport.is_open = True
        adapter.open({'deviceId': 'sync', 'profileId': 'sync', 'outputs': outputs})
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

    def test_calibration_widths_and_shared_output_conflict(self):
        wiring = {
            'pulseWidthUs': 8,
            'outputLevel': 'LVTTL',
            'cameras': {'left': {'output': 2}, 'right': {'output': 1}},
        }
        assignments = {
            'left': {'profile': {'triggerTtlWidthUs': 125.5}},
            'right': {'profile': {}},
        }
        session = CalibrationSynchronizer(
            wiring,
            {'devices': [], 'profiles': [{'id': 'sync', 'adapter': 'opensync'}]},
            assignments=assignments,
        )
        session.assignment = {
            'profileId': 'sync',
            'outputs': ['camera-1', 'camera-0'],
        }
        session.capture = Mock()
        session.features = Mock(
            start_modes=['software'],
            max_rate_hz=None,
            min_rate_hz=None,
        )
        cameras = [
            {'slot': 'cam0', 'deviceId': 'left'},
            {'slot': 'cam1', 'deviceId': 'right'},
        ]
        self.assertEqual(session.rate_limits(), (0, 1_000_000 / 126.5))
        for mode in ('timed', 'triggered'):
            session.prepare_camera_triggers(cameras, mode, 2)
            clock, pulses = session.capture.load.call_args.args
            self.assertGreater(clock['period'], 125.5e-6)
            self.assertEqual(pulses['channel_1']['data'], [0, 8e-6])
            self.assertEqual(pulses['channel_2']['data'], [0, 125.5e-6])

        session.capture.load.reset_mock()
        with self.assertRaisesRegex(ValueError, 'fit'):
            session.prepare_camera_triggers(cameras, 'timed', 10_000)
        wiring['cameras']['right']['output'] = 2
        with self.assertRaisesRegex(ValueError, 'sharing output 2'):
            session.prepare_camera_triggers(cameras, 'triggered', 2)
        session.capture.load.assert_not_called()

    def test_shared_stream_identity_mismatch_and_missing_camera(self):
        def camera(slot, pixel):
            stream = Mock(slot=slot)
            stream.assignment = {'exposure_us': 25, 'pixel_format': 'Mono8'}
            stream.read_event.return_value = None
            stream.counted_input_edges.return_value = None
            pixels = np.full((6, 6), pixel, dtype=np.uint8)
            stream.read.return_value = Frame(1, 'single_exposure', pixels)
            return stream

        left = camera('cam0', 8)
        right = camera('cam1', 15)
        assignments = {'left': left.assignment, 'right': right.assignment}
        cameras = CalibrationCameras({}, assignments, None)
        cameras.streams = {'left': left, 'right': right}
        cameras.expected, cameras.epoch, cameras.transfer_timeout = 1, 2, 0.2
        cameras.next_counter_check = 0
        identity, frames = cameras.poll_trigger_group()
        self.assertEqual(identity, '2/1')
        self.assertEqual(frames['right']['image'].getpixel((0, 0)), 15)

        pixels = np.zeros((6, 6), dtype=np.uint8)
        left.read.return_value = Frame(2, 'single_exposure', pixels)
        right.read.return_value = Frame(3, 'single_exposure', pixels)
        with self.assertRaisesRegex(SynchronizationLost, 'skipped or repeated'):
            cameras.poll_trigger_group()

        right.read.return_value = None
        cameras.deadline = 0
        with self.assertRaisesRegex(SynchronizationLost, 'every camera'):
            cameras.poll_trigger_group()

    def test_known_opensync_triggers_time_out_even_if_no_camera_saw_an_edge(self):
        workspace = {
            'project': {
                'cameras': [{'slot': 'cam0', 'deviceId': 'left', 'profileId': 'p'}],
                'synchronizer': {'deviceId': 'timer'},
            },
            'opensync': {
                'cameraDevices': [{'id': 'left', 'serial': '123'}],
                'cameraProfiles': [{'id': 'p'}],
            },
        }
        camera, sync = Mock(), Mock()
        camera.poll_trigger_group.return_value = None
        camera.drain_trigger_groups.return_value = ()
        rig = HardwareCaptureRig(workspace, camera, sync)
        camera.exposures.return_value = {'left': 300}
        camera.exposure_limits.return_value = {'left': (10, 1000)}
        sync.supports_trigger = True
        sync.rate_limits.return_value = (0.1, 30)
        rig.open()
        self.addCleanup(rig.close)
        clock = 1
        with patch("opencapture.calibration.rig.time.monotonic", side_effect=lambda: clock):
            rig.start("triggered", 1)
            clock += 10
            self.assertIsNone(rig.next_group())  # Waiting for an external event has no idle timeout.
            rig.software_trigger()
            sync.trigger.assert_called_once()
            self.assertIsNone(rig.next_group())
            clock += 2
            with self.assertRaisesRegex(SynchronizationLost, "acknowledged"):
                rig.next_group()
            with self.assertRaisesRegex(SynchronizationLost, "acknowledged"):
                list(rig.finish_groups())
            rig.stop()
            rig.start("timed", 1)
            clock += 3
            with self.assertRaisesRegex(SynchronizationLost, "timed"):
                rig.next_group()
            self.assertEqual(list(rig.finish_groups()), [])

    def test_wiring_rejects_an_unknown_logic_level(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "wiring.json"
            path.write_text('{"syncIdentity":"OpenSync","pulseWidthUs":2,"outputLevel":"unknown"}')
            with self.assertRaisesRegex(ValueError, "logic level"):
                load_wiring(path)
