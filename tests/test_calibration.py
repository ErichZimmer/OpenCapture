import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import yaml
from filelock import Timeout
from PIL import Image

from tests.fixtures.assignments import assignment_request
from tests.fixtures.projects import open_examples, simulated_app
from opencapture.acquisition.sharpness import focus_plan
from opencapture.calibration.dataset import CalibrationDataset
from opencapture.calibration.rig import FixtureRig, HardwareCaptureRig, SynchronizationLost
from opencapture.calibration.synchronizer import CalibrationSynchronizer
from opencapture.host import capture_host_lock
from tests.test_capture_adapters import SerialFixture
from tests.test_experiment import experiment_document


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
        self.client = simulated_app(self.root / "projects", capture_rig=factory, capture_lock=self.host_lock).test_client()
        open_examples(self.client, self.root / "projects", "jet-experiment")
        self.folder = self.root / "projects" / "jet-experiment"
        self.prefix = "/api/projects/jet-experiment/calibration/"
        self.url = self.prefix + str(uuid4())
        self.addCleanup(lambda: self.client.post(self.url + "/close", json={}))
        project_url = "/api/projects/jet-experiment"
        workspace = self.client.get(project_url + "/devices").get_json()
        record = workspace["project"]
        second = {
            'slot': 'cam1',
            'deviceId': 'gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002',
            'profileId': 'camera-a2a1920-160umbas',
        }
        self.cameras = [*record['cameras'], second]
        res = self.client.put(
            project_url + "/cameras",
            json=assignment_request(workspace, "cameras", self.cameras),
        )
        self.assertEqual(res.status_code, 200, res.json)

    def post(self, action, data=None):
        return self.client.post(self.url + ("/" + action if action else ""), json=data or {})

    def good(self, action, data=None):
        response = self.post(action, data)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_only_explicit_idle_requests_grab_one_preview(self):
        images = [Image.new('L', (2, 2), i) for i in range(3)]
        with (
            patch.object(FixtureRig, 'preview', side_effect=images) as grab,
            patch.object(FixtureRig, 'software_trigger') as trigger,
        ):
            self.good('')
            frame = self.url + '/frame/cam0'
            for slot in ('cam0', 'cam1'):
                url = self.url + '/frame/' + slot
                self.assertEqual(self.client.get(url).status_code, 204)

            self.assertEqual(self.post('preview/missing').status_code, 404)
            other = self.prefix + str(uuid4()) + '/preview/cam0'
            self.assertEqual(self.client.post(other, json={}).status_code, 409)
            grab.assert_not_called()

            for i, camera in enumerate((0, 1, 1)):
                self.good('retain', {'retain': i != 1})
                reply = self.post(f'preview/cam{camera}')
                self.assertEqual(reply.status_code, 200)
                self.assertTrue(reply.cache_control.no_store)
                with Image.open(io.BytesIO(reply.data)) as image:
                    self.assertEqual(image.getpixel((0, 0)), i)

                self.assertEqual(self.client.get(self.url).json['groups'], [])
                self.assertEqual(grab.call_count, i + 1)
                grab.assert_called_with(self.cameras[camera]['deviceId'])

            for mode in ('timed', 'triggered'):
                self.good('start', {'mode': mode, 'rate': 1})
                self.assertEqual(self.post('preview/cam0').status_code, 409)
                self.good('stop')
                self.assertEqual(self.client.get(frame).status_code, 204)

            self.assertEqual(grab.call_count, 3)
            trigger.assert_not_called()

        self.assertEqual(self.contents('calibration'), {})
        self.assertEqual(self.contents('calibration_history'), {})
        group, = self.acquire([None])
        self.assertEqual(group['number'], 1)
        self.assertEqual(len(group['frames']), 2)

    def test_failed_preview_keeps_groups_and_requires_stop(self):
        self.good('')
        groups = self.acquire([0])
        error = RuntimeError('Camera disconnected')
        with patch.object(self.rig, 'preview', side_effect=error) as grab:
            reply = self.post('preview/cam1')
            self.assertEqual(reply.status_code, 503)
            self.assertEqual(reply.json['error'], str(error))
            self.assertEqual(self.post('preview/cam1').status_code, 409)
            self.assertEqual(self.good('stop')['groups'], groups)
            grab.assert_called_once_with(self.cameras[1]['deviceId'])

        self.assertEqual(self.post('preview/cam1').status_code, 200)
        self.assertEqual(self.client.get(self.url).json['groups'], groups)

    def test_open_reports_demo_camera_roi_limits(self):
        project = '/api/projects/jet-experiment'
        camera = self.cameras[1]
        for axis, limit in (('X', 640), ('Y', 384)):
            with self.subTest(axis=axis):
                bounds = {'xStart': 0, 'yStart': 0, 'xEnd': 10, 'yEnd': 10}
                bounds[axis.lower() + 'End'] = limit + 1
                workspace = self.client.get(project).json
                saved = self.client.put(project + '/roi', json={
                    'revision': workspace['project']['revision'],
                    'roi': {
                        'slot': camera['slot'],
                        'deviceId': camera['deviceId'],
                        'bounds': bounds,
                        'exposureUs': 300,
                    },
                })
                self.assertEqual(saved.status_code, 200, saved.json)

                response = self.post('')
                self.assertEqual(response.status_code, 422)
                message = response.json['error']
                self.assertIn(camera['slot'], message)
                self.assertIn(f'{axis} end', message)
                self.assertIn(str(limit), message)
                with capture_host_lock(self.host_lock):
                    pass

    def test_long_exposure_uses_profile_limits_and_compatible_timing(self):
        project = '/api/projects/jet-experiment'
        workspace = self.client.get(project).json
        device = self.cameras[0]['deviceId']
        opened = self.good('')
        self.assertEqual(opened['limits'][device], [100, 1_000_000])

        saved = self.client.put(project + '/roi', json={
            'revision': workspace['project']['revision'],
            'roi': {
                'slot': 'cam0',
                'deviceId': device,
                'bounds': None,
                'exposureUs': 1_000_000,
            },
        })
        self.assertEqual(saved.status_code, 200, saved.json)
        fast = self.post('start', {'mode': 'timed', 'rate': 1})
        self.assertEqual(fast.status_code, 422)
        self.assertIn('recovery', fast.json['error'])
        self.good('start', {'mode': 'timed', 'rate': 0.0625})
        self.good('stop')

        group, = self.acquire([None])
        exposures = [frame['exposureUs'] for frame in group['frames']]
        self.assertEqual(exposures, [1_000_000, 300])

    def test_single_shutter_utilities_use_saved_camera_exposure(self):
        self.enterContext(patch.object(Path, 'home', return_value=self.root))
        library = self.client.get('/api/profiles').json
        identifier = self.cameras[0]['profileId']
        profile = next(
            row for row in library['cameraProfiles']
            if row['id'] == identifier
        )
        del profile['id']
        profile.update(
            pivShutter=True,
            minExposureUs=200,
            maxExposureUs=400,
            defaultExposureUs=300,
            pivExposure={
                'minExposureUs': 80,
                'maxExposureUs': 120,
                'defaultExposureUs': 100,
            },
        )
        for row in profile['timingByDepth'].values():
            row['maxPivRateHz'] = 30
        response = self.client.put(
            f'/api/profiles/cameraProfiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(response.status_code, 200, response.json)

        path = self.folder / 'devices' / 'cam0.json'
        record = json.loads(path.read_bytes())
        self.assertEqual(record['exposureUs'], 300)
        saved_path = self.folder / 'devices' / 'cam1.json'
        saved = json.loads(saved_path.read_bytes())
        saved['exposureUs'] = 350
        saved_path.write_text(json.dumps(saved), encoding='utf-8')

        project = self.client.get('/api/projects/jet-experiment').json
        self.assertEqual(project['cameraFiles']['cam0']['exposureUs'], 300)
        with self.subTest(utility='Sharpness'):
            plan = focus_plan(
                self.folder,
                {'projects': self.folder},
                'cam0',
                camera_profiles=response.json['cameraProfiles'],
            )
            camera, = plan.as_dict()['cameras']
            self.assertEqual(camera['exposure_us'], 300)

        with self.subTest(utility='Calibration'):
            state = self.good('')
            self.assertEqual(state['exposures'], {
                self.cameras[0]['deviceId']: 300,
                self.cameras[1]['deviceId']: 350,
            })
            self.assertEqual(self.post('preview/cam0').status_code, 200)
            self.good('start', {'mode': 'timed', 'rate': 5})
            self.good('stop')

        self.assertEqual(json.loads(path.read_bytes()), record)

    def test_timed_capture_uses_project_only_camera_profile(self):
        library = self.client.get('/api/profiles').json
        identifier = self.cameras[0]['profileId']
        deleted = self.client.delete(
            f'/api/profiles/cameraProfiles/{identifier}',
            json={'revision': library['revision']},
        )
        self.assertEqual(deleted.status_code, 200, deleted.json)

        workspace = self.client.get('/api/projects/jet-experiment').json
        profile = next(
            row for row in workspace['opensync']['cameraProfiles']
            if row['id'] == identifier
        )
        self.assertTrue(profile['archived'])

        self.good('')
        self.good('start', {'mode': 'timed', 'rate': 5})
        self.wait_for(lambda state: state['groups'])
        group = self.good('stop')['groups'][0]
        self.assertEqual(len(group['frames']), len(self.cameras))

    def test_uncapped_profile_allows_more_than_ten_seconds(self):
        library = self.client.get('/api/profiles').json
        camera = self.cameras[0]
        identifier = camera['profileId']
        profile = next(
            row for row in library['cameraProfiles']
            if row['id'] == identifier
        )
        del profile['id']
        profile.update(maxExposureUs=None, defaultExposureUs=12_000_000)
        response = self.client.put(
            f'/api/profiles/cameraProfiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(response.status_code, 200, response.json)

        project = '/api/projects/jet-experiment'
        workspace = self.client.get(project).json
        self.assertEqual(workspace['cameraFiles']['cam0']['exposureUs'], 300)
        device = camera['deviceId']
        response = self.client.put(project + '/roi', json={
            'revision': workspace['project']['revision'],
            'roi': {
                'slot': 'cam0',
                'deviceId': device,
                'bounds': None,
                'exposureUs': 11_000_000,
            },
        })
        self.assertEqual(response.status_code, 200, response.json)
        opened = self.good('')
        self.assertEqual(opened['limits'][device], [100, None])
        self.assertEqual(opened['exposures'][device], 11_000_000)

    def test_only_timed_capture_checks_current_internal_limits(self):
        self.good('')
        library = self.client.get('/api/profiles').json
        profile = library['profiles'][0]
        identifier = profile.pop('id')
        profile['maxInternalRateHz'] = 2
        response = self.client.put(
            f'/api/profiles/profiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(response.status_code, 200, response.data)

        for rate in (0.0624, 3):
            response = self.post('start', {'mode': 'timed', 'rate': rate})
            self.assertEqual(response.status_code, 422)
            self.assertIn('OpenSync', response.json['error'])
            self.assertIsNone(self.rig.mode)

        for rate in (0.0625, 2):
            self.good('start', {'mode': 'timed', 'rate': rate})
            self.good('stop')
        self.good('start', {'mode': 'triggered', 'rate': 99})
        self.good('stop')

    def test_triggered_calibration_requires_external_trigger(self):
        self.good('')
        library = self.client.get('/api/profiles').json
        profile = library['profiles'][0]
        identifier = profile.pop('id')
        profile.update(externalTrigger=False, externalGate=False)
        response = self.client.put(
            f'/api/profiles/profiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(response.status_code, 200)

        rejected = self.post('start', {'mode': 'triggered', 'rate': 1})
        self.assertEqual(rejected.status_code, 422)
        self.assertIn('external trigger', rejected.json['error'])
        self.assertIsNone(self.rig.mode)
        self.good('start', {'mode': 'timed', 'rate': 1})
        self.good('stop')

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

    def acquire(self, positions, units='mm'):
        self.good('start', {'mode': 'triggered', 'rate': 1})
        for z in positions:
            self.good('settings', {
                'z': z,
                'units': units,
            })
            self.good('trigger')
        return self.good('stop')['groups']

    def contents(self, relative):
        folder = self.folder / relative
        if not folder.exists():
            return {}
        return {path.name: path.read_bytes() for path in folder.iterdir()}

    def archive(self, number):
        return self.contents(f'calibration_history/calibration_{number}')

    def test_review_remove_save_and_reopen_without_cameras(self):
        original = self.good('')['exposures']
        exposures = dict(zip(original, [240, 580]))
        project = '/api/projects/jet-experiment'
        workspace = self.client.get(project).json
        for camera in self.cameras:
            device = camera['deviceId']
            saved = self.client.put(project + '/roi', json={
                'revision': workspace['project']['revision'],
                'roi': {
                    'slot': camera['slot'],
                    'deviceId': device,
                    'bounds': None,
                    'exposureUs': exposures[device],
                },
            })
            self.assertEqual(saved.status_code, 200, saved.json)
            workspace = saved.json

        groups = self.acquire([None, 99, 0, -2, 1.25], 'µm')
        self.assertEqual(len(groups), 5)
        self.good('remove', {'number': 2})
        missing = self.client.get(self.url + '/frame/cam0?group=2')
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(self.contents('calibration'), {})

        expected = {}
        retained = self.client.get(self.url).json['groups']
        suffixes = ['', '_z0µm', '_z-2µm', '_z1.25µm']
        for number, group in enumerate(reversed(retained), 1):
            self.assertEqual(len(group['frames']), 2)
            for frame in group['frames']:
                slot = frame['slot']
                device = frame['deviceId']
                self.assertEqual(frame['exposureUs'], exposures[device])
                pixels = self.rig._image(device, group['triggerId']).tobytes()
                url = f"{self.url}/frame/{slot}?group={group['number']}"
                with Image.open(io.BytesIO(self.client.get(url).data)) as view:
                    self.assertEqual(view.tobytes(), pixels)

                name = f'{slot}_cal_{number:05d}{suffixes[number - 1]}.tiff'
                expected[name] = pixels

        (self.folder / 'calibration').mkdir(exist_ok=True)
        state = self.good('save')
        self.assertEqual(state['groups'], [])
        self.assertEqual(set(self.contents('calibration')), set(expected))
        self.assertFalse((self.folder / 'calibration_history').exists())
        self.good('close')
        self.assertEqual(self.rig.exposures, original)

        disconnected = Mock(side_effect=RuntimeError('Disconnected'))
        client = simulated_app(
            self.root / 'projects',
            capture_rig=disconnected,
            capture_lock=self.host_lock,
        ).test_client()
        saved = client.get(self.prefix + 'saved').json['groups']
        self.assertEqual(saved, state['savedGroups'])
        self.assertEqual([g['z'] for g in saved], [1.25, -2, 0, None])
        for group in saved:
            for frame in group['frames']:
                path = self.folder / frame['path']
                with path.open('rb') as stream, Image.open(stream) as image:
                    self.assertEqual(image.format, 'TIFF')
                    self.assertEqual(image.tobytes(), expected[path.name])

                url = self.prefix + 'saved/frame/' + frame['slot']
                query = {
                    'group': group['number'],
                    'path': frame['path'],
                    'setId': group['setId'],
                }
                reply = client.get(url, query_string=query)
                with Image.open(io.BytesIO(reply.data)) as view:
                    self.assertEqual(view.tobytes(), expected[path.name])
        renamed = self.folder / 'calibration/cam0_cal_00001.tiff'
        renamed.rename(renamed.with_name('cam7_cal_00012_z0in.tiff'))
        updated = client.get(self.prefix + 'saved').json['groups'][0]
        self.assertEqual(updated['number'], 12)
        self.assertEqual(updated['frames'][0]['slot'], 'cam7')
        self.assertEqual((updated['z'], updated['units']), (0, 'in'))
        disconnected.assert_not_called()

    def test_second_client_cannot_mix_saved_sets(self):
        self.good('')
        self.acquire([-1])
        self.good('save')

        reader = self.client.application.test_client()
        busy = reader.post(self.prefix + str(uuid4()), json={})
        self.assertEqual(busy.status_code, 409)
        url = self.prefix + 'saved/frame/cam1'

        def selection():
            group = reader.get(self.prefix + 'saved').json['groups'][0]
            return {
                'setId': group['setId'],
                'path': group['frames'][1]['path'],
                'group': group['number'],
            }

        def pixels(query):
            response = reader.get(url, query_string=query)
            self.assertEqual(response.status_code, 200)
            with Image.open(io.BytesIO(response.data)) as image:
                return image.tobytes()

        old = selection()
        before = pixels(old)
        self.acquire([2])
        self.good('save')
        current = selection()
        self.assertEqual(
            current['path'],
            'calibration/cam1_cal_00001_z2mm.tiff',
        )
        self.assertNotEqual(pixels(current), before)
        self.assertEqual(reader.get(url, query_string=old).status_code, 409)
        wrong_name = dict(current, path=old['path'])
        response = reader.get(url, query_string=wrong_name)
        self.assertEqual(response.status_code, 409)

        self.acquire([2])
        self.good('save')
        self.assertEqual(selection()['path'], current['path'])
        stale = reader.get(url, query_string=current)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(reader.get(url + '?group=1').status_code, 422)

    def test_replacements_archive_whole_sets_and_discard_changes_nothing(self):
        self.good('')
        self.acquire([None, 3])
        self.good('save')
        first = self.contents('calibration')
        self.acquire([0])
        self.good('save')
        second = self.contents('calibration')
        self.acquire([-1])
        self.good('save')
        third = self.contents('calibration')

        self.acquire([5])
        self.good('clear')
        self.assertEqual(self.post('save').status_code, 422)
        self.acquire([6])
        self.good('close')
        self.assertEqual(self.good('')['groups'], [])
        self.assertEqual(self.contents('calibration'), third)
        history = self.folder / 'calibration_history'
        self.assertEqual(
            sorted(path.name for path in history.iterdir()),
            ['calibration_0', 'calibration_1'],
        )
        self.assertEqual(self.archive(0), first)
        self.assertEqual(self.archive(1), second)

        url = '/api/projects/jet-experiment'
        folder = 'calibration_history/calibration_0'
        files = self.client.get(url + '/files', query_string={'path': folder})
        names = {entry['name'] for entry in files.json['entries']}
        self.assertEqual(names, set(first))
        name = 'cam1_cal_00001.tiff'
        query = {'path': f'{folder}/{name}'}
        with self.client.get(url + '/file', query_string=query) as response:
            self.assertEqual(response.data, first[name])

        # Gaps in imported history must not recycle earlier numbers.
        (history / 'calibration_1').rename(history / 'calibration_7')
        self.acquire([7])
        self.good('save')
        self.assertEqual(self.archive(8), third)
        self.assertEqual(self.archive(7), second)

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
                frames.pop("gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002")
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
        other = simulated_app(self.root / "other", capture_lock=self.host_lock).test_client()
        open_examples(other, self.root / "other", "jet-experiment")
        other_url = self.prefix + str(uuid4())
        self.assertEqual(other.post(other_url, json={}).status_code, 409)
        self.assertEqual(other.post(other_url + "/close", json={}).status_code, 200)
        override = {
            'exposures': dict.fromkeys(state['exposures'], 240),
            'z': None,
            'units': 'mm',
        }
        self.assertEqual(self.post('settings', override).status_code, 422)
        self.assertEqual(self.client.get(self.url).json["exposures"], state["exposures"])
        self.good("close")
        self.assertEqual(other.post(other_url, json={}).status_code, 200)
        self.assertEqual(other.post(other_url + "/close", json={}).status_code, 200)

    def test_queued_triggers_keep_their_pose_even_on_immediate_stop(self):
        self.good("")
        self.good("settings", {"z": 1, "units": "mm"})
        self.good("start", {"mode": "triggered", "rate": 1})
        with patch.object(self.rig, "next_group", return_value=None):
            self.good("trigger")
            self.good("settings", {"z": 2, "units": "cm"})
            self.good("trigger")
        state = self.good("stop")
        self.assertEqual([(g["z"], g["units"]) for g in reversed(state["groups"])], [(1, "mm"), (2, "cm")])

    def test_retention_applies_at_trigger_time(self):
        state = self.good('', {'retain': False})
        self.assertFalse(state['retain'])
        self.good('start', {'mode': 'triggered', 'rate': 1})
        preview = self.url + '/frame/cam1'
        self.assertEqual(self.client.get(preview).status_code, 204)
        self.good('trigger')
        self.wait_for(lambda _: self.client.get(preview).status_code == 200)
        self.assertEqual(self.client.get(self.url).json['groups'], [])

        with patch.object(self.rig, 'next_group', return_value=None):
            self.good('trigger')
            self.good('settings', {
                'z': -1.5,
                'units': 'cm',
            })
            self.good('retain', {'retain': True})
            self.good('trigger')
            self.good('retain', {'retain': False})
            self.good('trigger')

        self.assertEqual(self.post('save').status_code, 409)
        group, = self.good('stop')['groups']
        self.assertEqual((group['number'], group['triggerId']), (1, 3))
        self.assertEqual((group['z'], group['units']), (-1.5, 'cm'))
        self.assertEqual(self.contents('calibration'), {})

    def test_retention_validates_boolean_and_open_is_idempotent(self):
        self.assertEqual(self.post('', {'retain': 'false'}).status_code, 422)
        self.assertTrue(self.good('')['retain'])
        self.good('retain', {'retain': False})
        for data in ({}, {'retain': 0}, {'retain': 'false'}, {'retain': None}):
            self.assertEqual(self.post('retain', data).status_code, 422)
        self.assertFalse(self.good('', {'retain': True})['retain'])

    def test_delivered_group_uses_current_retention_and_z_settings(self):
        exposures = self.good('', {'retain': True})['exposures']
        self.good("start", {"mode": "triggered", "rate": 1})
        self.good("settings", {"z": 2, "units": "mm"})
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
                response = self.post('preview/cam0')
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

    def test_failed_verification_and_publication_preserve_sets_for_retry(self):
        self.good('')
        self.acquire([1])
        self.good('save')
        self.acquire([2])
        self.good('save')
        current = self.contents('calibration')
        history = self.archive(0)
        pending = self.acquire([3])

        save = Image.Image.save
        rename = Path.rename

        def corrupt(image, path, **options):
            if path.name.startswith('cam1'):
                image = Image.new(image.mode, image.size)
            save(image, path, **options)

        def fail_publish(source, target):
            if source.name.startswith('.cal-'):
                raise OSError('Cannot publish replacement')
            return rename(source, target)

        full = OSError('disk full')
        failures = [
            patch.object(Image.Image, 'save', side_effect=full),
            patch.object(Image.Image, 'save', corrupt),
            patch.object(Path, 'rename', fail_publish),
        ]
        for failure in failures:
            with failure:
                self.assertEqual(self.post('save').status_code, 500)
            self.assertEqual(self.contents('calibration'), current)
            self.assertEqual(self.archive(0), history)
            unpublished = self.folder / 'calibration_history/calibration_1'
            self.assertFalse(unpublished.exists())
            self.assertFalse(list(self.folder.glob('.cal-*')))
            self.assertEqual(self.client.get(self.url).json['groups'], pending)

        self.good('save')
        self.assertEqual(self.archive(1), current)

    def test_mono16_pixels_and_preview_scale_round_trip(self):
        dataset = CalibrationDataset(self.folder / 'calibration')
        image = Image.new('I;16', (12, 8), 4095)
        image.info['sensorBits'] = 12
        group = dataset.save([({'z': None}, {'cam0': image})])[0]
        path = group['frames'][0]['path']
        original = dataset.frame(1, 'cam0', group['setId'], path)
        self.assertEqual(original.getpixel((0, 0)), 4095)

        query = {'group': 1, 'path': path, 'setId': group['setId']}
        url = self.prefix + 'saved/frame/cam0'
        response = self.client.get(url, query_string=query)
        with Image.open(io.BytesIO(response.data)) as view:
            self.assertEqual(view.getpixel((0, 0)), 255)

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
            'devices': [{'id': assignment['deviceId'], 'serial': 'SYNC001', 'adapter': 'opensync'}],
            'profiles': [{**workspace['opensync']['profiles'][0], 'id': assignment['profileId']}],
        }

        sync = CalibrationSynchronizer(wiring, catalog)
        basler = Mock()
        basler.exposures.return_value = {camera_id: 300.0}
        basler.exposure_limits.return_value = {camera_id: (10, 1000)}
        basler.poll_trigger_group.return_value = None
        basler.drain_trigger_groups.return_value = ()

        def rig_factory(records):
            return HardwareCaptureRig(records, basler, sync)

        app = simulated_app(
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
        for port in (readback, stale, returned):
            port.values['*IDN'] = 'OpenPIV,OpenSync,SYNC001,F1'
        connect = Mock(side_effect=[readback, stale, returned])
        self.enterContext(patch('opencapture.adapters.opensync.Serial', connect))
        device = {
            'id': 'opensync:SYNC001',
            'serial': 'SYNC001',
            'identity': stale.values['*IDN'],
            'port': 'COM5',
        }
        scan.return_value = ([device], [])
        opened = self.good('', {'retain': True})
        minimum, maximum = opened['rateLimits']
        self.assertLessEqual(minimum, 0.0625)
        self.assertGreater(maximum, 100)
        # The configured 8 µs pulse still has to fit.
        self.assertLess(maximum, 1_000_000 / 8)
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
                for port in (first, returned):
                    port.values['*IDN'] = 'OpenPIV,OpenSync,SYNC001,F1'
                initial = {
                    'id': 'opensync:SYNC001',
                    'serial': 'SYNC001',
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
                readback.values['*IDN'] = first.values['*IDN']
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
        original = {
            self.cameras[0]['deviceId']: 115.0,
            self.cameras[1]['deviceId']: 275.0,
        }
        changed = dict.fromkeys(original, 300.0)
        current = original.copy()
        basler.exposures.side_effect = current.copy
        basler.set_exposures.side_effect = current.update
        basler.exposure_limits.return_value = dict.fromkeys(original, (10, 1000))
        sync.supports_trigger = True
        sync.rate_limits.return_value = (.1, 30)
        rig.open()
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
