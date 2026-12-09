import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import imageio.v3 as iio
import yaml
from PIL import Image

from fixtures.assignments import assignment_request
from fixtures.camera_bench import PatternStream
from opencapture.__main__ import main
from opencapture.adapters.camera import CameraAdapter
from opencapture.adapters.discovery import DeviceInventory
from opencapture.adapters.genicam import GenICamAdapter
from opencapture.adapters.opensync import OpenSyncAdapter
from opencapture.adapters.registry import AdapterRegistry
from opencapture.app import create_app
from opencapture.experiment import project_experiment, resolve_experiment
from opencapture.user_state import UserState
from opencapture.validation import ProjectError


class CameraAdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(
            os.environ, HOME=str(self.root), USERPROFILE=str(self.root),
        ))
        self.state = UserState(self.root / '.opencapture')
        self.registry = AdapterRegistry(self.state)
        self.drivers = {}
        for vendor, marker in [('North', 17), ('South', 92)]:
            name = vendor.lower()
            self.install(name, (
                'from fixtures.camera_bench import PatternCamera\n\n'
                f'class {vendor}(PatternCamera):\n'
                f'    vendor = {vendor!r}\n'
                f'    marker = {marker}\n'
                '    events = []\n\n'
                f'camera_adapter = {vendor}\n'
            ))
            self.drivers[name] = self.registry.camera(name)
        self.install('timer', (
            'from fixtures.camera_bench import BenchClock as synchronizer_adapter\n'
        ))

        for adapter in (OpenSyncAdapter, self.registry.camera('genicam')):
            self.enterContext(patch.object(adapter, 'scan', return_value=([], [])))
        self.enterContext(patch.object(self.registry.camera('genicam'), 'producer_paths', return_value=[]))

        self.lock = self.root / 'host.lock'
        inventory = DeviceInventory(self.lock, self.registry)
        self.client = create_app(
            self.root / 'projects',
            profile_root=self.state.root / 'profiles',
            user_state=self.state,
            inventory=inventory,
            capture_lock=self.lock,
        ).test_client()

    def install(self, name, source):
        file = self.root / (name + '.py')
        file.write_text(source, encoding='utf-8')
        self.registry.install(name, file)

    def json(self, reply):
        self.assertLess(reply.status_code, 300, reply.get_data(as_text=True))
        return reply.get_json()

    def project(self, *, assign_timer=True, paired=False, native=None):
        library = self.json(self.client.get('/api/profiles'))
        profiles = [
            ('profiles', 'timer', {
                'name': 'Timer', 'adapter': 'timer', 'outputChannels': 3,
                'externalTrigger': True, 'externalGate': False,
            }),
            ('laserProfiles', 'light', {'name': 'Light', 'kind': 'diode', 'minDurationUs': 1}),
        ]
        cameras = []
        for i, (name, driver) in enumerate(self.drivers.items()):
            profiles.append(('cameraProfiles', name, {
                'name': name, 'adapter': name, 'triggerInput': i,
                'defaultExposureUs': 100 if paired else (210, 330)[i],
                'triggerDelayUs': 20,
                'timingByDepth': {
                    depth: {'minInterframeUs': 60, 'maxFrameRateHz': 100}
                    for depth in ('Mono8', 'Mono10', 'Mono12')
                },
                'bitDepths': ['Mono8', 'Mono10', 'Mono12'],
                'minGainDb': 0,
                'maxGainDb': 12,
                'sensorBinning': True,
            }))
            if native:
                profile = profiles[-1][2]
                fixed = native == 'fixed'
                table = {}
                for depth in profile['bitDepths']:
                    row = {'minInterframeUs': 60, 'maxFrameRateHz': 8, 'maxPivRateHz': 5}
                    if fixed:
                        row['exposure1Us'] = 150 if depth == 'Mono12' else 130
                    table[depth] = row

                profile.update(pivShutter=True, fixedExposures=fixed, timingByDepth=table)
                if not fixed:
                    profile['pivExposure'] = {
                        'minExposureUs': 80, 'maxExposureUs': 120, 'defaultExposureUs': 100,
                    }

            cameras.append({
                'slot': f'cam{i}', 'deviceId': f'{driver.vendor}:123', 'profileId': name,
            })
        for category, key, data in profiles:
            library = self.json(self.client.put(
                f'/api/profiles/{category}/{key}',
                json={'revision': library['revision'], 'profile': data},
            ))

        workspace = self.json(self.client.post('/api/projects', json={'name': 'Patterns'}))
        url = '/api/projects/' + workspace['project']['id']
        registration = {'deviceId': 'bench-unit-A', 'profileId': 'timer'}
        sync = {
            **registration, 'laserProfileId': 'light', 'registrations': [registration],
            'outputs': ['diode-1', 'camera-0', 'camera-1'], 'trigger': 'disabled', 'gate': 'disabled',
        }
        acquisition = {
            **workspace['project']['acquisition'],
            'mode': 'double_exposure_ab' if paired else 'single_exposure',
            'repetitionFrequencyHz': 5,
            'sampleCount': 2 if paired else 4,
            'interframeUs': 100,
            'diodePulseDurationUs': 20 if paired else None,
        }
        sections = [('cameras', cameras), ('acquisition', acquisition)]
        if assign_timer:
            sections.append(('synchronizer', sync))
        for key, value in sections:
            workspace = self.json(self.client.put(
                url + '/' + key,
                json=assignment_request(workspace, key, value),
            ))
        return url, workspace

    def wait_for(self, url, condition):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            snapshot = self.json(self.client.get(url))
            if condition(snapshot):
                return snapshot
            time.sleep(0.02)
        self.fail(f'Timed out waiting for {url}: {snapshot}')

    def test_two_profile_selected_adapters_write_distinct_browser_and_cli_tiffs(self):
        url, workspace = self.project(paired=True)
        project = Path(workspace['projectPath'])
        revision = workspace['project']['revision']
        timer = self.registry.synchronizer('timer')
        timer.events.clear()
        timing = self.json(self.client.get(url + '/capture/timing'))
        self.assertEqual(timer.events, [])
        pulses = timing['pulse_params']
        self.assertEqual(pulses['channel_1']['data'], [90e-6, 110e-6, 190e-6, 210e-6])
        self.assertEqual(pulses['channel_2']['data'], [0, 1e-6, 160e-6, 161e-6])
        self.assertEqual(pulses['channel_3']['data'], pulses['channel_2']['data'])

        applied = self.json(self.client.post(
            url + '/capture/apply',
            json={'revision': revision},
        ))
        self.assertTrue(applied['ready'], applied)
        self.assertEqual(self.drivers['north'].closing_exposure, 100)
        self.assertEqual(self.drivers['south'].closing_exposure, 100)

        run = url + '/capture/' + str(uuid4())
        self.json(self.client.post(run, json={'revision': workspace['project']['revision']}))
        result = self.wait_for(run, lambda row: row['state'] == 'Finalized')
        self.assertEqual(result['outcome'], 'success', result)
        saved = self.json(self.client.post(run + '/review/save', json={'removed_samples': []}))
        self.assertEqual([c['saved'] for c in saved['cameras']], [4, 4])
        self.check_images(Path(saved['output_directory']))
        loads = [event for event in timer.events if event[0] == 'load']
        self.assertEqual(loads, [('load', timing['clock_params'], pulses)] * 2)
        self.assertEqual(self.drivers['north'].stream_exposure, 100)
        self.assertEqual(self.drivers['south'].stream_exposure, 100)

        document = project_experiment(project, {'root': 'projects', 'folder': 'images'})
        self.assertEqual(document['capture']['diode_pulse_duration_us'], 20)
        experiment = self.root / 'patterns.yaml'
        experiment.write_text(yaml.safe_dump(document), encoding='utf-8')
        with (
            patch('opencapture.adapters.registry.app_data_root', return_value=self.state.root),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.lock)),
            redirect_stdout(StringIO()) as log,
        ):
            code = main(['run', str(experiment), '--projects', str(project)])
        self.assertEqual(code, 0, log.getvalue())
        path = log.getvalue().split('Output directory: ')[-1].strip()
        self.check_images(Path(path))

    def discover_obsolete_camera(self):
        driver = self.drivers['north']
        cameras, issues = driver.scan()
        obsolete_id = 'gentl:Fixture:A'
        obsolete = {**cameras[0], 'id': obsolete_id}
        self.enterContext(patch.object(
            driver, 'scan', return_value=([obsolete, *cameras], issues),
        ))
        return obsolete_id

    def test_create_and_retry_with_obsolete_camera_in_discovery(self):
        obsolete_id = self.discover_obsolete_camera()
        intent = {'name': 'Patterns', 'creationId': str(uuid4())}
        created = self.client.post('/api/projects', json=intent)
        self.assertEqual(created.status_code, 201, created.get_json())
        workspace = created.get_json()
        project = workspace['project']
        self.assertEqual(project['revision'], 1)
        self.assertTrue(any(
            obsolete_id in issue for issue in workspace['inventoryIssues']
        ))
        self.assertCountEqual(
            [row['id'] for row in workspace['opensync']['cameraDevices']],
            ['North:123', 'South:123'],
        )

        manifest = Path(workspace['projectPath']) / 'project.json'
        saved = manifest.read_bytes()
        self.assertEqual(json.loads(saved), project)
        retry = self.client.post('/api/projects', json=intent)
        self.assertEqual(retry.status_code, 200, retry.get_json())
        self.assertEqual(retry.get_json()['project'], project)
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertEqual(
            list(manifest.parent.parent.rglob('project.json')), [manifest],
        )

    def test_save_and_reopen_after_discovering_obsolete_camera(self):
        url, workspace = self.project()
        original = workspace['project']
        obsolete_id = self.discover_obsolete_camera()
        self.json(self.client.get('/api/adapters?refresh=1'))

        saved = self.json(self.client.put(url + '/settings', json={
            'revision': original['revision'],
            'settings': {'notes': 'updated'},
        }))
        expected = {
            **original,
            'notes': 'updated',
            'revision': original['revision'] + 1,
        }
        self.assertEqual(saved['project'], expected)
        self.assertTrue(any(
            obsolete_id in issue for issue in saved['inventoryIssues']
        ))

        folder = Path(saved['projectPath'])
        manifest = folder / 'project.json'
        content = manifest.read_bytes()
        self.assertEqual(json.loads(content), expected)
        reopened = self.json(self.client.post(
            '/api/projects/open', json={'path': str(folder)},
        ))
        self.assertEqual(reopened['project'], expected)

        camera = {
            'slot': 'cam2',
            'deviceId': obsolete_id,
            'profileId': 'north',
        }
        rejected = self.client.put(url + '/cameras', json={
            'revision': expected['revision'],
            'cameras': [*expected['cameras'], camera],
            'selectedIdentities': {
                obsolete_id: [obsolete_id, 'north', 'north', '123'],
            },
        })
        self.assertEqual(rejected.status_code, 409, rejected.get_json())
        self.assertEqual(manifest.read_bytes(), content)
        self.assertFalse((folder / 'devices' / 'cam2.json').exists())

    def test_new_camera_must_match_the_identity_selected_before_save(self):
        url, workspace = self.project()
        folder = Path(workspace['projectPath'])
        north = self.drivers['north']
        south = self.drivers['south']
        north_rows, _ = north.scan()
        south_rows, _ = south.scan()
        selected = {**north_rows[0], 'id': '0', 'serial': '456'}
        assignment = {'slot': 'cam2', 'deviceId': '0', 'profileId': 'north'}
        cameras = [*workspace['project']['cameras'], assignment]

        def project_files():
            return {
                path: path.read_bytes() for path in folder.rglob('*')
                if path.is_file()
            }

        original = project_files()
        for adapter_swap in (True, False):
            with (
                self.subTest(adapter_swap=adapter_swap),
                patch.object(north, 'scan') as scan_north,
                patch.object(south, 'scan') as scan_south,
            ):
                scan_north.return_value = ([*north_rows, selected], [])
                scan_south.return_value = (south_rows, [])
                shown = self.json(self.client.get(url + '/devices'))
                device = next(
                    row for row in shown['opensync']['cameraDevices']
                    if row['id'] == '0'
                )
                self.assertEqual(device['adapter'], 'north')
                payload = assignment_request(shown, 'cameras', cameras)

                if adapter_swap:
                    scan_north.return_value = (north_rows, [])
                    scan_south.return_value = ([*south_rows, selected], [])
                    self.json(self.client.get(url + '/devices'))
                else:
                    replacement = {**selected, 'serial': '789'}
                    scan_north.return_value = ([*north_rows, replacement], [])

                for attempt in range(2):
                    reply = self.client.put(url + '/cameras', json=payload)
                    self.assertEqual(reply.status_code, 409, attempt)
                    self.assertEqual(project_files(), original)

                reopened = self.json(self.client.post(
                    '/api/projects/open', json={'path': str(folder)},
                ))
                self.assertEqual(reopened['project'], workspace['project'])

                if not adapter_swap:
                    unbound = payload.copy()
                    del unbound['selectedIdentities']
                    reply = self.client.put(url + '/cameras', json=unbound)
                    self.assertEqual(reply.status_code, 409)
                    self.assertEqual(project_files(), original)

                    refreshed = self.json(self.client.get(url + '/devices'))
                    saved = self.json(self.client.put(
                        url + '/cameras',
                        json=assignment_request(refreshed, 'cameras', cameras),
                    ))
                    project = saved['project']
                    self.assertEqual(
                        project['revision'], payload['revision'] + 1,
                    )
                    assigned = next(
                        row for row in project['setupRecords']['cameraDevices']
                        if row['id'] == '0'
                    )
                    self.assertEqual(assigned['serial'], '789')

    def test_conflicting_discovery_preserves_saved_camera(self):
        url, workspace = self.project()
        assignments = workspace['project']['cameras']
        folder = Path(workspace['projectPath'])
        original = workspace['project']['setupRecords']['cameraDevices']
        north = self.drivers['north']
        south = self.drivers['south']
        camera = north.scan()[0][0]
        other = {**south.scan()[0][0], 'id': camera['id'], 'serial': '456'}

        cases = (
            ([camera], [other]),  # Both adapters report the same ID.
            ([], [other]),  # Only the other adapter is online.
            ([], [camera]),  # Same vendor and serial, different adapter.
            ([{**camera, 'serial': '456'}], []),  # Same adapter, new serial.
        )
        for north_rows, south_rows in cases:
            with (
                self.subTest(north=north_rows, south=south_rows),
                patch.object(north, 'scan', return_value=(north_rows, [])),
                patch.object(south, 'scan', return_value=(south_rows, [])),
            ):
                refreshed = self.json(self.client.get(url + '/devices'))
                issues = ' '.join(refreshed['inventoryIssues'])
                self.assertIn(camera['id'], issues)
                if north_rows and south_rows:
                    inventory = self.json(self.client.get('/api/adapters'))
                    self.assertEqual(inventory['cameraDevices'], [])
                    self.assertIn(camera['id'], ' '.join(inventory['issues']))

                devices = refreshed['opensync']['cameraDevices']
                assigned = next(
                    row for row in devices if row['id'] == camera['id']
                )
                self.assertFalse(assigned['connected'])
                self.assertEqual(assigned['adapter'], 'north')
                self.assertEqual(assigned['serial'], camera['serial'])

                self.json(self.client.put(url + '/cameras', json={
                    'revision': refreshed['project']['revision'],
                    'cameras': assignments,
                }))
                reopened = self.json(self.client.post(
                    '/api/projects/open', json={'path': str(folder)},
                ))
                project = reopened['project']
                self.assertEqual(project['cameras'], assignments)
                self.assertCountEqual(
                    project['setupRecords']['cameraDevices'], original,
                )
                self.assertEqual(
                    reopened['cameraFiles'], workspace['cameraFiles'],
                )

        restored = self.json(self.client.get(url + '/devices'))
        self.assertEqual(restored['inventoryIssues'], [])
        self.assertTrue(all(
            row['connected'] for row in restored['opensync']['cameraDevices']
        ))

    def check_native_pair(self, native):
        url, workspace = self.project(paired=True, native=native)
        for index in range(2):
            workspace = self.json(self.save_roi(
                url, workspace, index, None, 110, bitDepth='Mono12',
            ))

        body = {'revision': workspace['project']['revision']}
        timing = self.json(self.client.get(url + '/capture/timing'))
        channels = timing['pulse_params']
        exposure = 150 if native == 'fixed' else 110
        for channel in ('channel_2', 'channel_3'):
            self.assertEqual(channels[channel]['data'], [0, 1e-6])
        self.assertEqual(channels['channel_1']['data'], [
            (exposure + offset) / 1e6 for offset in (-10, 10, 90, 110)
        ])

        applied = self.json(self.client.post(url + '/capture/apply', json=body))
        self.assertTrue(applied['ready'], applied)
        run = url + '/capture/' + str(uuid4())
        self.json(self.client.post(run, json=body))
        result = self.wait_for(run, lambda row: row['state'] == 'Finalized')
        self.assertEqual(result['outcome'], 'success', result)
        self.assertEqual([row['received'] for row in result['cameras']], [4, 4])

        for driver in self.drivers.values():
            self.assertEqual(driver.last_shutter, 'piv_' + native)
            self.assertEqual(driver.stream_exposure, exposure)
            self.assertEqual(driver.closing_exposure, 300 if native == 'fixed' else 110)
        timer = self.registry.synchronizer('timer')
        loads = [event for event in timer.events if event[0] == 'load']
        self.assertEqual(loads[-2:], [('load', timing['clock_params'], channels)] * 2)

        acquisition = {**workspace['project']['acquisition'], 'mode': 'single_exposure'}
        reopened = self.json(self.client.put(url + '/acquisition', json={
            **body, 'acquisition': acquisition,
        }))
        applied = self.json(self.client.post(url + '/capture/apply', json={
            'revision': reopened['project']['revision'],
        }))
        self.assertTrue(applied['ready'], applied)
        for driver in self.drivers.values():
            self.assertEqual(driver.last_shutter, 'single')
            self.assertEqual(driver.closing_exposure, 110)

        project = Path(workspace['projectPath'])
        for slot in ('cam0', 'cam1'):
            record = json.loads((project / 'devices' / f'{slot}.json').read_bytes())
            self.assertEqual((record['bitDepth'], record['exposureUs']), ('Mono12', 110))

    def test_fixed_native_pair(self):
        self.check_native_pair('fixed')

    def test_adjustable_native_pair(self):
        self.check_native_pair('adjustable')

    def save_roi(self, url, workspace, index, bounds, exposure=None, **output):
        camera = workspace['project']['cameras'][index]
        if exposure is None:
            record = workspace['cameraFiles'][camera['slot']]
            exposure = record['exposureUs']

        return self.client.put(url + '/roi', json={
            'revision': workspace['project']['revision'],
            'roi': {
                'slot': camera['slot'],
                'deviceId': camera['deviceId'],
                'bounds': bounds,
                'exposureUs': exposure,
                **output,
            },
        })

    def test_shared_current_profile_and_separate_camera_files(self):
        url, workspace = self.project()
        cameras = workspace['project']['cameras']
        cameras[1]['profileId'] = 'north'

        def assign():
            return self.json(self.client.put(url + '/cameras', json={
                'revision': workspace['project']['revision'],
                'cameras': cameras,
            }))

        workspace = assign()
        left = {'xStart': 1, 'yStart': 2, 'xEnd': 8, 'yEnd': 5}
        right = {'xStart': 2, 'yStart': 1, 'xEnd': 6, 'yEnd': 7}
        for invalid in ({'xStart': 0}, {**left, 'yEnd': 2},
                        {**left, 'xEnd': 1.5}, {**left, 'xStart': -1}):
            reply = self.save_roi(url, workspace, 0, invalid)
            self.assertEqual(reply.status_code, 422)
            self.assertIn('cam0', reply.get_json()['error'])

        stale = workspace
        workspace = self.json(self.save_roi(url, workspace, 0, left, 220))
        self.assertEqual(self.save_roi(url, stale, 0, None).status_code, 409)
        workspace = self.json(self.save_roi(url, workspace, 1, right, 340))
        workspace = assign()
        refreshed = self.json(self.client.get(url + '/devices'))
        self.assertEqual(refreshed['cameraFiles'], workspace['cameraFiles'])
        self.assertEqual(workspace['project']['cameras'], cameras)

        for depth in ('Mono8', 'Mono10', 'Mono12'):
            workspace = self.json(self.save_roi(
                url, workspace, 0, left, bitDepth=depth, gainDb=3.25,
            ))
            workspace = self.json(self.save_roi(
                url, workspace, 1, right, bitDepth=depth, gainDb=9.5,
                sensorBinning=True,
            ))
            body = {'revision': workspace['project']['revision']}
            driver = self.drivers['north']
            driver.events.clear()
            reply = self.json(self.client.post(url + '/capture/apply', json=body))
            self.assertTrue(reply['ready'], reply)
            self.assertEqual([e[0] for e in driver.events], [
                'open', 'close session', 'open', 'close session',
            ])

        driver.marker = 3001
        run = url + '/capture/' + str(uuid4())
        self.json(self.client.post(run, json=body))
        result = self.wait_for(run, lambda row: row['state'] == 'Finalized')
        self.assertEqual(result['outcome'], 'success', result)
        saved = self.json(self.client.post(
            run + '/review/save', json={'removed_samples': []},
        ))
        files = sorted(Path(saved['output_directory']).rglob('*.tif'))
        self.assertEqual(len(files), 8)
        for file in files:
            pixels = iio.imread(file)
            shape = (3, 7) if 'cam0' in str(file) else (6, 4)
            self.assertEqual(pixels.shape, shape)
            self.assertEqual(pixels.dtype.name, 'uint16')
            self.assertIn(int(pixels[0, 0]), (3001, 3002))

        workspace = self.json(self.save_roi(url, workspace, 1, None))
        cameras[0]['slot'], cameras[1]['slot'] = 'cam1', 'cam0'
        workspace = assign()
        records = self.json(self.client.get(url))['cameraFiles']
        self.assertEqual(records['cam1']['roi'], left)
        self.assertEqual(records['cam1']['bitDepth'], 'Mono12')
        self.assertEqual(records['cam1']['gainDb'], 3.25)
        self.assertFalse(records['cam1']['sensorBinning'])
        self.assertEqual(records['cam0']['gainDb'], 9.5)
        self.assertTrue(records['cam0']['sensorBinning'])
        self.assertIsNone(records['cam0']['roi'])
        self.assertEqual(records['cam0']['exposureUs'], 340)
        self.assertEqual(records['cam1']['exposureUs'], 220)

    def test_missing_exposure_ignores_shared_setting_without_writes(self):
        url, workspace = self.project()
        folder = Path(workspace['projectPath'])
        camera = folder / 'devices' / 'cam1.json'
        record = workspace['cameraFiles']['cam1']
        del record['exposureUs']
        camera.write_text(json.dumps(record), encoding='utf-8')
        project = folder / 'project.json'
        legacy = workspace['project']
        legacy['acquisition']['exposureUs'] = 999
        project.write_text(json.dumps(legacy), encoding='utf-8')
        original = camera.read_bytes(), project.read_bytes()

        self.assertEqual(self.client.get(url).status_code, 409)
        with self.assertRaises(ProjectError):
            project_experiment(folder, {'root': 'projects', 'folder': 'images'})
        self.assertEqual((camera.read_bytes(), project.read_bytes()), original)

    def test_camera_save_checks_current_limits_without_devices(self):
        url, workspace = self.project()
        self.json(self.client.put('/api/profiles/cameraProfiles/north', json={
            'revision': workspace['profileRevision'],
            'profile': {
                'name': 'north',
                'adapter': 'north',
                'triggerInput': 0,
                'bitDepths': ['Mono8'],
                'timingByDepth': {'Mono8': {'minInterframeUs': 60, 'maxFrameRateHz': 100}},
                'minExposureUs': 100,
                'maxExposureUs': 250,
                'defaultExposureUs': 100,
            },
        }))
        folder = Path(workspace['projectPath'])
        path = folder / 'devices' / 'cam0.json'
        before = path.read_bytes()
        self.assertEqual(json.loads(before)['exposureUs'], 210)
        bounds = {'xStart': 0, 'yStart': 0, 'xEnd': 8, 'yEnd': 8}
        with (
            patch.object(DeviceInventory, 'snapshot', side_effect=AssertionError),
            patch.object(CameraAdapter, 'open', side_effect=AssertionError),
        ):
            for value in (0, True, 150.5, 99, 251):
                reply = self.save_roi(url, workspace, 0, bounds, value)
                self.assertEqual(reply.status_code, 422)
                self.assertEqual(path.read_bytes(), before)

            for value in (100, 250):
                workspace = self.json(
                    self.save_roi(url, workspace, 0, bounds, value),
                )
                self.assertEqual(json.loads(path.read_bytes())['exposureUs'], value)

        cameras = workspace['project']['cameras']
        for assignments in ([cameras[1]], cameras):
            workspace = self.json(self.client.put(
                url + '/cameras',
                json=assignment_request(workspace, 'cameras', assignments),
            ))

        self.assertIsNone(workspace['cameraFiles']['cam0']['roi'])
        self.assertEqual(workspace['cameraFiles']['cam0']['exposureUs'], 100)
        self.assertEqual(workspace['cameraFiles']['cam1']['exposureUs'], 330)

    def test_changed_capabilities_preserve_choices_until_explicit_save(self):
        url, workspace = self.project()
        options = {
            'bitDepth': 'Mono10',
            'gainDb': 4.25,
            'sensorBinning': True,
        }
        workspace = self.json(self.save_roi(url, workspace, 0, None, **options))
        path = Path(workspace['projectPath']) / 'devices' / 'cam0.json'
        original = path.read_bytes()

        with (
            patch.object(DeviceInventory, 'snapshot', side_effect=AssertionError),
            patch.object(CameraAdapter, 'open', side_effect=AssertionError),
        ):
            self.json(self.client.put('/api/profiles/cameraProfiles/north', json={
                'revision': workspace['profileRevision'],
                'profile': {
                    'name': 'north',
                    'adapter': 'north',
                    'triggerInput': 0,
                    'bitDepths': ['Mono8'],
                    'timingByDepth': {'Mono8': {'minInterframeUs': 60, 'maxFrameRateHz': 100}},
                    'minGainDb': 0,
                    'maxGainDb': 4,
                },
            }))
            revision = workspace['project']['revision']
            for endpoint, body in (
                ('/capture/apply', {'revision': revision}),
                ('/capture/' + str(uuid4()), {'revision': revision}),
                ('/capture/' + str(uuid4()), {
                    'revision': revision,
                    'focus_camera': 'cam0',
                }),
                ('/calibration/' + str(uuid4()), {}),
            ):
                reply = self.client.post(url + endpoint, json=body)
                self.assertEqual(reply.status_code, 422, reply.json)
                self.assertIn('cam0', reply.json['error'])
                self.assertIn('Sensor Binning', reply.json['error'])

            for key, value in (
                ('sensorBinning', False),
                ('bitDepth', 'Mono8'),
                ('gainDb', 4),
            ):
                reply = self.save_roi(url, workspace, 0, None, **options)
                self.assertEqual(reply.status_code, 422)
                self.assertIn('cam0', reply.json['error'])
                self.assertEqual(path.read_bytes(), original)
                options[key] = value

        loaded = self.json(self.client.get(url))
        self.assertEqual(loaded['cameraFiles'], workspace['cameraFiles'])
        self.json(self.save_roi(url, loaded, 0, None, **options))
        self.assertEqual(json.loads(path.read_bytes())['gainDb'], 4)

    def test_device_exposure_limit_is_checked_at_acquisition(self):
        url, workspace = self.project()
        workspace = self.json(self.save_roi(url, workspace, 1, None, 9))
        body = {'revision': workspace['project']['revision']}
        reply = self.json(self.client.post(url + '/capture/apply', json=body))
        self.assertFalse(reply['ready'])
        self.assertIn('cam1', reply['error'])

        cal = url + '/calibration/' + str(uuid4())
        reply = self.client.post(cal, json={})
        self.assertEqual(reply.status_code, 422)
        self.assertIn('cam1', reply.json['error'])
        for driver in self.drivers.values():
            self.assertEqual(driver.events[-1], ('close session', 300))

    def test_profile_rejects_invalid_exposure_format_and_geometry(self):
        library = self.json(self.client.get('/api/profiles'))
        endpoint = '/api/profiles/cameraProfiles/north'
        invalid = (
            {'defaultExposureUs': None},
            {'defaultExposureUs': False},
            {'defaultExposureUs': 0},
            {'defaultExposureUs': 1.5},
            {'minExposureUs': 301, 'defaultExposureUs': 300},
            {'maxExposureUs': 299, 'defaultExposureUs': 300},
            {'minExposureUs': 0},
            {'maxExposureUs': 400.5},
            {'bitDepth': 'Mono10p'},
            {'bitDepth': 'Mono16'},
            {'bitDepth': None},
            {'bitDepths': []},
            {'bitDepths': ['Mono12']},
            {'bitDepths': ['Mono8', 'Mono10p']},
            {'minGainDb': 3, 'maxGainDb': 2},
            {'minGainDb': None, 'maxGainDb': 12},
            {'minGainDb': 0, 'maxGainDb': float('inf')},
            {'sensorBinning': 1},
            {'roi': None},
            {'resolution': [640, 480]},
        )
        for fields in invalid:
            with self.subTest(fields=fields):
                profile = {
                    'name': 'north', 'adapter': 'north', 'bitDepths': ['Mono8'],
                    'timingByDepth': {'Mono8': {'minInterframeUs': 60, 'maxFrameRateHz': 100}},
                    **fields,
                }
                reply = self.client.put(endpoint, json={
                    'revision': library['revision'],
                    'profile': profile,
                })
                self.assertEqual(reply.status_code, 422)

    def test_calibration_preview_and_start_use_edits_after_open(self):
        url, workspace = self.project()
        cal = url + '/calibration/' + str(uuid4())
        self.json(self.client.post(cal, json={}))
        self.addCleanup(self.client.post, cal + '/close', json={})

        crop = {'xStart': 1, 'yStart': 0, 'xEnd': 8, 'yEnd': 5}
        workspace = self.json(self.save_roi(
            url, workspace, 1, crop, 410, bitDepth='Mono10',
            gainDb=2.5, sensorBinning=True,
        ))
        self.drivers['south'].marker = 987

        preview = self.client.post(cal + '/preview/cam1', json={})
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(self.drivers['south'].preview_exposure, 410)
        self.assertEqual(self.drivers['south'].last_gain, 2.5)
        self.assertEqual(self.drivers['south'].last_factor, 2)
        with Image.open(BytesIO(preview.data)) as image:
            self.assertEqual(image.size, (7, 5))
            self.assertAlmostEqual(
                image.getpixel((0, 0)),
                987 * 255 / 1023,
                delta=1,
            )

        # Start must also pick up edits made after the last preview.
        self.json(self.save_roi(url, workspace, 0, crop, 275))
        self.json(self.client.post(cal + '/start', json={
            'mode': 'triggered', 'rate': 1,
        }))
        self.json(self.client.post(cal + '/trigger', json={}))
        self.wait_for(cal, lambda row: row['groups'] or row['error'])
        self.json(self.client.post(cal + '/stop', json={}))
        saved = self.json(self.client.post(cal + '/save', json={}))

        self.assertEqual(self.drivers['north'].stream_exposure, 275)
        self.assertEqual(self.drivers['south'].stream_exposure, 410)
        first, second = saved['savedGroups'][0]['frames']
        folder = Path(workspace['projectPath'])
        self.assertEqual(iio.imread(folder / first['path']).shape, (5, 7))
        pixels = iio.imread(folder / second['path'])
        self.assertEqual(pixels.shape, (5, 7))
        self.assertEqual(pixels.dtype.name, 'uint16')
        self.assertEqual(int(pixels[0, 0]), 987)

    def test_legacy_missing_and_mismatched_device_files(self):
        url, workspace = self.project()
        folder = Path(workspace['projectPath'])
        path = folder / 'devices' / 'cam0.json'
        saved = json.loads(path.read_bytes())
        path.unlink()
        destination = {'root': 'projects', 'folder': 'images'}
        with self.assertRaisesRegex(ProjectError, 'cam0.json'):
            project_experiment(folder, destination)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertFalse(path.exists())

        saved['deviceId'] = 'South:123'
        path.write_text(json.dumps(saved), encoding='utf-8')
        self.assertEqual(self.client.get(url).status_code, 409)
        with self.assertRaisesRegex(ProjectError, 'cam0.json'):
            project_experiment(folder, destination)

    def test_retired_flags_are_read_only_and_never_enable_binning(self):
        url, workspace = self.project()
        folder = Path(workspace['projectPath'])
        device = folder / 'devices' / 'cam0.json'
        record = json.loads(device.read_bytes())
        record.pop('sensorBinning')
        record.update(pixelBinning=True, gainDb=3.25)
        device.write_text(json.dumps(record), encoding='utf-8')

        path = folder / 'project.json'
        project = json.loads(path.read_bytes())
        for profile in project['setupRecords']['cameraProfiles']:
            profile['pixelBinning'] = True
        path.write_text(json.dumps(project), encoding='utf-8')
        original = path.read_bytes(), device.read_bytes()

        self.assertEqual(self.client.get(url).status_code, 409)
        with self.assertRaises(ProjectError):
            project_experiment(folder, {'root': 'projects', 'folder': 'images'})
        self.assertEqual((path.read_bytes(), device.read_bytes()), original)

    def test_output_rejection_never_starts_and_send_cleanup_can_retry(self):
        url, workspace = self.project()
        bounds = {'xStart': 1, 'yStart': 0, 'xEnd': 9, 'yEnd': 3}
        workspace = self.json(self.save_roi(
            url, workspace, 1, bounds, sensorBinning=True,
        ))
        body = {'revision': workspace['project']['revision']}
        clock = self.registry.synchronizer('timer')
        clock.events.clear()
        apply = url + '/capture/apply'
        reply = self.json(self.client.post(apply, json=body))
        self.assertFalse(reply['ready'])
        self.assertIn('cam1', reply['error'])
        self.assertIn('X end', reply['error'])
        self.assertFalse(any(e[0] == 'load' for e in clock.events))
        for driver in self.drivers.values():
            self.assertEqual([event[0] for event in driver.events], [
                'open', 'close session',
            ])

        for options in ({}, {'focus_camera': 'cam1'}):
            run = url + '/capture/' + str(uuid4())
            self.json(self.client.post(run, json={**body, **options}))
            result = self.wait_for(run, lambda r: r['state'] == 'Finalized')
            self.assertEqual(result['outcome'], 'failure')
            self.assertFalse(result['cleanup_required'])
            self.assertIn('X end', ' '.join(result['faults']))
            if options:
                self.json(self.client.post(run + '/close', json={}))

        cal = url + '/calibration/' + str(uuid4())
        error = self.client.post(cal, json={}).get_json()['error']
        self.assertIn('cam1', error)
        self.assertFalse(any(e[0] == 'start' for e in clock.events))

        workspace = self.json(self.save_roi(url, workspace, 1, None))
        body['revision'] = workspace['project']['revision']
        driver = self.drivers['north']
        with patch.object(driver, 'close', side_effect=OSError('restore')):
            reply = self.json(self.client.post(apply, json=body))
            self.assertFalse(reply['ready'])
            self.assertTrue(reply['cleanup_required'])
            self.assertIn('cam0', reply['error'])
        cleanup = self.client.post(apply + '/cleanup', json={})
        self.assertEqual(cleanup.status_code, 204)
        self.assertTrue(self.json(self.client.post(apply, json=body))['ready'])

    def check_images(self, folder):
        files = sorted(folder.rglob('*.tif'))
        self.assertEqual(len(files), 8)
        for i, driver in enumerate(self.drivers.values()):
            slot = f'cam{i}'
            frames = [
                file for file in files
                if file.parent.name == slot or file.name.startswith(slot + '_')
            ]
            self.assertEqual([int(iio.imread(file)[0, 0]) for file in frames], [
                driver.marker, driver.marker + 1, driver.marker, driver.marker + 1,
            ])
            self.assertIn(('stream', f'{driver.vendor}:123', ('A', 'B')), driver.events)
            self.assertIn(('close stream', f'cam{i}'), driver.events)

    def test_sharpness_opens_only_the_selected_camera(self):
        url, workspace = self.project()
        workspace = self.json(self.save_roi(
            url, workspace, 1, None, bitDepth='Mono10', gainDb=5.5,
            sensorBinning=True,
        ))
        run = url + '/capture/' + str(uuid4())
        self.json(self.client.post(run, json={
            'revision': workspace['project']['revision'], 'focus_camera': 'cam1',
        }))
        result = self.wait_for(run, lambda row: row['state'] == 'Finalized')
        self.assertEqual(result['outcome'], 'success', result)
        self.assertEqual(self.drivers['north'].events, [])
        self.assertEqual(self.drivers['south'].last_gain, 5.5)
        self.assertEqual(self.drivers['south'].last_factor, 2)
        self.assertIn(('close stream', 'cam1'), self.drivers['south'].events)
        self.assertEqual(self.drivers['south'].stream_exposure, 330)
        self.json(self.client.post(run + '/close', json={}))

    def test_stop_without_frames_then_restart_on_same_host(self):
        url, workspace = self.project()
        clock = self.registry.synchronizer('timer')

        def silent_clock(timer):
            return timer.state

        def finalized(row):
            return row['state'] == 'Finalized'

        for focusing in (True, False):
            with self.subTest(focusing=focusing):
                body = {'revision': workspace['project']['revision']}
                if focusing:
                    body['focus_camera'] = 'cam1'
                run = url + '/capture/' + str(uuid4())
                clock.events.clear()
                for driver in self.drivers.values():
                    driver.events.clear()

                with patch.object(clock, 'status', silent_clock):
                    self.json(self.client.post(run, json=body))
                    self.wait_for(run, lambda row: row['state'] == 'Acquiring')
                    self.json(self.client.post(run + '/stop', json={}))
                    result = self.wait_for(run, finalized)

                self.assertEqual(result['outcome'], 'abort', result)
                self.assertFalse(result['cleanup_required'])
                self.assertFalse(result['review_pending'])
                for camera in result['cameras']:
                    self.assertEqual(camera['received'], 0)
                self.json(self.client.post(run + '/stop', json={}))
                self.assertEqual(clock.events[-2:], [('stop',), ('close',)])
                self.assertEqual(clock.events.count(('stop',)), 1)
                for i, driver in enumerate(self.drivers.values()):
                    if not focusing or i == 1:
                        event = ('close stream', f'cam{i}')
                        self.assertEqual(driver.events.count(event), 1)
                if focusing:
                    self.json(self.client.post(run + '/close', json={}))
                    self.json(self.client.post(run + '/close', json={}))

                run = url + '/capture/' + str(uuid4())
                self.json(self.client.post(run, json=body))
                result = self.wait_for(run, finalized)
                self.assertEqual(result['outcome'], 'success', result)
                if focusing:
                    self.json(self.client.post(run + '/close', json={}))
                else:
                    clock.events.clear()
                    for driver in self.drivers.values():
                        driver.events.clear()
                    self.json(self.client.get(run + '/review'))
                    reply = self.client.get(run + '/review/cam0/1')
                    self.assertEqual(reply.status_code, 200)
                    self.json(self.client.post(
                        run + '/review/save', json={'removed_samples': []},
                    ))
                    self.assertFalse(clock.events)
                    for driver in self.drivers.values():
                        self.assertFalse(driver.events)

    def test_wrong_adapter_in_a_camera_profile_fails_before_programming(self):
        _, workspace = self.project()
        folder = Path(workspace['projectPath'])
        document = project_experiment(folder, {'root': 'projects', 'folder': 'images'})
        document['cameras'][1]['profile']['adapter'] = 'timer'
        file = self.root / 'wrong-adapter.yaml'
        file.write_text(yaml.safe_dump(document), encoding='utf-8')
        clock = self.registry.synchronizer('timer')
        clock.events.clear()

        with (
            patch('opencapture.adapters.registry.app_data_root', return_value=self.state.root),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.lock)),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()) as errors,
        ):
            outcome = main(['run', str(file), '--projects', str(folder)])

        self.assertEqual(outcome, 1)
        self.assertIn("Adapter 'timer' does not implement CameraAdapter", errors.getvalue())
        self.assertFalse(any(event[0] in ('load', 'start') for event in clock.events))
        for driver in self.drivers.values():
            self.assertEqual(driver.events, [])

    def test_a_shared_vendor_driver_requires_unambiguous_device_ids(self):
        _, workspace = self.project(paired=True)
        folder = Path(workspace['projectPath'])
        roots = {'projects': folder}
        doc = project_experiment(folder, {'root': 'projects', 'folder': 'images'})
        first, second = doc['cameras']
        second['profile']['adapter'] = first['profile']['adapter']
        cameras = resolve_experiment(doc, roots).as_dict()['cameras']
        self.assertEqual([row['device_id'] for row in cameras], ['North:123', 'South:123'])

        file = self.root / 'shared-driver.yaml'
        file.write_text(yaml.safe_dump(doc), encoding='utf-8')
        with (
            patch('opencapture.adapters.registry.app_data_root', return_value=self.state.root),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.lock)),
            redirect_stdout(StringIO()) as output,
        ):
            outcome = main(['run', str(file), '--projects', str(folder)])
        self.assertEqual(outcome, 0, output.getvalue())
        self.assertIn(('stream', 'South:123', ('A', 'B')), self.drivers['north'].events)
        self.assertEqual(self.drivers['south'].events, [])

        second['device_id'] = first['device_id']
        with self.assertRaisesRegex(ProjectError, 'physical camera only once'):
            resolve_experiment(doc, roots)
        del second['device_id']
        with self.assertRaisesRegex(ProjectError, 'sharing a serial'):
            resolve_experiment(doc, roots)

    def test_calibration_previews_without_a_timer_and_collects_mixed_groups(self):
        url, workspace = self.project(assign_timer=False)
        cal = url + '/calibration/' + str(uuid4())
        self.json(self.client.post(cal, json={}))
        for i, driver in enumerate(self.drivers.values()):
            reply = self.client.post(cal + f'/preview/cam{i}', json={})
            self.assertEqual(driver.events[-1], ('close session', 300))
            with Image.open(BytesIO(reply.data)) as image:
                self.assertEqual(image.getpixel((0, 0)), driver.marker)
        self.json(self.client.post(cal + '/close', json={}))

        registration = {'deviceId': 'bench-unit-A', 'profileId': 'timer'}
        assignment = {
            **registration, 'laserProfileId': 'light', 'registrations': [registration],
            'outputs': ['diode-1', 'camera-0', 'camera-1'],
            'trigger': 'disabled',
            'gate': 'disabled',
        }
        self.json(self.client.put(
            url + '/synchronizer',
            json=assignment_request(workspace, 'synchronizer', assignment),
        ))
        cal = url + '/calibration/' + str(uuid4())
        self.json(self.client.post(cal, json={'retain': True}))
        exposures = {'North:123': 210, 'South:123': 330}
        self.json(self.client.post(cal + '/settings', json={
            'z': 1.5, 'units': 'mm',
        }))
        clock = self.registry.synchronizer('timer')
        self.assertEqual(clock.events[-1], ('close',))
        for driver in self.drivers.values():
            self.assertEqual(driver.events[-1], ('close session', 300))

        start = {'mode': 'triggered', 'rate': 1}
        self.json(self.client.post(cal + '/start', json=start))
        stopped = self.json(self.client.post(cal + '/stop', json={}))
        self.assertEqual(stopped['state'], 'idle')
        self.assertFalse(stopped['groups'])
        self.assertEqual(stopped['exposures'], exposures)
        self.assertEqual(clock.events[-2:], [('stop',), ('close',)])
        for driver in self.drivers.values():
            self.assertEqual(driver.events[-1], ('close session', 300))

        self.json(self.client.post(cal + '/start', json=start))
        self.json(self.client.post(cal + '/trigger', json={}))
        result = self.wait_for(cal, lambda row: row['groups'] or row['error'])
        self.assertFalse(result['error'], result)
        frames = result['groups'][0]['frames']
        self.assertEqual(len(frames), 2)
        for frame in frames:
            self.assertEqual(frame['exposureUs'], exposures[frame['deviceId']])

        self.json(self.client.post(cal + '/stop', json={}))
        self.json(self.client.post(cal + '/stop', json={}))
        saved = self.json(self.client.post(cal + '/save', json={}))
        group = saved['savedGroups'][0]
        drivers = self.drivers.values()
        for frame, driver in zip(group['frames'], drivers, strict=True):
            file = Path(workspace['projectPath']) / frame['path']
            self.assertEqual(int(iio.imread(file)[0, 0]), driver.marker)

        with patch.object(CameraAdapter, 'open', side_effect=AssertionError):
            frame_url = url + '/calibration/saved/frame/cam1'
            query = {
                'group': 1,
                'path': group['frames'][1]['path'],
                'setId': group['setId'],
            }
            reply = self.client.get(frame_url, query_string=query)
            self.assertEqual(reply.status_code, 200)

        restarted = self.json(self.client.post(cal + '/start', json=start))
        self.assertEqual(restarted['savedGroups'], saved['savedGroups'])
        self.assertTrue(restarted['retain'])
        self.assertEqual(restarted['exposures'], exposures)
        self.json(self.client.post(cal + '/close', json={}))
        for driver in self.drivers.values():
            self.assertEqual(driver.events[-1], ('close session', 300))

    def test_calibration_retries_only_the_failed_camera_session(self):
        url, _ = self.project()
        cal = url + '/calibration/' + str(uuid4())
        self.json(self.client.post(cal, json={}))
        self.addCleanup(self.client.post, cal + '/close', json={})

        start = {'mode': 'triggered', 'rate': 1}
        self.json(self.client.post(cal + '/start', json=start))
        north = self.drivers['north']
        south = self.drivers['south']
        clock = self.registry.synchronizer('timer')
        with patch.object(north, 'close', side_effect=RuntimeError('busy')):
            failed = self.client.post(cal + '/stop', json={})
            self.assertEqual(failed.status_code, 503)
            self.assertIn('busy', failed.get_json()['error'])
            self.assertEqual(self.json(self.client.get(cal))['state'], 'fault')
            self.assertEqual(self.client.post(cal + '/start', json=start).status_code, 409)

        self.assertEqual(south.events[-1], ('close session', 300))
        self.assertEqual(clock.events[-1], ('close',))
        south.events.clear()
        clock.events.clear()
        stopped = self.json(self.client.post(cal + '/stop', json={}))
        self.assertEqual(stopped['state'], 'idle')
        self.assertEqual(north.events[-1], ('close session', 300))
        self.assertFalse(south.events)
        self.assertFalse(clock.events)
        self.json(self.client.post(cal + '/start', json=start))
        self.json(self.client.post(cal + '/stop', json={}))

    def test_failed_stream_retains_only_its_borrowed_camera(self):
        url, _ = self.project()
        cal = url + '/calibration/' + str(uuid4())
        self.json(self.client.post(cal, json={}))
        self.addCleanup(self.client.post, cal + '/close', json={})

        north = self.drivers['north']
        south = self.drivers['south']
        close = PatternStream.close

        def fail_north(stream):
            if stream.slot == 'cam0':
                raise OSError('busy')
            close(stream)

        start = {'mode': 'triggered', 'rate': 1}
        self.json(self.client.post(cal + '/start', json=start))
        north.events.clear()
        south.events.clear()
        with patch.object(PatternStream, 'close', fail_north):
            reply = self.client.post(cal + '/stop', json={})
            self.assertEqual(reply.status_code, 503)
            self.assertIn('busy', reply.get_json()['error'])

        self.assertFalse(north.events)
        self.assertEqual(south.events, [
            ('close stream', 'cam1'),
            ('close session', 300),
        ])
        south.events.clear()
        stopped = self.json(self.client.post(cal + '/stop', json={}))
        self.assertEqual(stopped['state'], 'idle')
        self.assertFalse(south.events)
        self.assertEqual(north.events, [
            ('close stream', 'cam0'),
            ('close session', 300),
        ])

    def test_adapter_import_shims_are_unavailable(self):
        with self.assertRaisesRegex(ProjectError, 'opencapture.basler_adapter'):
            self.install('old-camera', 'from opencapture.basler_adapter import BaslerAdapter')

    def test_abstract_class_registration_and_cleanup_after_partial_open(self):
        with self.assertRaises(TypeError):
            CameraAdapter()
        self.assertTrue(issubclass(self.registry.camera('genicam'), CameraAdapter))
        with self.assertRaisesRegex(ProjectError, 'does not implement CameraAdapter'):
            self.registry.camera('opensync')
        with self.assertRaisesRegex(ProjectError, 'subclass'):
            self.install('invalid', 'camera_adapter = object\n')
        with self.assertRaisesRegex(ProjectError, 'create_stream'):
            self.install('invalid', 'from opencapture.adapters.camera import CameraAdapter as camera_adapter\n')

        class FailingCamera(self.drivers['north']):
            def connect(self, assignment):
                super().connect(assignment)
                raise RuntimeError('Lost connection')

        with self.assertRaisesRegex(RuntimeError, 'Lost connection'):
            with FailingCamera().open({'device_id': 'North:123'}):
                self.fail('A partial connection must not be yielded.')
        self.assertEqual(FailingCamera.events[-1], ('close session', 300))
