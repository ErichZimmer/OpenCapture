import copy
import json
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

import yaml

from opencapture import experiment
from opencapture.experiment import MAX_YAML_BYTES, load_experiment, load_project_plan
from opencapture.store import SAMPLES, read_record
from opencapture.validation import ACQUISITION_DEFAULTS, ProjectError


def experiment_document():
    return {
        'schema_version': 1,
        'name': 'Jet experiment',
        'destination': {'root': 'projects', 'folder': 'runs'},
        'capture': {
            'mode': 'double_exposure_ab',
            'samples': 3,
            'timing': 'free_run',
            'interframe_us': 60,
        },
        'cameras': [
            {
                'alias': 'cam7',
                'serial': '40192001',
                'pixel_format': 'Mono8',
                'exposure_us': 300,
                'trigger_input': 'Line1',
                'trigger_edge': 'rising',
                'profile': {
                    'id': 'camera-ace2',
                    'name': 'a2a1920-160um',
                    'adapter': 'GenICam',
                },
            }
        ],
        'opensync': {
            'device': 'COM7',
            'profile': {
                'id': 'sync-standard',
                'name': 'OpenSync',
                'adapter': 'OpenSync',
                'outputChannels': 8,
                'triggerChannels': 1,
                'gateChannels': 1,
            },
            'laser_profile': {
                'id': 'laser-openlds',
                'name': 'OpenLDS',
                'kind': 'diode',
                'minSeparationUs': 1,
            },
            'outputs': ['diode-1', 'camera-7'] + ['unassigned'] * 6,
            'trigger': ['disabled'],
            'gate': ['disabled'],
        },
    }


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'runs').mkdir()
        self.roots = {'projects': self.root}
        self.path = self.root / 'experiment.yaml'
        self.document = experiment_document()

    def resolve(self):
        self.path.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(self.path, self.roots)

    def test_sample_events_and_counts_on_each_camera_output(self):
        extra = copy.deepcopy(self.document['cameras'][0])
        extra.update(alias='cam0', serial='42')
        self.document['cameras'].append(extra)
        self.document['opensync']['outputs'][5] = 'camera-0'
        cases = (
            ('single_exposure', ['single_exposure'], [0], [1], None),
            ('double_exposure_ab', ['A', 'B'], [0, 60], [1, 1], 60),
            ('autocorrelation', ['autocorrelation'], [0, 60], [1, 1], None),
        )
        for mode, roles, offsets, lights, ab_spacing in cases:
            with self.subTest(mode=mode):
                self.document['capture']['mode'] = mode
                plan = self.resolve().as_dict()
                sequence = plan['sequence']
                events = sequence['events_per_sample']
                self.assertEqual(sequence['frame_roles'], roles)
                self.assertEqual([event['offset_us'] for event in events], offsets)
                light_outputs = [event['illumination_output'] for event in events]
                self.assertEqual(light_outputs, lights)
                self.assertEqual(sequence['programmed_ab_spacing_us'], ab_spacing)
                separation = 60 if len(lights) == 2 else None
                self.assertEqual(
                    sequence['programmed_illumination_separation_us'],
                    separation,
                )

                cameras = plan['cameras']
                outputs = [camera['opensync_output'] for camera in cameras]
                self.assertEqual(outputs, [6, 2])
                for camera in cameras:
                    exposed = [
                        event['frame_role']
                        for event in events
                        if camera['opensync_output'] in event['camera_outputs']
                    ]
                    self.assertEqual(exposed, roles)
                    self.assertEqual(camera['expected_frames'], 3 * len(roles))

    def test_start_policy_is_independent_of_sample_timing(self):
        for timing in ('free_run', 'hardware'):
            trigger = 'rising' if timing == 'hardware' else 'disabled'
            self.document['opensync']['trigger'] = [trigger]
            for start in ('physical', 'software'):
                with self.subTest(timing=timing, start=start):
                    self.document['capture'].update(
                        timing=timing,
                        start=start,
                        on_overtrigger='continue',
                    )
                    capture = self.resolve().as_dict()['capture']
                    self.assertEqual(capture['timing'], timing)
                    self.assertEqual(capture['start'], start)
                    self.assertEqual(capture['on_overtrigger'], 'continue')

    def test_eight_slots_with_individual_pixel_formats_and_inputs(self):
        prototype = self.document['cameras'][0]
        formats = ('Mono8', 'Mono10', 'Mono12', 'Mono16')
        cameras = []
        outputs = ['diode-1']
        for slot in range(8):
            camera = copy.deepcopy(prototype)
            camera.update(
                alias=f'cam{slot}',
                serial=str(100 + slot),
                pixel_format=formats[slot % 4],
                trigger_input='Line3',
                trigger_edge='falling',
            )
            cameras.append(camera)
            outputs.append(f'camera-{slot}')

        self.document['cameras'] = cameras
        self.document['opensync']['profile']['outputChannels'] = 9
        self.document['opensync']['outputs'] = outputs
        plan = self.resolve().as_dict()
        for slot, camera in enumerate(plan['cameras']):
            self.assertEqual(camera['alias'], f'cam{slot}')
            self.assertEqual(camera['expected_frames'], 6)
            self.assertEqual(camera['opensync_output'], slot + 2)
            self.assertEqual(camera['trigger_input'], 'Line3')
            self.assertEqual(camera['pixel_format'], formats[slot % 4])

        cameras.append(copy.deepcopy(prototype))
        with self.assertRaises(ProjectError):
            self.resolve()

    def test_project_snapshots_and_relative_profiles_resolve_identically(self):
        project = read_record(SAMPLES / 'project.json')
        catalog = read_record(SAMPLES / 'opensync.json')
        catalog['devices'][0]['serial'] = 'sync01'
        saved = {
            'cameraDevices': catalog['cameraDevices'][:1],
            'cameraProfiles': catalog['cameraProfiles'][:1],
            'devices': catalog['devices'][:1],
            'profiles': catalog['profiles'][:1],
            'laserProfiles': catalog['laserProfiles'][1:],
        }
        saved['cameraProfiles'][0]['triggerJitterUs'] = 1e-6
        project.update(
            setupVersion=2,
            setupRecords=saved,
            acquisition={
                **ACQUISITION_DEFAULTS,
                'sampleCount': 3,
                'triggerMode': 'triggered',
                'triggerDelayUs': 10,
                'triggerSkips': 1,
            },
        )
        project['cameras'][0]['slot'] = 'cam7'
        project['synchronizer'].update(
            registrations=[{'deviceId': 'sync-main', 'profileId': 'sync-standard'}],
            laserProfileId='laser-openlds',
            outputs=self.document['opensync']['outputs'],
            trigger='falling',
        )
        manifest = self.root / 'project.json'
        manifest.write_text(json.dumps(project), encoding='utf-8')

        self.document['capture'].update(
            timing='hardware',
            start='physical',
            trigger_delay_us=10,
            trigger_skips=1,
        )
        self.document['opensync'].update(device='opensync:sync01', trigger=['falling'])
        profile = self.root / 'camera.json'
        camera = self.document['cameras'][0]
        camera['profile']['triggerJitterUs'] = 1e-6
        contents = json.dumps({'type': 'camera', **camera['profile']})
        profile.write_text(contents, encoding='utf-8')
        camera['profile'] = profile.name

        yaml_plan = self.resolve()
        project_plan = load_project_plan(
            self.root,
            self.roots,
            self.document['destination'],
            start='physical',
        )
        self.assertEqual(project_plan, yaml_plan)
        self.assertEqual(project_plan.as_dict()['capture']['on_overtrigger'], 'stop')

        saved['cameraProfiles'][0]['minExposureUs'] = 9999
        manifest.write_text(json.dumps(project), encoding='utf-8')
        profile.write_text('broken', encoding='utf-8')
        detached = project_plan.as_dict()
        detached['cameras'].clear()
        with self.assertRaises(FrozenInstanceError):
            project_plan.snapshot = ''
        self.assertEqual(project_plan, yaml_plan)
        self.assertEqual(len(project_plan.as_dict()['cameras']), 1)
        with self.assertRaises(ProjectError):
            load_project_plan(self.root, self.roots, self.document['destination'])
        with self.assertRaises(ProjectError):
            self.resolve()

    def test_legacy_project_with_both_flashlamp_oscillators(self):
        for filename in ('project.json', 'opensync.json'):
            (self.root / filename).write_bytes((SAMPLES / filename).read_bytes())
        destination = self.document['destination']
        plan = load_project_plan(self.root, self.roots, destination).as_dict()

        self.assertEqual(plan['cameras'][0]['expected_frames'], 200)
        events = plan['sequence']['events_per_sample']
        self.assertEqual([event['illumination_output'] for event in events], [2, 4])
        self.assertEqual([event['camera_outputs'] for event in events], [[5], [5]])

    def test_profile_file_is_read_once_for_multiple_cameras(self):
        first = self.document['cameras'][0]
        profile = self.root / 'profile.yaml'
        profile.write_text(yaml.safe_dump(first['profile']), encoding='utf-8')
        first['profile'] = profile.name
        self.document['cameras'].append({**first, 'alias': 'cam6', 'serial': '42'})
        self.document['opensync']['outputs'][5] = 'camera-6'

        with patch.object(
            experiment,
            'read_regular_file',
            wraps=experiment.read_regular_file,
        ) as reads:
            self.resolve()

        paths = [call.args[0] for call in reads.call_args_list]
        self.assertEqual(paths, [self.path, profile])

    def test_rejects_unsafe_yaml_before_resolving(self):
        cases = (
            b'capture: {mode: x, mode: y}',
            b'capture: &x [*x]',
            b'capture: *unknown',
            b'x: !!python/object:builtins.list {}',
            b'[]\n---\n{}',
            b'{}' + b' ' * MAX_YAML_BYTES,
            b'[' * 50 + b']' * 50,
            b'[' + b'0,' * 8300 + b'0]',
            b'key: ' + b'x' * 4500,
            b'\xff',
        )
        for content in cases:
            with self.subTest(prefix=content[:30]):
                self.path.write_bytes(content)
                with self.assertRaises(ProjectError):
                    load_experiment(self.path, self.roots)

    def test_rejects_duplicate_keys_and_aliases_in_a_complete_experiment(self):
        document = yaml.safe_dump(self.document)
        duplicate = document.replace('samples: 3', 'samples: 0\n  samples: 3')
        # The anchor must precede the reference even for a permissive loader.
        alias = 'name: &label Jet experiment\n' + document.replace(
            'name: Jet experiment\n',
            '',
        ).replace('name: OpenSync', 'name: *label')
        for contents in (duplicate, alias):
            self.assertIsInstance(yaml.safe_load(contents), dict)
            self.path.write_text(contents, encoding='utf-8')
            with self.assertRaises(ProjectError):
                load_experiment(self.path, self.roots)

    def test_authorized_destination_must_be_existing_and_writable(self):
        destination = self.document['destination']
        for folder in ('../runs', '.', '/tmp', 'C:/data', 'a\\b', '.opencapture', 'missing', 'CON'):
            with self.subTest(folder=folder):
                destination['folder'] = folder
                with self.assertRaises(ProjectError):
                    self.resolve()

        destination['folder'] = 'runs'
        with patch('opencapture.project_folders.os.access', return_value=False):
            with self.assertRaises(ProjectError):
                self.resolve()
        state = self.root / '.opencapture'
        (state / 'runs').mkdir(parents=True)
        with patch.object(Path, 'home', return_value=self.root):
            with self.assertRaises(ProjectError):
                load_experiment(self.path, {'projects': state})

    def test_destination_and_profile_reject_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            link = self.root / 'external'
            if os.name == 'nt':
                import _winapi

                try:
                    _winapi.CreateJunction(outside, str(link))
                except OSError as error:
                    self.skipTest(f'Directory junctions unavailable: {error}')
            else:
                link.symlink_to(outside, target_is_directory=True)

            self.document['destination']['folder'] = 'external'
            with self.assertRaises(ProjectError):
                self.resolve()
            self.document['destination']['folder'] = 'runs'
            self.document['opensync']['profile'] = 'external/sync.yaml'
            with self.assertRaises(ProjectError):
                self.resolve()
