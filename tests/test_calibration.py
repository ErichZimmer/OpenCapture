import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import yaml
from filelock import Timeout
from PIL import Image

from opencapture.app import create_app as application_factory
from opencapture.calibration.dataset import CalibrationDataset
from opencapture.calibration.rig import FixtureRig, HardwareCaptureRig, SynchronizationLost
from opencapture.calibration.synchronizer import CalibrationSynchronizer
from opencapture.host import capture_host_lock
from tests.test_capture_adapters import SerialFixture
from tests.test_experiment import experiment_document

create_app = partial(application_factory, demo=True)


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.host_lock = self.root / "host.lock"
        self.rig = None
        def factory(workspace):
            self.rig = FixtureRig(workspace)
            return self.rig
        self.client = create_app(self.root / "projects", capture_rig=factory, capture_lock=self.host_lock).test_client()
        self.folder = self.root / "projects" / "jet-experiment"
        self.prefix = "/api/projects/jet-experiment/calibration/"
        self.url = self.prefix + str(uuid4())
        self.addCleanup(lambda: self.client.post(self.url + "/close", json={}))
        record = json.loads((self.folder / "project.json").read_text())
        self.cameras = record["cameras"] + [{"slot": "cam1", "deviceId": "camera-device-02", "profileId": "camera-a2a1920-160umbas"}]
        res = self.client.put("/api/projects/jet-experiment/cameras", json={"revision": record["revision"], "cameras": self.cameras})
        self.assertEqual(res.status_code, 200, res.json)

    def post(self, action, data=None):
        return self.client.post(self.url + ("/" + action if action else ""), json=data or {})

    def good(self, action, data=None):
        response = self.post(action, data)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_calibration_excludes_cli_run_until_close(self):
        destination = self.root / 'runs'
        destination.mkdir()
        path = self.root / 'experiment.yaml'
        path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')

        args = [
            sys.executable,
            '-B',
            '-m',
            'opencapture',
            'run',
            str(path),
            '--simulate',
            '--projects',
            str(self.root),
        ]
        environment = {**os.environ, 'OPENCAPTURE_HOST_LOCK': str(self.host_lock)}

        def cli():
            return subprocess.run(
                args,
                env=environment,
                capture_output=True,
                text=True,
                timeout=45,
            )

        self.good('')
        busy = cli()
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn('capture host is busy', busy.stderr)
        self.assertEqual(list(destination.iterdir()), [])

        self.good('close')
        finished = cli()
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn('Finalized success', finished.stdout)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            snapshot = self.client.get(self.url).json
            if predicate(snapshot):
                return snapshot
            time.sleep(.015)
        self.fail(f"Timed out waiting for capture state: {snapshot}")

    def test_trigger_groups_pixels_metadata_persistence_and_non_reuse(self):
        state = self.good("")
        original = state["exposures"]
        exposures = dict(zip(original, [240, 580]))
        self.good("settings", {"exposures": exposures, "z": -2.25, "units": "mm"})
        preview = self.client.get(self.url + "/frame/cam1")
        self.assertEqual((preview.status_code, preview.mimetype), (200, "image/png"))
        self.assertEqual(self.client.get(self.url).json["groups"], [])
        self.good("start", {"mode": "triggered", "rate": 1})
        self.assertEqual(self.client.get(self.url + "/frame/cam0").status_code, 204)
        self.good("trigger")
        group = self.wait_for(lambda state: len(state["groups"]) == 1)["groups"][0]
        self.assertEqual((group["number"], group["z"], group["units"]), (1, -2.25, "mm"))
        self.assertEqual([frame["slot"] for frame in group["frames"]], ["cam0", "cam1"])
        for frame in group["frames"]:
            path = self.folder / frame["path"]
            self.assertEqual(path.name, frame["slot"] + "_cal_00001.tiff")
            self.assertEqual(frame["exposureUs"], exposures[frame["deviceId"]])
            with path.open("rb") as source, Image.open(source) as image:
                self.assertEqual(image.format, "TIFF")
                self.assertEqual(image.tobytes(), self.rig._image(frame["deviceId"], group["triggerId"]).tobytes())
                review = self.client.get(self.url + "/frame/" + frame["slot"] + "?group=1")
                self.assertEqual(Image.open(io.BytesIO(review.data)).tobytes(), image.tobytes())

        self.good("close")
        self.assertEqual(self.rig.exposures, original)
        self.assertEqual(self.good("")["groups"][0], group)
        self.good("remove", {"number": 1})
        self.assertTrue(all(not (self.folder / f["path"]).exists() for f in group["frames"]))
        self.assertEqual(self.client.get(self.url + "/frame/cam0?group=1").status_code, 404)
        self.good("start", {"mode": "timed", "rate": 12})
        next_group = self.wait_for(lambda state: state["groups"])["groups"][0]
        self.assertGreater(next_group["number"], 1)
        self.assertIsNone(next_group["z"])
        self.good("stop")
        count = len(self.client.get(self.url).json["groups"])
        time.sleep(.17)
        self.assertEqual(len(self.client.get(self.url).json["groups"]), count)

    def test_physical_events_without_software_trigger_recovery_and_confirmed_stop(self):
        self.good("")
        self.rig.supports_trigger = False
        self.good("start", {"mode": "triggered", "rate": 1})
        self.assertEqual(self.post("trigger").status_code, 409)
        self.rig.external_trigger()
        self.wait_for(lambda state: len(state["groups"]) == 1)
        original = self.rig.next_group
        def missed():
            packet = original()
            if packet:
                trigger, frames = packet
                frames.pop("camera-device-02")
                return trigger, frames
        with patch.object(self.rig, "next_group", missed):
            self.rig.external_trigger()
            state = self.wait_for(lambda state: state["errorId"] == 1)
        self.assertEqual(len(state["groups"]), 1)
        self.assertEqual(state["state"], "triggered")
        events = [SynchronizationLost("Camera overtrigger")]
        def overtrigger():
            if events:
                raise events.pop()
            return original()
        with patch.object(self.rig, "next_group", side_effect=overtrigger):
            self.wait_for(lambda state: state["errorId"] >= 2)
        self.rig.external_trigger()
        self.wait_for(lambda state: len(state["groups"]) == 2)
        with patch.object(self.rig, "stop", side_effect=RuntimeError("OpenSync stop timeout")):
            self.assertEqual(self.post("stop").status_code, 503)
            self.assertEqual(self.post("close").status_code, 503)
            self.assertEqual(self.client.get(self.url).json["state"], "fault")
            self.assertEqual(self.client.post(self.prefix + str(uuid4()), json={}).status_code, 409)
        self.good("close")

    def test_host_ownership_and_invalid_settings(self):
        state = self.good("")
        other = create_app(self.root / "other", capture_lock=self.host_lock).test_client()
        other_url = self.prefix + str(uuid4())
        self.assertEqual(other.post(other_url, json={}).status_code, 409)
        self.assertEqual(other.post(other_url + "/close", json={}).status_code, 200)
        for value in (-1, 0, 1000001, True):
            invalid = {**state["exposures"], "camera-device-01": value}
            self.assertEqual(self.post("settings", {"exposures": invalid, "z": None, "units": "mm"}).status_code, 422)
        self.assertEqual(self.client.get(self.url).json["exposures"], state["exposures"])
        self.good("close")
        self.assertEqual(other.post(other_url, json={}).status_code, 200)
        self.assertEqual(other.post(other_url + "/close", json={}).status_code, 200)

    def test_queued_triggers_keep_their_pose_even_on_immediate_stop(self):
        exposures = self.good("")["exposures"]
        self.good("settings", {"exposures": exposures, "z": 1, "units": "mm"})
        self.good("start", {"mode": "triggered", "rate": 1})
        with patch.object(self.rig, "next_group", return_value=None):
            self.good("trigger")
            self.good("settings", {"exposures": exposures, "z": 2, "units": "cm"})
            self.good("trigger")
        state = self.good("stop")
        self.assertEqual([(g["z"], g["units"]) for g in reversed(state["groups"])], [(1, "mm"), (2, "cm")])

    def test_save_tiffs_applies_at_trigger_time_and_preview_does_not_allocate_numbers(self):
        state = self.good("", {"saveTiffs": False})
        self.assertFalse(state["saveTiffs"])
        self.good("start", {"mode": "triggered", "rate": 1})
        self.good("trigger")
        self.wait_for(lambda _: self.client.get(self.url + "/frame/cam1").status_code == 200)
        self.assertEqual(self.client.get(self.url).json["groups"], [])
        self.assertFalse(list((self.folder / "calibration").rglob("*.tiff")))

        with patch.object(self.rig, "next_group", return_value=None):
            self.good("trigger")
            self.good("settings", {"exposures": state["exposures"], "z": -1.5, "units": "cm"})
            self.assertTrue(self.good("save-tiffs", {"saveTiffs": True})["saveTiffs"])
            self.good("trigger")
            self.good("save-tiffs", {"saveTiffs": False})
            self.good("trigger")
        state = self.good("stop")
        self.assertEqual([(g["number"], g["triggerId"], g["z"], g["units"]) for g in state["groups"]],
                         [(1, 3, -1.5, "cm")])
        self.assertEqual(sorted(p.name for p in (self.folder / "calibration").rglob("*.tiff")),
                         ["cam0_cal_00001.tiff", "cam1_cal_00001.tiff"])

    def test_save_tiffs_validates_boolean_and_session_open_is_idempotent(self):
        self.assertEqual(self.post("", {"saveTiffs": "false"}).status_code, 422)
        self.assertTrue(self.good("")["saveTiffs"])
        self.good("save-tiffs", {"saveTiffs": False})
        for data in ({}, {"saveTiffs": 0}, {"saveTiffs": "false"}, {"saveTiffs": None}):
            self.assertEqual(self.post("save-tiffs", data).status_code, 422)
        self.assertFalse(self.good("", {"saveTiffs": True})["saveTiffs"])

    def test_delivered_physical_group_uses_current_save_and_z_settings(self):
        exposures = self.good("", {"saveTiffs": True})["exposures"]
        self.good("start", {"mode": "triggered", "rate": 1})
        self.good("settings", {"exposures": exposures, "z": 2, "units": "mm"})
        frames = {
            key: {
                "triggerId": 1,
                "exposureUs": value,
                "image": Image.new("L", (8, 8), 1),
            }
            for key, value in exposures.items()
        }
        with patch.object(self.rig, "finish_groups", return_value=iter([(1, frames)])):
            state = self.good("stop")

        self.assertEqual([(group["triggerId"], group["z"]) for group in state["groups"]], [(1, 2)])

    def test_high_bit_depth_display_preserves_exposure_differences(self):
        self.good("")
        pixels = []
        for value in (1000, 2000):
            image = Image.new("I;16", (2, 2), value)
            image.info["sensorBits"] = 12
            with patch.object(self.rig, "preview", return_value=image):
                response = self.client.get(self.url + "/frame/cam0")
                self.assertEqual(response.status_code, 200)
                with Image.open(io.BytesIO(response.data)) as view:
                    pixels.append(view.getpixel((0, 0)))
        self.assertEqual(pixels, [62, 124])

    def test_stop_reports_a_missing_trigger_group(self):
        self.good("")
        self.good("start", {"mode": "triggered", "rate": 1})
        with patch.object(self.rig, "finish_groups", side_effect=SynchronizationLost("Missing common edge")):
            response = self.post("stop")
        self.assertEqual((response.status_code, response.json["error"]), (503, "Missing common edge"))
        self.assertEqual(self.client.get(self.url).json["state"], "fault")
        self.good("stop")

    def test_partial_tiffs_never_publish_and_mono16_outputs_round_trip(self):
        self.good("")
        dataset = CalibrationDataset(self.folder / "calibration")
        frames = {cam["deviceId"]: {"image": Image.new("I;16", (12, 8), 4095), "triggerId": 7,
                                   "exposureUs": 315} for cam in self.rig.cameras}
        with patch.object(Image.Image, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                dataset.save(self.rig.cameras, frames, 7, None, "mm", "fixture", "triggered")
        self.assertEqual(dataset.groups(), [])
        self.assertFalse(list(self.folder.rglob("*.tiff")))
        group = dataset.save(self.rig.cameras, frames, 7, None, "mm", "fixture", "triggered")
        self.assertEqual(group["number"], 2)
        self.assertEqual(dataset.frame(2, "cam0").getpixel((0, 0)), 4095)
        with closing(sqlite3.connect(dataset.index)) as db:
            metadata = db.execute("SELECT metadata FROM captures WHERE state='saved'").fetchone()[0]
        self.assertEqual(json.loads(metadata), group)

    def pico_client(self):
        project_url = '/api/projects/jet-experiment'
        workspace = self.client.get(project_url).get_json()
        project = workspace['project']
        camera = self.cameras[0]
        camera_id = camera['deviceId']
        response = self.client.put(
            project_url + '/cameras',
            json={'revision': project['revision'], 'cameras': [camera]},
        )
        self.assertEqual(response.status_code, 200, response.get_json())

        devices = workspace['opensync']['cameraDevices']
        serial = next(item['serial'] for item in devices if item['id'] == camera_id)
        assignment = project['synchronizer']
        channel = assignment['outputs'].index('camera-0') + 1
        wiring = {
            'outputLevel': 'LVTTL',
            'pulseWidthUs': 8,
            'cameras': {serial: {'output': channel}},
        }
        catalog = {
            'devices': [{'id': assignment['deviceId'], 'serial': 'S123'}],
            'profiles': [{'id': assignment['profileId'], 'adapter': 'opensync'}],
        }

        sync = CalibrationSynchronizer(wiring, catalog)
        basler = Mock()
        basler.exposures.return_value = {camera_id: 300.0}
        basler.exposure_limits.return_value = {camera_id: (10, 1000)}
        basler.poll_trigger_group.return_value = None
        basler.drain_trigger_groups.return_value = ()

        def rig_factory(records):
            return HardwareCaptureRig(records, basler, sync)

        app = create_app(
            self.root / 'projects',
            capture_rig=rig_factory,
            capture_lock=self.host_lock,
        )
        return app.test_client(), basler, sync

    @patch('opencapture.adapters.opensync.scan_opensync')
    def test_failed_load_releases_stale_port_and_allows_restart(self, scan):
        self.client, basler, _ = self.pico_client()
        camera_id = self.cameras[0]['deviceId']
        readback, stale, returned = [SerialFixture() for _ in range(3)]
        connect = Mock(side_effect=[readback, stale, returned])
        self.enterContext(patch('opencapture.adapters.opensync.Serial', connect))
        device = {
            'id': 'opensync:S123',
            'serial': 'S123',
            'identity': stale.values['*IDN'],
            'port': 'COM5',
        }
        scan.return_value = ([device], [])
        self.good('', {'saveTiffs': True})
        basler.reset_mock()

        read = stale.read

        def disconnect_during_load(size):
            # Open checks idle first. Load checks again before programming.
            if stale.history.count(':DEV:STAT?') >= 2:
                return b''
            return read(size)

        start = {'mode': 'triggered', 'rate': 1}
        with patch.object(stale, 'read', disconnect_during_load):
            failed = self.post('start', start)
            self.assertEqual(failed.status_code, 503, failed.json)
            self.assertEqual(self.client.get(self.url).json['state'], 'fault')
            self.assertEqual(stale.history.count(':DEV:STAT?'), 2)
            self.assertFalse(stale.is_open)
            basler.close.assert_called_once()
            self.assertEqual(self.good('stop')['state'], 'idle')

        scan.return_value = ([{**device, 'port': 'COM23'}], [])
        self.good('start', start)
        self.assertEqual(connect.call_args.args[0], 'COM23')
        frame = {
            'triggerId': 1,
            'exposureUs': 300.0,
            'image': Image.new('L', (8, 8), 1),
        }
        basler.drain_trigger_groups.return_value = [(1, {camera_id: frame})]
        stopped = self.good('stop')
        self.assertEqual(stopped['state'], 'idle')
        self.assertEqual(len(stopped['groups']), 1)
        self.assertEqual(returned.history.count(':DEV:STOP'), 1)
        self.assertFalse(returned.is_open)
        self.good('close')
        with capture_host_lock(self.host_lock):
            self.assertEqual(basler.close.call_count, 2)

    @patch('opencapture.adapters.opensync.scan_opensync')
    def test_stop_and_exit_recover_a_stale_pico_handle(self, scan):
        for returns_on_stop in (True, False):
            with self.subTest(returns_on_stop=returns_on_stop):
                first, returned = SerialFixture(), SerialFixture()
                returned.values.update({':DEV:STAT': 'RUNNING', ':PULS0:STAT': '1'})
                initial = {
                    'id': 'opensync:S123',
                    'serial': 'S123',
                    'identity': first.values['*IDN'],
                    'port': 'COM5',
                }
                recovered = {**initial, 'port': 'COM23'}
                foreign = {
                    'id': 'opensync:OTHER',
                    'serial': 'OTHER',
                    'identity': 'OpenPIV,OpenSync,OTHER,F1',
                    'port': 'COM5',
                }
                scan.return_value = ([initial], [])
                readback = SerialFixture()
                connect = Mock(side_effect=[readback, first, returned])
                self.enterContext(patch('opencapture.adapters.opensync.Serial', connect))
                client, basler, sync = self.pico_client()
                url = self.prefix + str(uuid4())
                try:
                    self.assertEqual(client.post(url, json={}).status_code, 200)
                    self.assertFalse(readback.is_open)
                    basler.close.assert_called_once()
                    basler.reset_mock()
                    start = {'mode': 'triggered', 'rate': 1}
                    opened = client.post(url + '/start', json=start)
                    self.assertEqual(opened.status_code, 200, opened.get_json())
                    self.assertTrue(first.is_open)
                    sync.next_status = float('inf')

                    if returns_on_stop:
                        scan.return_value = ([recovered], [])
                        failed_read = patch.object(first, 'read', return_value=b'')
                    else:
                        scan.return_value = ([foreign], [])
                        lost = OSError('USB connection failed')
                        failed_read = patch.object(first, 'read', side_effect=lost)

                    with failed_read:
                        stopped = client.post(url + '/stop', json={})

                    self.assertFalse(first.is_open)
                    if returns_on_stop:
                        self.assertEqual(stopped.status_code, 200, stopped.get_json())
                        self.assertEqual(stopped.get_json()['state'], 'idle')
                    else:
                        self.assertEqual(stopped.status_code, 503, stopped.get_json())
                        state = client.get(url).get_json()
                        self.assertEqual(state['state'], 'fault')
                        self.assertEqual(connect.call_count, 2)
                        basler.close.assert_called_once()
                        with self.assertRaises(Timeout):
                            capture_host_lock(self.host_lock).acquire()

                    scan.return_value = ([recovered], [])
                    closed = client.post(url + '/close', json={})
                    self.assertEqual(closed.status_code, 200, closed.get_json())
                    self.assertEqual(closed.get_json()['state'], 'closed')
                    basler.close.assert_called_once()
                    with capture_host_lock(self.host_lock):
                        self.assertFalse(returned.is_open)

                    opened_ports = [call.args[0] for call in connect.call_args_list]
                    self.assertEqual(opened_ports, ['COM5', 'COM5', 'COM23'])
                    self.assertEqual(returned.history[0], '*IDN?')
                    self.assertEqual(returned.history.count(':DEV:STOP'), 1)
                    self.assertNotIn(':DEV:START', returned.history)
                    self.assertEqual(returned.values[':PULS0:STAT'], '0')
                finally:
                    scan.return_value = ([recovered], [])
                    client.post(url + '/close', json={})

    def test_shared_adapters_arm_trigger_verify_stop_and_restore(self):
        from unittest.mock import Mock
        workspace = self.client.get("/api/projects/jet-experiment").json
        basler, sync = Mock(), Mock()
        rig = HardwareCaptureRig(workspace, basler, sync)
        original = {"camera-device-01": 115.0, "camera-device-02": 275.0}
        changed = dict.fromkeys(original, 300.0)
        current = original.copy()
        basler.exposures.side_effect = current.copy
        basler.set_exposures.side_effect = current.update
        basler.exposure_limits.return_value = dict.fromkeys(original, (10, 1000))
        sync.supports_trigger = True
        sync.rate_limits.return_value = (.1, 30)
        rig.open()
        rig.set_exposures(changed)
        self.assertEqual(current, original)
        self.assertEqual(rig.exposures, changed)
        basler.reset_mock()
        rig.start("triggered", 1)
        sync.prepare_camera_triggers.assert_called_once_with(rig.cameras, "triggered", 1)
        basler.arm.assert_called_once_with(rig.cameras)
        rig.software_trigger()
        sync.trigger.assert_called_once()
        rig.close()
        sync.stop_and_verify.assert_called_once()
        basler.disarm_and_drain.assert_called_once()
        basler.set_exposures.assert_called_with(original)
        basler.close.assert_called_once()
