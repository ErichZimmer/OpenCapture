import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml

from tests.fixtures.projects import CATALOG
from opencapture.__main__ import main
from fixtures.assignments import assignment_request
from fixtures.camera_bench import PatternCamera
from opencapture.acquisition.hardware import HardwareDevices
from opencapture.adapters.discovery import DeviceInventory
from opencapture.adapters.opensync import OpenSyncAdapter
from opencapture.adapters.registry import AdapterRegistry
from opencapture.adapters.synchronizer import SynchronizerAdapter
from opencapture.app import create_app
from opencapture.calibration.synchronizer import CalibrationSynchronizer
from opencapture.experiment import project_experiment
from opencapture.projects.store import read_record
from opencapture.user_state import UserState


class SynchronizerContractTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        state = UserState(self.root / '.opencapture')
        self.registry = AdapterRegistry(state)
        source = Path(__file__).parent / 'fixtures' / 'bench_sync.py'
        self.registry.save('bench', 'Bench timer', 1, source)
        self.vendor = self.registry.synchronizer('bench')

        self.enterContext(patch.object(OpenSyncAdapter, 'scan', return_value=([], [])))
        camera = {
            'id': 'gentl-cti:bench:fixture.cti:USB3:21:Basler:21',
            'serial': '21',
            'name': 'Basler acA2500-60um',
            'model': 'acA2500-60um',
            'vendor': 'Basler',
            'port': 'USB',
            'connection': 'USB3',
        }
        camera_module = self.registry.camera('genicam')
        self.enterContext(patch.object(camera_module, 'scan', return_value=([camera], [])))
        self.enterContext(patch.object(camera_module, 'producer_paths', return_value=[]))

        lock = self.root / 'capture.lock'
        self.inventory = DeviceInventory(lock, self.registry)
        app = create_app(
            self.root / 'projects',
            inventory=self.inventory,
            profile_root=state.root / 'profiles',
            user_state=state,
            capture_lock=lock,
        )
        self.client = app.test_client()

    def response(self, reply):
        self.assertLess(reply.status_code, 300, reply.get_data(as_text=True))
        return reply.get_json()

    def create_project(self):
        profiles = self.response(self.client.get('/api/profiles'))
        sync = {
            'name': 'Bench timer', 'adapter': 'bench',
            'outputChannels': 10, 'externalTrigger': True, 'externalGate': False,
        }
        light = {'name': 'Bench diode', 'kind': 'diode', 'minDurationUs': 1}
        camera_profile = {
            'name': 'Bench camera',
            'adapter': 'genicam',
            'triggerInput': 1,
            'triggerTtlWidthUs': 100,
            'bitDepths': ['Mono8'],
            'timingByDepth': {'Mono8': {'minInterframeUs': 10, 'maxFrameRateHz': 100}},
        }
        for category, identifier, data in (
            ('cameraProfiles', 'bench-camera', camera_profile),
            ('profiles', 'bench-timer', sync),
            ('laserProfiles', 'bench-diode', light),
        ):
            profiles = self.response(self.client.put(
                f'/api/profiles/{category}/{identifier}',
                json={'profile': data, 'revision': profiles['revision']},
            ))

        workspace = self.response(self.client.post('/api/projects', json={'name': 'Bench'}))
        url = '/api/projects/' + workspace['project']['id']
        camera = {
            'slot': 'cam0', 'profileId': 'bench-camera',
            'deviceId': 'gentl-cti:bench:fixture.cti:USB3:21:Basler:21',
        }
        registration = {'deviceId': 'bench-unit-A', 'profileId': 'bench-timer'}
        assignment = {
            **registration,
            'laserProfileId': 'bench-diode',
            'outputs': ['diode-1'] + ['unassigned'] * 8 + ['camera-0'],
            'trigger': 'disabled', 'gate': 'disabled',
            'outputLevels': ['LVTTL'] * 9 + ['TTL'],
            'triggerVoltages': [5.0],
            'gateVoltages': [3.3],
            'registrations': [registration],
        }
        acquisition = {
            **workspace['project']['acquisition'],
            'mode': 'single_exposure', 'sampleCount': 2,
            'repetitionFrequencyHz': 5,
        }

        for section, data in (
            ('cameras', [camera]), ('synchronizer', assignment),
            ('acquisition', acquisition),
        ):
            workspace = self.response(self.client.put(
                url + '/' + section,
                json=assignment_request(workspace, section, data),
            ))

        return url, workspace

    def replace_bench_timer(self):
        source = Path(__file__).parent / 'fixtures' / 'bench_sync.py'
        self.registry.install('replacement', source)
        self.enterContext(
            patch.object(self.vendor, 'scan', return_value=([], []))
        )

    def test_first_registration_rejects_a_replacement_adapter(self):
        _, configured = self.create_project()
        assignment = {
            'deviceId': None,
            'registrations': configured['project']['synchronizer']['registrations'],
        }
        workspace = self.response(self.client.post(
            '/api/projects', json={'name': 'New bench'},
        ))
        folder = Path(workspace['projectPath'])
        manifest = folder / 'project.json'
        original = manifest.read_bytes()
        url = '/api/projects/' + workspace['project']['id']
        device, = workspace['opensync']['devices']
        self.assertEqual(device['adapter'], 'bench')

        payload = assignment_request(workspace, 'synchronizer', assignment)
        self.replace_bench_timer()
        for attempt in range(2):
            reply = self.client.put(url + '/synchronizer', json=payload)
            self.assertEqual(reply.status_code, 409, attempt)
            self.assertEqual(manifest.read_bytes(), original)

        reopened = self.response(self.client.post(
            '/api/projects/open', json={'path': str(folder)},
        ))
        self.assertEqual(reopened['project'], workspace['project'])

    def test_registration_edit_uses_the_saved_profile_for_validation(self):
        _, configured = self.create_project()
        registrations = configured['project']['synchronizer']['registrations']
        assignment = {'deviceId': None, 'registrations': registrations}
        workspace = self.response(self.client.post(
            '/api/projects', json={'name': 'Unrouted timers'},
        ))
        url = '/api/projects/' + workspace['project']['id']
        saved = self.response(self.client.put(
            url + '/synchronizer',
            json=assignment_request(workspace, 'synchronizer', assignment),
        ))

        self.response(self.client.put('/api/profiles/profiles/bench-timer', json={
            'revision': saved['profileRevision'],
            'profile': {
                'name': 'OpenSync timer',
                'adapter': 'opensync',
                'outputChannels': 2,
                'externalGate': False,
                'externalTrigger': False,
            },
        }))
        edited = self.response(self.client.put(url + '/synchronizer', json={
            'revision': saved['project']['revision'],
            'synchronizer': assignment,
        }))
        reopened = self.response(self.client.post(
            '/api/projects/open', json={'path': workspace['projectPath']},
        ))
        self.assertEqual(reopened['project'], edited['project'])
        self.assertEqual(
            reopened['project']['setupRecords'], saved['project']['setupRecords'],
        )

    def test_conflicting_synchronizer_allows_offline_routing_edits(self):
        url, workspace = self.create_project()
        self.replace_bench_timer()
        refreshed = self.response(self.client.get(url + '/devices'))
        device, = refreshed['opensync']['devices']
        self.assertFalse(device['connected'])
        self.assertEqual(device['adapter'], 'bench')
        self.assertIn(device['id'], ' '.join(refreshed['inventoryIssues']))

        assignment = workspace['project']['synchronizer']
        assignment['outputs'][0:2] = ['unassigned', 'diode-1']
        saved = self.response(self.client.put(url + '/synchronizer', json={
            'revision': workspace['project']['revision'],
            'synchronizer': assignment,
        }))
        reopened = self.response(self.client.post(
            '/api/projects/open', json={'path': workspace['projectPath']},
        ))
        self.assertEqual(reopened['project'], saved['project'])
        self.assertEqual(reopened['project']['synchronizer'], assignment)
        self.assertEqual(
            reopened['project']['setupRecords']['devices'],
            workspace['project']['setupRecords']['devices'],
        )

    def test_import_discover_register_and_send(self):
        self.enterContext(patch(
            'opencapture.acquisition.hardware.selected_camera',
            return_value=PatternCamera,
        ))
        inventory = self.inventory.snapshot(refresh=True)
        self.assertEqual(inventory['issues'], [])
        self.assertEqual(inventory['devices'][0]['adapter'], 'bench')
        self.assertEqual(self.vendor.events, [])

        url, workspace = self.create_project()
        body = {'revision': workspace['project']['revision']}
        apply = url + '/capture/apply'
        result = self.response(self.client.post(apply, json=body))
        self.assertTrue(result['ready'], result)
        self.assertEqual(result['commands'], [
            {'command': 'write timing', 'raw': ['accepted']},
        ])

        folder = Path(workspace['projectPath'])
        timing = json.loads((folder / 'synchronizer-timing.json').read_bytes())
        self.assertEqual(timing['device'], 'bench-unit-A')
        self.assertEqual(timing['clock_params']['period'], 0.2)
        self.assertFalse(timing['clock_params']['state'])
        self.assertEqual(timing['clock_params']['bcounter'], 2)
        self.assertEqual(len(timing['pulse_params']['channel_10']['data']), 2)
        self.assertEqual(timing['pulse_params']['channel_10']['output_level'], 'TTL')
        self.assertEqual(timing['clock_params']['trigger_voltages'], [5.0])
        self.assertNotIn('gate_voltages', timing['clock_params'])
        self.assertEqual(self.vendor.events, [
            ('connect', 'bench-unit-A'),
            ('load', timing['clock_params'], timing['pulse_params']),
            ('close',),
        ])

        self.vendor.rejected = True
        result = self.response(self.client.post(apply, json=body))
        self.assertFalse(result['ready'])
        self.assertIn('refused', result['error'])
        self.assertEqual(result['commands'][0]['raw'], ['refused'])
        self.assertEqual(self.vendor.events[-1], ('close',))
        self.assertEqual(self.response(self.client.get(url + '/capture/current')), {})

    def test_requested_timing_matches_load_without_device_access(self):
        self.enterContext(patch(
            'opencapture.acquisition.hardware.selected_camera',
            return_value=PatternCamera,
        ))
        url, workspace = self.create_project()
        folder = Path(workspace['projectPath'])
        manifest = folder / 'project.json'
        project = json.loads(manifest.read_bytes())
        library = self.response(self.client.get('/api/profiles'))
        self.response(self.client.put(
            '/api/profiles/cameraProfiles/bench-camera',
            json={
                'revision': library['revision'],
                'profile': {
                    'name': 'Bench camera',
                    'adapter': 'genicam',
                    'triggerInput': 1,
                    'triggerDelayUs': 2.25,
                    'triggerTtlWidthUs': 75.5,
                    'bitDepths': ['Mono8'],
                    'timingByDepth': {'Mono8': {'minInterframeUs': 10, 'maxFrameRateHz': 100}},
                },
            },
        ))

        for external in (False, True):
            with self.subTest(external=external):
                if external:
                    project['synchronizer']['trigger'] = 'falling'
                    project['acquisition'].update(
                        triggerMode='triggered',
                        triggerDelayUs=12,
                        repetitionFrequencyHz=None,
                        triggerSkips=2,
                        warmUpTriggers=3,
                    )
                    manifest.write_text(json.dumps(project), encoding='utf-8')

                images = folder / 'images'
                if images.exists():
                    images.rmdir()
                stale = folder / 'synchronizer-timing.json'
                stale.write_bytes(b'stale')
                original = manifest.read_bytes()
                self.vendor.events.clear()
                with patch.object(self.inventory, 'snapshot') as discover:
                    reply = self.client.get(url + '/capture/timing')
                timing = self.response(reply)
                discover.assert_not_called()
                self.assertEqual(self.vendor.events, [])
                self.assertFalse(images.exists())
                self.assertEqual(manifest.read_bytes(), original)
                self.assertEqual(stale.read_bytes(), b'stale')

                clock = timing['clock_params']
                pulses = timing['pulse_params']
                self.assertEqual(len(timing['outputs']), 10)
                self.assertEqual(timing['outputs'][9], 'camera-0')
                self.assertFalse(pulses['channel_2']['state'])
                self.assertEqual(pulses['channel_2']['data'], [])
                offset = 12 if external else 0
                self.assertEqual(pulses['channel_10']['data'], [
                    offset / 1e6,
                    (offset + 75.5) / 1e6,
                ])
                self.assertEqual(pulses['channel_1']['data'], [
                    (offset + 2.25) / 1e6,
                    (offset + 3.25) / 1e6,
                ])
                if external:
                    self.assertEqual(clock['trigger_edge'], 'FALL')
                    self.assertEqual(timing['warm_up_triggers'], 3)
                    self.assertEqual(timing['trigger_skips'], 2)

                result = self.response(self.client.post(
                    url + '/capture/apply',
                    json={'revision': project['revision']},
                ))
                self.assertTrue(result['ready'], result)
                self.assertIn(('load', clock, pulses), self.vendor.events)

    def test_flashlamp_timing_matches_loaded_edges(self):
        self.enterContext(patch(
            'opencapture.acquisition.hardware.selected_camera',
            return_value=PatternCamera,
        ))
        url, workspace = self.create_project()
        laser = read_record(CATALOG)['laserProfiles'][0]
        identifier = laser.pop('id')
        laser['oscillators'][1].update(
            lowPowerDelayUs=350.4,
            fullPowerDelayUs=152.4,
        )
        self.response(self.client.put(
            '/api/profiles/laserProfiles/' + identifier,
            json={'profile': laser, 'revision': workspace['profileRevision']},
        ))

        project = workspace['project']
        sync = project['synchronizer']
        sync.update(laserProfileId=identifier, trigger='rising')
        sync['outputs'][:4] = [
            'flashlamp-1', 'q-switch-1', 'flashlamp-2', 'q-switch-2',
        ]
        project['acquisition'].update(
            mode='autocorrelation',
            interframeUs=60,
            pulseEnergyPercent=5,
            triggerMode='triggered',
            triggerDelayUs=1014.5,
            repetitionFrequencyHz=None,
        )
        for section in ('synchronizer', 'acquisition'):
            workspace = self.response(self.client.put(
                url + '/' + section,
                json={
                    section: project[section],
                    'revision': workspace['project']['revision'],
                },
            ))

        timing = self.response(self.client.get(url + '/capture/timing'))
        pulses = timing['pulse_params']
        # At 5%, 339.25 rounds to 339 µs and 340.5 rounds to 341 µs.
        self.assertEqual(pulses['channel_1']['data'], [675.5e-6, 705.5e-6])
        self.assertEqual(pulses['channel_2']['data'], [1014.5e-6, 1044.5e-6])
        self.assertEqual(pulses['channel_3']['data'], [733.5e-6, 763.5e-6])
        self.assertEqual(pulses['channel_4']['data'], [1074.5e-6, 1104.5e-6])

        result = self.response(self.client.post(
            url + '/capture/apply',
            json={'revision': timing['revision']},
        ))
        self.assertTrue(result['ready'], result)
        loaded = ('load', timing['clock_params'], pulses)
        self.assertIn(loaded, self.vendor.events)

    def test_calibration_uses_the_registered_adapter(self):
        _, workspace = self.create_project()
        wiring = {
            'pulseWidthUs': 2, 'outputLevel': 'LVTTL',
            'cameras': {'21': {'output': 10}},
        }
        session = CalibrationSynchronizer(wiring, workspace['opensync'], self.registry)
        self.addCleanup(session.close)
        session.open(workspace['project']['synchronizer'])
        self.assertTrue(session.supports_trigger)
        session.prepare_camera_triggers([{'serial': '21', 'slot': 'cam0'}], 'triggered', 1)
        session.start()
        session.trigger()
        session.stop_and_verify()
        session.close()

        self.assertEqual([e[0] for e in self.vendor.events], [
            'connect', 'load', 'arm', 'start', 'trigger', 'stop', 'close',
        ])
        _, clock, pulses = self.vendor.events[1]
        self.assertEqual(clock['trigger_mode'], 'TRIG')
        self.assertEqual(pulses['channel_10']['data'], [0, 0.000002])

    def test_capture_sharpness_and_cli_use_the_assigned_vendor(self):
        url, workspace = self.create_project()
        self.vendor.rejected = True
        revision = workspace['project']['revision']

        for options in ({}, {'focus_camera': 'cam0'}):
            run = url + '/capture/' + str(uuid4())
            reply = self.response(self.client.post(
                run, json={'revision': revision, **options},
            ))
            deadline = time.monotonic() + 15
            while reply['state'] != 'Finalized' and time.monotonic() < deadline:
                time.sleep(0.05)
                reply = self.response(self.client.get(run))

            self.assertEqual(reply['outcome'], 'failure', reply)
            self.assertIn('Bench timer refused timing', ' '.join(reply['faults']))
            self.assertFalse(reply['cleanup_required'])
            if options:
                cleanup = self.client.post(run + '/close', json={})
                self.assertLess(cleanup.status_code, 300, cleanup.data)

        folder = Path(workspace['projectPath'])
        document = project_experiment(folder, {'root': 'projects', 'folder': 'images'})
        experiment = self.root / 'bench.yaml'
        experiment.write_text(yaml.safe_dump(document), encoding='utf-8')

        with (
            patch('opencapture.adapters.registry.app_data_root', return_value=self.root / '.opencapture'),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'capture.lock')),
            redirect_stdout(StringIO()),
        ):
            outcome = main(['run', str(experiment), '--projects', str(folder)])

        self.assertEqual(outcome, 1)
        loads = [event for event in self.vendor.events if event[0] == 'load']
        self.assertEqual(len(loads), 3)
        self.assertEqual(loads[0], loads[2])
        for _, clock, pulses in loads:
            self.assertEqual(pulses['channel_10']['data'], [0, 100e-6])
        self.assertEqual(loads[1][1]['bcounter'], 60)

    def test_repeated_stop_and_close_do_not_repeat_vendor_commands(self):
        devices = HardwareDevices('bench-unit-A', adapter_class=self.vendor)
        self.addCleanup(devices.close)
        devices.arm_sequence()
        devices.start()

        self.assertEqual(devices.stop(), 'IDLE')
        self.assertEqual(devices.stop(), 'IDLE')
        devices.disarm_sequence()
        self.assertEqual(devices.close(), 'IDLE')
        self.assertEqual(devices.close(), 'IDLE')
        self.assertEqual(devices.stop(), 'IDLE')
        self.assertEqual(self.vendor.events.count(('stop',)), 1)
        self.assertEqual(self.vendor.events.count(('close',)), 1)

    def test_abstract_interface_and_cleanup_after_an_exception(self):
        with self.assertRaises(TypeError):
            SynchronizerAdapter()

        self.assertTrue(issubclass(OpenSyncAdapter, SynchronizerAdapter))
        self.assertIs(self.registry.synchronizer('opensync'), OpenSyncAdapter)
        self.assertRaisesRegex(ValueError, 'does not implement', self.registry.synchronizer, 'genicam')

        with self.assertRaisesRegex(RuntimeError, 'capture cancelled'):
            with self.vendor().open('bench-unit-A'):
                raise RuntimeError('capture cancelled')

        self.assertEqual(self.vendor.events, [('connect', 'bench-unit-A'), ('close',)])
