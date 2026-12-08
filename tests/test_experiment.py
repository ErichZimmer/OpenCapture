import copy
import json
import math
import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import mock_open, patch

import yaml

from opencapture import experiment
from opencapture.adapters.opensync import pulse_settings
from opencapture.app import create_app
from opencapture.experiment import MAX_YAML_BYTES, load_experiment, load_project_plan
from opencapture.projects import folders as project_folders
from opencapture.projects.folders import capture_destination
from opencapture.projects.store import MAX_RECORD_BYTES, SAMPLES, read_record
from opencapture.validation import ACQUISITION_DEFAULTS, ProjectError


@contextmanager
def redirected_app_data(home, target):
    state_link = home / '.opencapture'
    resolve = Path.resolve

    def resolve_path(path, strict=False):
        if path == state_link:
            return resolve(target, strict=strict)
        return resolve(path, strict=strict)

    with (
        patch.object(Path, 'home', return_value=home),
        patch.object(Path, 'resolve', resolve_path),
    ):
        yield


def experiment_document():
    return {
        'schema_version': 1,
        'name': 'Jet experiment',
        'destination': {'root': 'projects', 'folder': 'runs'},
        'capture': {
            'mode': 'double_exposure_ab',
            'samples': 3,
            'timing': 'free_run',
            'interframe_us': 400,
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
                    'id': 'camera-a2a1920-160umbas',
                    'name': 'a2A1920-160umBAS',
                    'adapter': 'GenICam',
                    'triggerDelayUs': 0,
                    'minInterframeUs': 100,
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
                'externalTrigger': True,
                'externalGate': True,
            },
            'laser_profile': {
                'id': 'test-diode',
                'name': 'Test diode',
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

    def test_input_capabilities_select_effective_clock_and_output_gating(self):
        sync = self.document['opensync']
        sync.update(
            trigger=['falling'],
            trigger_voltages=[5],
            gate=['active-low'],
            gate_voltages=[3.3],
            gated=[False, True] + [None] * 6,
        )
        for trigger in (False, True):
            for gate in (False, True):
                with self.subTest(trigger=trigger, gate=gate):
                    sync['profile'].update(
                        externalTrigger=trigger,
                        externalGate=gate,
                    )
                    self.document['capture']['timing'] = 'hardware'
                    if not trigger:
                        with self.assertRaisesRegex(ProjectError, 'external trigger'):
                            self.resolve()
                        self.document['capture']['timing'] = 'free_run'

                    plan = self.resolve().as_dict()
                    clock = plan['sequence']['clock_params']
                    pulses = plan['sequence']['pulse_params']
                    self.assertEqual(clock['trigger_mode'], 'TRIG' if trigger else 'DIS')
                    self.assertEqual(clock.get('trigger_voltages'), [5] if trigger else None)
                    self.assertEqual(clock.get('gate_voltages'), [3.3] if gate else None)
                    self.assertEqual(clock['gate_mode'], 'CHAN' if gate else 'DIS')
                    self.assertEqual(plan['opensync']['gate'], ['active-low'] if gate else [])
                    if trigger:
                        self.assertEqual(clock['trigger_edge'], 'FALL')
                    if gate:
                        self.assertEqual(clock['gate_level'], 'LOW')
                        self.assertEqual(pulses['channel_1']['gate_mode'], 'DIS')
                        self.assertEqual(pulses['channel_2']['gate_mode'], 'OUTP')
                    else:
                        self.assertNotIn('gate_mode', pulses['channel_2'])

    def test_yaml_exposure_limits_follow_each_camera_profile(self):
        capture = self.document['capture']
        capture.update(mode='single_exposure', repetition_frequency_hz=0.05)
        camera = self.document['cameras'][0]
        profiles = read_record(SAMPLES / 'opensync.json')['cameraProfiles']
        for profile in profiles:
            camera['profile'] = profile
            maximum = profile['maxExposureUs']
            accepted = [100, 1_000_000]
            if maximum > 1_000_000:
                accepted.extend([1_000_001, maximum])
            for value in accepted:
                with self.subTest(model=profile['name'], exposure=value):
                    camera['exposure_us'] = value
                    saved = self.resolve().as_dict()['cameras'][0]
                    self.assertEqual(saved['exposure_us'], value)

            camera['exposure_us'] = 99
            with self.assertRaisesRegex(ProjectError, 'cam7.*minimum.*100'):
                self.resolve()
            camera['exposure_us'] = maximum + 1
            error = f'cam7.*maximum.*{maximum}'
            with self.assertRaisesRegex(ProjectError, error):
                self.resolve()

        camera['profile']['maxExposureUs'] = None
        camera['exposure_us'] = 12_000_000
        saved = self.resolve().as_dict()['cameras'][0]
        self.assertEqual(saved['exposure_us'], 12_000_000)

        capture['repetition_frequency_hz'] = 1
        with self.assertRaisesRegex(ProjectError, 'sample period'):
            self.resolve()

    def test_yaml_omitted_interframe_time_follows_capture_mode(self):
        camera = self.document['cameras'][0]
        profiles = read_record(SAMPLES / 'opensync.json')['cameraProfiles']
        camera['profile'] = profiles[0]
        camera['exposure_us'] = 100
        capture = self.document['capture']
        del capture['interframe_us']

        for mode, spacing, edges in (
            ('autocorrelation', 60, [17, 18, 77, 78]),
            ('double_exposure_ab', 100, [99, 100, 199, 200]),
        ):
            with self.subTest(mode=mode):
                capture['mode'] = mode
                plan = self.resolve().as_dict()
                self.assertEqual(plan['capture']['interframe_us'], spacing)
                diode = plan['sequence']['pulse_params']['channel_1']
                self.assertEqual(diode['data'], [t / 1e6 for t in edges])

    def test_sample_events_and_counts_on_each_camera_output(self):
        extra = copy.deepcopy(self.document['cameras'][0])
        extra.update(alias='cam0', serial='42')
        self.document['cameras'].append(extra)
        self.document['opensync']['outputs'][5] = 'camera-0'
        cases = (
            ('single_exposure', None, ['single_exposure'], [0], [1], None),
            (
                'double_exposure_ab',
                400,
                ['A', 'B'],
                [0, 149.5, 400, 549.5],
                [None, 1, None, 1],
                400,
            ),
            ('autocorrelation', 60, ['autocorrelation'], [0, 60], [1, 1], None),
        )
        for mode, separation, roles, offsets, lights, ab_spacing in cases:
            with self.subTest(mode=mode):
                self.document['capture'].update(
                    mode=mode,
                    interframe_us=separation,
                )
                plan = self.resolve().as_dict()
                sequence = plan['sequence']
                events = sequence['events_per_sample']
                self.assertEqual(sequence['frame_roles'], roles)
                self.assertEqual([event['offset_us'] for event in events], offsets)
                light_outputs = [event['illumination_output'] for event in events]
                self.assertEqual(light_outputs, lights)
                self.assertEqual(sequence['programmed_ab_spacing_us'], ab_spacing)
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

    def test_b_requires_completed_exposure_and_camera_recovery(self):
        camera = self.document['cameras'][0]
        self.document['capture']['interframe_us'] = 60
        with self.assertRaises(ProjectError):
            self.resolve()

        camera['profile']['blindTimeUs'] = 101
        self.document['capture']['interframe_us'] = 325
        with self.assertRaisesRegex(ProjectError, 'recovery'):
            self.resolve()

        camera['profile']['blindTimeUs'] = 100
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 6)

    def test_repeated_pairs_require_recovery_and_sustained_frame_rate(self):
        capture = self.document['capture']
        camera = self.document['cameras'][0]
        capture.update(samples=2, repetition_frequency_hz=1250)

        for spacing in (101, 400):
            capture['interframe_us'] = spacing
            for field, limit, diagnostic in (
                ('blindTimeUs', 101, 'recovery'),
                ('minInterframeUs', 101, 'shutter gap|recovery'),
                ('maxFrameRateHz', 2499, 'frame rate'),
            ):
                with (
                    self.subTest(spacing=spacing, limit=field),
                    patch.dict(camera['profile'], {field: limit}),
                    self.assertRaisesRegex(ProjectError, diagnostic),
                ):
                    self.resolve()

            with patch.dict(camera['profile'], {'blindTimeUs': 100}):
                plan = self.resolve().as_dict()
                self.assertEqual(plan['cameras'][0]['expected_frames'], 4)

    def test_external_period_bounds_recovery_between_samples(self):
        self.document['capture'].update(
            timing='hardware',
            samples=2,
            interframe_us=150_000,
            trigger_delay_us=10_000,
        )
        sync = self.document['opensync']
        sync['trigger'] = ['rising']
        sync['laser_profile']['minFrequencyHz'] = 4

        camera = self.document['cameras'][0]
        camera['profile'].update(triggerDelayUs=25_000, minInterframeUs=25_000)
        camera['exposure_us'] = 100_001
        with self.assertRaisesRegex(ProjectError, 'sample period'):
            self.resolve()

        camera['exposure_us'] = 100_000
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 4)

    def test_repeated_exposures_accept_the_camera_frame_rate_limit(self):
        capture = self.document['capture']
        capture.update(mode='single_exposure', samples=2)
        profile = self.document['cameras'][0]['profile']

        for limit in (29, 55, 29.97):
            with self.subTest(limit=limit):
                profile['maxFrameRateHz'] = limit
                capture['repetition_frequency_hz'] = limit
                plan = self.resolve().as_dict()
                self.assertEqual(plan['cameras'][0]['expected_frames'], 2)

                capture['repetition_frequency_hz'] = math.nextafter(
                    limit,
                    math.inf,
                )
                with self.assertRaisesRegex(ProjectError, 'Camera frame rate'):
                    self.resolve()

    def test_hardware_timing_requires_a_feasible_sample_rate(self):
        capture = self.document['capture']
        capture.update(mode='single_exposure', timing='hardware', samples=2)
        self.document['opensync']['trigger'] = ['rising']
        laser = self.document['opensync']['laser_profile']
        laser['minFrequencyHz'] = 20
        camera = self.document['cameras'][0]['profile']
        camera['maxFrameRateHz'] = 10

        with self.assertRaises(ProjectError):
            self.resolve()

        capture['samples'] = 1
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 1)

        capture['samples'] = 2
        camera['maxFrameRateHz'] = 20
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 2)
        self.assertIsNone(plan['capture']['repetition_frequency_hz'])

        laser['minFrequencyHz'] = None
        rate_limits = ((camera, 'maxFrameRateHz'), (laser, 'maxFrequencyHz'))
        for profile, field in rate_limits:
            with (
                self.subTest(field=field),
                patch.dict(profile, {field: 0}),
                self.assertRaises(ProjectError),
            ):
                self.resolve()

    def test_hardware_cadence_accounts_for_b_to_next_a(self):
        capture = self.document['capture']
        capture.update(timing='hardware', interframe_us=600, samples=2)
        self.document['opensync']['trigger'] = ['falling']
        laser = self.document['opensync']['laser_profile']
        laser['minFrequencyHz'] = 1000
        camera = self.document['cameras'][0]['profile']
        camera['minInterframeUs'] = 201

        with self.assertRaises(ProjectError):
            self.resolve()

        camera['minInterframeUs'] = 200
        plan = self.resolve().as_dict()
        self.assertEqual(plan['sequence']['frame_roles'], ['A', 'B'])
        self.assertEqual(plan['cameras'][0]['expected_frames'], 4)

    def test_one_pair_is_independent_of_sustained_frame_rate(self):
        capture = self.document['capture']
        capture.update(
            samples=1,
            repetition_frequency_hz=1000,
            interframe_us=200,
        )
        camera = self.document['cameras'][0]
        camera['exposure_us'] = 100
        camera['profile']['maxFrameRateHz'] = 1500

        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 2)

        capture['samples'] = 2
        with self.assertRaisesRegex(ProjectError, 'Camera frame rate'):
            self.resolve()

        camera['profile']['maxFrameRateHz'] = 2000
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 4)

    def test_camera_and_light_limits_apply_across_repeated_samples(self):
        capture = self.document['capture']
        capture.update(repetition_frequency_hz=1000, interframe_us=850)
        camera = self.document['cameras'][0]
        camera['exposure_us'] = 400
        laser = self.document['opensync']['laser_profile']

        for profile, field in (
            (camera['profile'], 'minInterframeUs'),
            (laser, 'minSeparationUs'),
        ):
            with self.subTest(field=field):
                profile[field] = 200
                capture['samples'] = 1
                self.assertEqual(self.resolve().as_dict()['cameras'][0]['expected_frames'], 2)

                capture['samples'] = 2
                with self.assertRaises(ProjectError):
                    self.resolve()
                profile[field] = 100
                self.assertEqual(self.resolve().as_dict()['cameras'][0]['expected_frames'], 4)

    def test_autocorrelation_requires_two_complete_distinct_light_pulses(self):
        capture = self.document['capture']
        capture.update(mode='autocorrelation', interframe_us=60)
        laser = self.document['opensync']['laser_profile']
        for duration in (60, 80):
            with self.subTest(duration=duration):
                laser['minDurationUs'] = duration
                with self.assertRaises(ProjectError):
                    self.resolve()

        laser['minDurationUs'] = 20
        capture['interframe_us'] = 281
        with self.assertRaises(ProjectError):
            self.resolve()

        capture['interframe_us'] = 280
        events = self.resolve().as_dict()['sequence']['events_per_sample']
        self.assertEqual([event['illumination_duration_us'] for event in events], [20, 20])

    def test_light_is_scheduled_inside_the_common_exposure_window(self):
        self.document['capture'].update(mode='autocorrelation', interframe_us=60)
        first = self.document['cameras'][0]
        first['profile'].update(triggerDelayUs=100, triggerJitterUs=5)
        second = copy.deepcopy(first)
        second.update(alias='cam1', serial='42')
        second['profile']['triggerDelayUs'] = 10
        self.document['cameras'].append(second)
        self.document['opensync']['outputs'][3] = 'camera-1'

        plan = self.resolve().as_dict()
        events = plan['sequence']['events_per_sample']
        self.assertEqual([event['offset_us'] for event in events], [0, 105, 165])
        self.assertEqual([event['illumination_output'] for event in events], [None, 1, 1])
        self.assertEqual([event['camera_outputs'] for event in events], [[4, 2], [], []])
        self.assertEqual([row['expected_frames'] for row in plan['cameras']], [3, 3])

        second['exposure_us'] = 150
        with self.assertRaises(ProjectError):
            self.resolve()

    def test_programmed_illumination_fits_inside_the_shutter(self):
        capture = self.document['capture']
        camera = self.document['cameras'][0]
        capture.update(samples=1, mode='single_exposure')
        camera['profile']['triggerDelayUs'] = 20_000

        events = self.resolve().as_dict()['sequence']['events_per_sample']
        (pulse,) = [event for event in events if event['illumination_output']]
        start = Fraction(str(pulse['offset_us']))
        self.assertGreaterEqual(start, 20_000)
        end = start + pulse['illumination_duration_us']
        self.assertLessEqual(end, 20_300)

        self.document['opensync']['laser_profile']['minDurationUs'] = 5
        camera['exposure_us'] = 4
        with self.assertRaisesRegex(ProjectError, 'fit in every camera exposure'):
            self.resolve()

        capture.update(mode='autocorrelation', interframe_us=100_000)
        camera['profile']['triggerDelayUs'] = 0
        camera['exposure_us'] = 100_000
        with self.assertRaisesRegex(ProjectError, 'fit in every camera exposure'):
            self.resolve()

        camera['exposure_us'] = 100_012
        events = self.resolve().as_dict()['sequence']['events_per_sample']
        second = events[-1]
        self.assertEqual(second['offset_us'], 100_000)
        end = second['offset_us'] + second['illumination_duration_us']
        self.assertLessEqual(end, camera['exposure_us'])

    def test_hardware_timing_preserves_both_programmed_pulse_offsets(self):
        self.document['capture'].update(
            mode='autocorrelation',
            timing='hardware',
            interframe_us=60,
        )
        self.document['opensync']['trigger'] = ['rising']
        profile = self.document['cameras'][0]['profile']

        for delay in (100.25, 100.2, 100.3, 250.1):
            with self.subTest(delay=delay):
                profile['triggerDelayUs'] = delay
                plan = self.resolve().as_dict()
                pulses = [
                    event['offset_us']
                    for event in plan['sequence']['events_per_sample']
                    if event['illumination_output'] is not None
                ]
                self.assertEqual(pulses, [delay, delay + 60])

        for delay, jitter in ((1e17, 10.25), (1e18, 80.25)):
            with self.subTest(delay=delay):
                profile.update(triggerDelayUs=delay, triggerJitterUs=jitter)
                sequence = self.resolve().as_dict()['sequence']
                first = int(delay) + math.ceil(jitter)
                pulses = [
                    event['offset_us']
                    for event in sequence['events_per_sample']
                    if event['illumination_output']
                ]
                self.assertEqual(pulses, [first, first + 60])

        profile.update(triggerDelayUs=1e18, triggerJitterUs=0)
        events = self.resolve().as_dict()['sequence']['events_per_sample']
        offsets = [
            event['offset_us']
            for event in events
            if event['illumination_output'] is not None
        ]
        self.assertEqual(offsets, [10**18, 10**18 + 60])

    def test_serialized_pulse_stays_inside_the_guaranteed_exposure(self):
        self.document['capture'].update(
            mode='single_exposure',
            timing='hardware',
        )
        self.document['opensync']['trigger'] = ['rising']
        camera = self.document['cameras'][0]
        camera['exposure_us'] = 3
        profile = camera['profile']

        for delay in (2**53, 1e16):
            with self.subTest(delay=delay):
                profile.update(triggerDelayUs=delay, triggerJitterUs=1.0)
                plan = self.resolve().as_dict()
                pulse = plan['sequence']['events_per_sample'][-1]
                self.assertIsInstance(pulse['offset_us'], int)
                self.assertEqual(pulse['offset_us'], int(delay) + 1)

        profile.update(triggerDelayUs=2**53, triggerJitterUs=0.25)
        pulse = self.resolve().as_dict()['sequence']['events_per_sample'][-1]
        self.assertEqual(pulse['offset_us'], 2**53 + 1)

        # Only a fractional start fits, above the fractional precision of
        # a JSON float at this magnitude.
        for jitter, exposure in ((0.5, 2), (1.5, 4)):
            with self.subTest(jitter=jitter), self.assertRaises(ProjectError):
                profile.update(triggerDelayUs=2**53, triggerJitterUs=jitter)
                camera['exposure_us'] = exposure
                self.resolve()

    def test_exact_whole_profile_limits_and_offsets_in_both_resolvers(self):
        profile = self.document['cameras'][0]['profile']
        self.document['capture'].update(
            mode='autocorrelation',
            timing='hardware',
            interframe_us=60,
        )
        self.document['opensync']['trigger'] = ['rising']

        catalog = self.root / 'opensync.json'
        catalog.write_bytes((SAMPLES / catalog.name).read_bytes())
        project = read_record(SAMPLES / 'project.json')
        self.document['image_layout'] = project['imageLayout']
        project.update(
            setupVersion=2,
            setupRecords={
                'cameraProfiles': [profile],
                'laserProfiles': [self.document['opensync']['laser_profile']],
            },
            acquisition={
                **ACQUISITION_DEFAULTS,
                'mode': 'autocorrelation',
                'interframeUs': 60,
                'triggerMode': 'triggered',
                'sampleCount': 3,
            },
        )
        project['cameras'][0]['slot'] = 'cam7'
        project['synchronizer'].update(
            trigger='rising',
            laserProfileId='test-diode',
            outputs=self.document['opensync']['outputs'],
        )

        manifest = self.root / 'project.json'
        destination = self.document['destination']
        for whole in (2**60, 1_000_000_000_000_000_128):
            plans = set()
            for setting in (whole, float(whole)):
                with self.subTest(whole=whole, spelling=type(setting)):
                    profile.update(
                        maxExposureUs=setting,
                        triggerDelayUs=setting,
                    )
                    manifest.write_text(json.dumps(project), encoding='utf-8')

                    saved = load_project_plan(
                        self.root,
                        self.roots,
                        destination,
                    )
                    yaml_plan = self.resolve()
                    self.assertEqual(saved, yaml_plan)
                    plans.add(yaml_plan)

                    snapshot = yaml_plan.as_dict()
                    limit = snapshot['cameras'][0]['profile']['maxExposureUs']
                    self.assertIs(type(limit), int)
                    self.assertEqual(limit, whole)

                    events = snapshot['sequence']['events_per_sample']
                    offsets = [
                        event['offset_us']
                        for event in events
                        if event['illumination_output'] is not None
                    ]
                    self.assertEqual(offsets, [whole, whole + 60])

            self.assertEqual(len(plans), 1)

    def test_aligned_autocorrelation_pulses_with_a_fractional_opening(self):
        capture = self.document['capture']
        capture.update(mode='autocorrelation', interframe_us=60)
        camera = self.document['cameras'][0]
        delay = 0.3333333333333333
        camera['profile']['triggerDelayUs'] = delay

        events = self.resolve().as_dict()['sequence']['events_per_sample']
        pulses = [event for event in events if event['illumination_output']]
        durations = [pulse['illumination_duration_us'] for pulse in pulses]
        self.assertEqual([pulse['offset_us'] for pulse in pulses], [1, 61])
        self.assertEqual(durations, [1, 1])

        # This window admits fractional starts only.
        camera['exposure_us'] = 61
        self.document['opensync']['laser_profile']['minDurationUs'] = 0.99
        events = self.resolve().as_dict()['sequence']['events_per_sample']
        first, second = [
            Fraction(str(event['offset_us']))
            for event in events
            if event['illumination_output']
        ]
        opening = Fraction(str(delay))
        self.assertGreaterEqual(first, opening)
        self.assertEqual(second - first, 60)
        self.assertLessEqual(second + Fraction('0.99'), opening + 61)

        self.document['opensync']['laser_profile']['minDurationUs'] = 1
        with self.assertRaises(ProjectError):
            self.resolve()

    def test_fractional_delay_at_the_shutter_close_boundary(self):
        self.document['capture'].update(mode='autocorrelation', interframe_us=60)
        camera = self.document['cameras'][0]
        camera['profile']['triggerDelayUs'] = 100.2
        camera['exposure_us'] = 61

        plan = self.resolve().as_dict()
        last_pulse = plan['sequence']['events_per_sample'][-1]
        self.assertEqual(last_pulse['offset_us'], 160.2)
        self.assertEqual(last_pulse['illumination_duration_us'], 1)

        laser = self.document['opensync']['laser_profile']
        laser['minDurationUs'] = 1.000000000000001
        with self.assertRaises(ProjectError):
            self.resolve()

    def test_each_active_flashlamp_needs_a_distinct_pulse_per_sample(self):
        opensync = self.document['opensync']
        laser = read_record(SAMPLES / 'opensync.json')['laserProfiles'][0]
        opensync['laser_profile'] = laser
        opensync['outputs'] = [
            'flashlamp-1',
            'q-switch-1',
            'flashlamp-2',
            'q-switch-2',
            'camera-7',
        ] + ['unassigned'] * 3
        capture = self.document['capture']
        capture.update(samples=2, repetition_frequency_hz=10)

        for oscillator in laser['oscillators']:
            for width in (0, 100_000, 100_001):
                with self.subTest(width=width), self.assertRaises(ProjectError):
                    oscillator['flashlampWidthUs'] = width
                    self.resolve()

            oscillator['flashlampWidthUs'] = 99_000
            plan = self.resolve().as_dict()
            self.assertEqual(plan['cameras'][0]['expected_frames'], 4)

        laser['oscillators'][1]['flashlampWidthUs'] = 100_001
        capture['samples'] = 1
        with self.assertRaisesRegex(ProjectError, 'waveform'):
            self.resolve()
        capture['repetition_frequency_hz'] = 5
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 2)

        capture.update(mode='single_exposure', samples=2)
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['expected_frames'], 2)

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

    def test_output_defaults_and_profile_limits_in_yaml(self):
        camera = self.document['cameras'][0]
        camera['profile'].update(
            bitDepths=['Mono8', 'Mono10'],
            minGainDb=0,
            maxGainDb=12,
            sensorBinning=True,
        )
        del camera['pixel_format']
        resolved = self.resolve().as_dict()['cameras'][0]
        self.assertEqual(resolved['pixel_format'], 'Mono8')
        self.assertEqual(resolved['gain_db'], 0)
        self.assertFalse(resolved['sensor_binning'])
        self.assertNotIn('pixel_binning', resolved)

        camera['pixel_binning'] = True
        with self.assertRaises(ProjectError):
            self.resolve()
        del camera['pixel_binning']

        camera.update(pixel_format='Mono10', gain_db=2.25, sensor_binning=True)
        resolved = self.resolve().as_dict()['cameras'][0]
        self.assertEqual(resolved['gain_db'], 2.25)
        self.assertTrue(resolved['sensor_binning'])
        for key, value in (
            ('gain_db', 12.1),
            ('gain_db', True),
            ('pixel_format', 'Mono12'),
            ('sensor_binning', 1),
            ('profile', {**camera['profile'], 'sensorBinning': False}),
        ):
            with self.subTest(key=key, value=value):
                self.document['cameras'][0] = {**camera, key: value}
                with self.assertRaisesRegex(ProjectError, 'cam7'):
                    self.resolve()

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
        sequence = self.resolve().as_dict()['sequence']
        with self.assertRaisesRegex(ProjectError, 'eight outputs'):
            pulse_settings(sequence['clock_params'], sequence['pulse_params'])

        # A single Pico needs one of its eight outputs for illumination.
        cameras.pop(0)
        outputs.pop(1)
        self.document['opensync']['profile']['outputChannels'] = 8
        plan = self.resolve().as_dict()
        for slot, camera in enumerate(plan['cameras'], start=1):
            self.assertEqual(camera['alias'], f'cam{slot}')
            self.assertEqual(camera['expected_frames'], 6)
            self.assertEqual(camera['opensync_output'], slot + 1)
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
            'laserProfiles': [self.document['opensync']['laser_profile']],
        }
        saved['cameraProfiles'][0].update(
            triggerInput=0,
            triggerTtlWidthUs=75.5,
            triggerDelayUs=17.000001,
            maxExposureUs=2**53 + 1,
        )
        saved['profiles'][0].update(externalTrigger=True, externalGate=False)
        self.document['name'] = ' Jet\u00a0A '
        self.document['image_layout'] = project['imageLayout']
        project.update(
            name=self.document['name'],
            setupVersion=2,
            setupRecords=saved,
            acquisition={
                **ACQUISITION_DEFAULTS,
                'sampleCount': 3,
                'interframeUs': 100,
                'triggerMode': 'triggered',
                'triggerDelayUs': 10,
                'triggerSkips': 1,
            },
        )
        project['cameras'][0]['slot'] = 'cam7'
        project['synchronizer'].update(
            registrations=[{'deviceId': 'sync-main', 'profileId': 'sync-standard'}],
            laserProfileId='test-diode',
            outputs=self.document['opensync']['outputs'],
            trigger='falling',
            triggerVoltages=[1.6],
            gateVoltages=[],
            outputLevels=['TTL'] + ['LVTTL'] * 7,
            gated=[False, True] + [None] * 6,
        )
        manifest = self.root / 'project.json'
        manifest.write_text(json.dumps(project), encoding='utf-8')

        self.document['capture'].update(
            timing='hardware',
            start='physical',
            interframe_us=100,
            trigger_delay_us=10.0,
            trigger_skips=1,
        )
        opensync = self.document['opensync']
        opensync.update(
            device='opensync:sync01',
            trigger=['falling'],
            gate=[],
            trigger_voltages=[1.6],
            gate_voltages=[],
            output_levels=['TTL'] + ['LVTTL'] * 7,
            gated=[False, True] + [None] * 6,
        )
        opensync['profile'].update(externalTrigger=True, externalGate=False)
        profile = self.root / 'camera.json'
        camera = self.document['cameras'][0]
        camera['trigger_input'] = 'Line0'
        camera['profile'] = saved['cameraProfiles'][0].copy()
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
        self.assertEqual(hash(project_plan), hash(yaml_plan))
        camera_profile = yaml_plan.as_dict()['cameras'][0]['profile']
        self.assertEqual(camera_profile['triggerTtlWidthUs'], 75.5)
        self.assertEqual(camera_profile['maxExposureUs'], 2**53 + 1)
        self.assertEqual(project_plan.as_dict()['name'], 'Jet\u00a0A')
        self.assertEqual(project_plan.as_dict()['capture']['on_overtrigger'], 'stop')

        project['acquisition'].update(triggerMode='free', repetitionFrequencyHz=5)
        project['synchronizer']['trigger'] = 'disabled'
        manifest.write_text(json.dumps(project), encoding='utf-8')
        self.document['capture'].update(
            timing='free_run',
            trigger_delay_us=None,
            trigger_skips=None,
            repetition_frequency_hz=5.0,
        )
        opensync['trigger'] = ['disabled']
        free_run = load_project_plan(
            self.root,
            self.roots,
            self.document['destination'],
            start='physical',
        )
        self.assertEqual(self.resolve(), free_run)
        self.assertNotEqual(project_plan, free_run)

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

    def write_v2_project(self, saved):
        project = read_record(SAMPLES / 'project.json')
        project.update(
            setupVersion=2,
            setupRecords=saved,
            acquisition={**ACQUISITION_DEFAULTS, 'interframeUs': 100},
        )
        manifest = self.root / 'project.json'
        manifest.write_text(json.dumps(project), encoding='utf-8')

    def test_saved_project_requires_a_valid_workspace_header(self):
        catalog = self.root / 'opensync.json'
        catalog.write_bytes((SAMPLES / catalog.name).read_bytes())
        self.write_v2_project({})

        manifest = self.root / 'project.json'
        project = read_record(manifest)
        destination = self.document['destination']
        plan = load_project_plan(self.root, self.roots, destination)
        self.assertEqual(plan.as_dict()['name'], project['name'])

        invalid = (
            ('id', None),
            ('id', 'con'),
            ('revision', None),
            ('revision', 0),
            ('revision', True),
            ('sampleFrames', None),
            ('sampleFrames', 1),
        )
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                header = project.copy()
                if value is None:
                    del header[field]
                else:
                    header[field] = value
                manifest.write_text(json.dumps(header), encoding='utf-8')

                with self.assertRaises(ProjectError):
                    load_project_plan(self.root, self.roots, destination)

    def test_workspace_and_planner_require_valid_saved_settings(self):
        projects = self.root / 'projects'
        app = create_app(
            projects,
            demo=True,
            profile_root=self.root / 'profiles',
        )
        client = app.test_client()

        folder = projects / 'jet-experiment'
        manifest = folder / 'project.json'
        project = read_record(manifest)
        project['acquisition']['interframeUs'] = 100
        manifest.write_text(json.dumps(project), encoding='utf-8')

        url = '/api/projects/jet-experiment'
        destination = self.document['destination']
        self.assertEqual(client.get(url).status_code, 200)
        plan = load_project_plan(folder, self.roots, destination)
        self.assertEqual(plan.as_dict()['name'], project['name'])

        for field, value in (('imageLayout', None), ('projectType', 'invalid')):
            with self.subTest(field=field):
                invalid = project.copy()
                if value is None:
                    del invalid[field]
                else:
                    invalid[field] = value
                manifest.write_text(json.dumps(invalid), encoding='utf-8')

                self.assertEqual(client.get(url).status_code, 409)
                with self.assertRaises(ProjectError):
                    load_project_plan(folder, self.roots, destination)

    def test_saved_catalog_gate_function_only_matters_with_external_gate(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        catalog['gateFunctions'].append({'id': 'custom', 'name': 'Custom'})
        local = self.root / 'opensync.json'
        local.write_text(json.dumps(catalog), encoding='utf-8')
        self.write_v2_project({})

        manifest = self.root / 'project.json'
        project = read_record(manifest)
        project['synchronizer']['gate'] = 'custom'
        manifest.write_text(json.dumps(project), encoding='utf-8')

        profile = catalog['profiles'][0]
        destination = self.document['destination']
        with self.assertRaisesRegex(ProjectError, 'input function'):
            load_project_plan(self.root, self.roots, destination)

        profile['externalGate'] = False
        plan = load_project_plan(
            self.root,
            self.roots,
            destination,
            synchronizer_profiles=[profile],
        ).as_dict()
        self.assertEqual(plan['opensync']['gate'], [])
        self.assertEqual(plan['sequence']['clock_params']['gate_mode'], 'DIS')
        self.assertEqual(read_record(manifest)['synchronizer']['gate'], 'custom')

    def test_shared_input_capabilities_apply_to_saved_project_routing(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        local = self.root / 'opensync.json'
        local.write_text(json.dumps(catalog), encoding='utf-8')
        self.write_v2_project({})

        manifest = self.root / 'project.json'
        project = read_record(manifest)
        project['synchronizer'].update(
            trigger='rising',
            gate='active-low',
            triggerVoltages=[5],
            gateVoltages=[20],
            gated=[True] * 8,
        )
        manifest.write_text(json.dumps(project), encoding='utf-8')
        profile = catalog['profiles'][0].copy()
        destination = self.document['destination']

        def freeze():
            return load_project_plan(
                self.root,
                self.roots,
                destination,
                synchronizer_profiles=[profile],
            ).as_dict()['opensync']

        profile.update(externalTrigger=False, externalGate=False)
        inactive = freeze()
        self.assertEqual(inactive['trigger'], [])
        self.assertEqual(inactive['gate'], [])
        self.assertNotIn('trigger_voltages', inactive)
        self.assertNotIn('gate_voltages', inactive)
        self.assertNotIn('gated', inactive)

        project['acquisition']['triggerMode'] = 'triggered'
        manifest.write_text(json.dumps(project), encoding='utf-8')
        with self.assertRaisesRegex(ProjectError, 'external trigger'):
            freeze()

        profile.update(externalTrigger=True, externalGate=True)
        active = freeze()
        self.assertEqual(active['trigger'], ['rising'])
        self.assertEqual(active['gate'], ['active-low'])
        self.assertEqual(active['trigger_voltages'], [5])
        self.assertEqual(active['gate_voltages'], [20])
        self.assertEqual(active['gated'], [True] * 8)

    def test_saved_discovery_ids_must_match_the_selected_equipment(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        local = self.root / 'opensync.json'
        local.write_text(json.dumps(catalog), encoding='utf-8')

        camera = catalog['cameraDevices'][0]
        camera['id'] = f'gentl:Basler:{camera["serial"]}'
        sync = catalog['devices'][0]
        sync.update(id='opensync:SYNC001', serial='SYNC001')

        project = read_record(SAMPLES / 'project.json')
        project.update(
            setupVersion=2,
            setupRecords={'cameraDevices': [camera], 'devices': [sync]},
            acquisition={**ACQUISITION_DEFAULTS, 'interframeUs': 100},
        )
        project['cameras'][0]['deviceId'] = camera['id']
        project['synchronizer']['deviceId'] = sync['id']
        project['synchronizer']['registrations'][0]['deviceId'] = sync['id']

        def resolve_saved():
            manifest = self.root / 'project.json'
            manifest.write_text(json.dumps(project), encoding='utf-8')

            return load_project_plan(
                self.root,
                self.roots,
                self.document['destination'],
            ).as_dict()

        plan = resolve_saved()
        self.assertEqual(plan['cameras'][0]['serial'], camera['serial'])
        self.assertEqual(plan['opensync']['device'], sync['id'])

        for device, serial in ((camera, '40192002'), (sync, 'sync001')):
            with (
                self.subTest(device=device['id']),
                patch.dict(device, serial=serial),
                self.assertRaises(ProjectError),
            ):
                resolve_saved()

        del sync['serial']
        plan = resolve_saved()
        self.assertEqual(plan['opensync']['device'], sync['id'])

    def test_saved_project_requires_well_formed_unicode_in_profile_names(self):
        local = self.root / 'opensync.json'
        local.write_bytes((SAMPLES / 'opensync.json').read_bytes())
        profile = read_record(local)['cameraProfiles'][0]
        destination = self.document['destination']

        profile['name'] = 'Camera \U0001f4f7'
        self.write_v2_project({'cameraProfiles': [profile]})
        plan = load_project_plan(self.root, self.roots, destination).as_dict()
        self.assertEqual(plan['cameras'][0]['profile']['name'], profile['name'])

        for name in ('Camera \ud800', 'Camera \udfff'):
            with self.subTest(name=name):
                profile['name'] = name
                self.write_v2_project({'cameraProfiles': [profile]})
                with self.assertRaises(ProjectError):
                    load_project_plan(self.root, self.roots, destination)

    def test_catalog_merge_rejects_ambiguous_equipment_in_either_source(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        local = self.root / 'opensync.json'
        destination = self.document['destination']
        cases = (
            ('cameraDevices', {'serial': 'changed-serial'}),
            ('cameraProfiles', {'maxExposureUs': 500}),
        )
        for category, change in cases:
            row = catalog[category][0]
            override = {**row, **change}
            with self.subTest(category=category, source='local'):
                self.write_v2_project({category: []})
                duplicate = {**catalog, category: [*catalog[category], override]}
                local.write_text(json.dumps(duplicate), encoding='utf-8')
                with self.assertRaises(ProjectError):
                    load_project_plan(self.root, self.roots, destination)

            local.write_text(json.dumps(catalog), encoding='utf-8')
            with self.subTest(category=category, source='snapshot'):
                self.write_v2_project({category: [row, override]})
                with self.assertRaises(ProjectError):
                    load_project_plan(self.root, self.roots, destination)

        overrides = {
            category: [{**catalog[category][0], **change}]
            for category, change in cases
        }
        self.write_v2_project(overrides)
        plan = load_project_plan(self.root, self.roots, destination).as_dict()
        camera = plan['cameras'][0]
        self.assertEqual(camera['serial'], 'changed-serial')
        self.assertEqual(camera['profile']['maxExposureUs'], 500)

    def test_embedded_project_under_a_linked_installation(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        categories = (
            'devices',
            'profiles',
            'cameraDevices',
            'cameraProfiles',
            'laserProfiles',
        )
        self.write_v2_project({key: catalog[key] for key in categories})
        destination = self.document['destination']

        # A noncanonical package path also exercises resolution on hosts
        # where the test account cannot create a directory link.
        samples = SAMPLES.resolve()
        indirect = samples / '..' / samples.name
        with patch.object(experiment, 'SAMPLES', indirect):
            plan = load_project_plan(self.root, self.roots, destination)
        self.assertEqual(plan.as_dict()['cameras'][0]['expected_frames'], 200)

        with self.subTest(layout='directory link'):
            linked = self.root / 'linked-samples'
            if os.name == 'nt':
                import _winapi

                try:
                    _winapi.CreateJunction(str(samples), str(linked))
                except PermissionError as error:
                    self.skipTest(f'Directory junction unavailable: {error}')
            else:
                linked.symlink_to(samples, target_is_directory=True)

            with patch.object(experiment, 'SAMPLES', linked):
                linked_plan = load_project_plan(self.root, self.roots, destination)
            self.assertEqual(linked_plan, plan)

    def test_legacy_project_with_both_flashlamp_oscillators(self):
        for filename in ('project.json', 'opensync.json'):
            (self.root / filename).write_bytes((SAMPLES / filename).read_bytes())
        destination = self.document['destination']
        manifest = self.root / 'project.json'
        project = read_record(manifest)
        project['acquisition'] = {**ACQUISITION_DEFAULTS, 'interframeUs': 60}
        manifest.write_text(json.dumps(project), encoding='utf-8')
        with self.assertRaisesRegex(ProjectError, 'shutter gap'):
            load_project_plan(self.root, self.roots, destination)

        project['acquisition']['interframeUs'] = 100
        manifest.write_text(json.dumps(project), encoding='utf-8')
        plan = load_project_plan(self.root, self.roots, destination).as_dict()

        self.assertEqual(plan['cameras'][0]['expected_frames'], 200)
        events = plan['sequence']['events_per_sample']
        pulses = [
            (event['offset_us'], event['camera_outputs'], event['illumination_output'])
            for event in events
        ]
        self.assertEqual(pulses, [
            (0, [5], None), (299.5, [], 2), (365, [5], None), (399.5, [], 4),
        ])

    def test_profile_file_is_read_once_for_multiple_cameras(self):
        first = self.document['cameras'][0]
        directory = self.root / 'profiles'
        directory.mkdir()
        profile = directory / 'camera.yaml'
        profile.write_text(yaml.safe_dump(first['profile']), encoding='utf-8')
        alternate = directory / 'shared.yaml'
        try:
            alternate.hardlink_to(profile)
        except PermissionError:
            # Some Windows sandboxes prohibit hard links. Use a second
            # spelling that opens the same file on a case-insensitive volume.
            alternate = directory / 'Camera.yaml'
            if not alternate.exists() or not alternate.samefile(profile):
                self.skipTest('No hard link or case alias available.')

        first['profile'] = 'profiles/camera.yaml'
        second = {
            **first,
            'alias': 'cam6',
            'serial': '42',
            'profile': './profiles/./camera.yaml',
        }
        third = {
            **first,
            'alias': 'cam5',
            'serial': '43',
            'profile': f'profiles/{alternate.name}',
        }
        self.document['cameras'].extend([second, third])
        self.document['opensync']['outputs'][5] = 'camera-6'
        self.document['opensync']['outputs'][6] = 'camera-5'

        read_input = experiment._read_input_bytes
        read_paths = []

        def read_then_edit(source, path, limit):
            contents = read_input(source, path, limit)
            read_paths.append(path)
            if path == profile.resolve():
                alternate.write_text('name: Edited', encoding='utf-8')
            return contents

        with patch.object(experiment, '_read_input_bytes', read_then_edit):
            cameras = self.resolve().as_dict()['cameras']

        self.assertCountEqual(read_paths, [self.path.resolve(), profile.resolve()])
        for camera in cameras:
            self.assertEqual(camera['profile'], cameras[0]['profile'])
            self.assertEqual(camera['profile']['name'], 'a2A1920-160umBAS')

    def test_profile_replacement_across_case_aliases(self):
        camera = self.document['cameras'][0]
        original = self.root / 'original.yaml'
        other = self.root / 'other.yaml'
        replacement = self.root / 'replacement.yaml'
        profile = camera['profile']
        original.write_text(yaml.safe_dump(profile), encoding='utf-8')
        contents = yaml.safe_dump({**profile, 'name': 'Second profile'})
        for path in (other, replacement):
            path.write_text(contents, encoding='utf-8')

        camera['profile'] = 'camera.yaml'
        second = {
            **camera,
            'alias': 'cam6',
            'serial': '42',
            'profile': 'Camera.yaml',
        }
        self.document['cameras'].append(second)
        self.document['opensync']['outputs'][5] = 'camera-6'

        # Model the two volume lookup rules using real files and inodes.
        entries = {'camera.yaml': original, 'Camera.yaml': original}
        resolve_selection = experiment.resolve_selection
        lstat = Path.lstat
        read_input = experiment._read_input_bytes

        def resolve_entry(directory, path):
            return resolve_selection(directory, entries.get(path.name, path))

        def entry_stat(path):
            return lstat(entries.get(path.name, path))

        def read_then_replace(source, path, limit):
            contents = read_input(source, path, limit)
            if path == original and replacement.exists():
                # On POSIX the original handle can stay open across rename.
                if os.name == 'nt':
                    source.close()
                replacement.replace(original)
            return contents

        with (
            patch.object(experiment, 'resolve_selection', resolve_entry),
            patch.object(Path, 'lstat', entry_stat),
        ):
            with (
                patch.object(experiment, '_read_input_bytes', read_then_replace),
                self.assertRaises(ProjectError),
            ):
                self.resolve()

            original.write_text(yaml.safe_dump(profile), encoding='utf-8')
            entries['Camera.yaml'] = other
            cameras = self.resolve().as_dict()['cameras']
            names = {row['alias']: row['profile']['name'] for row in cameras}
            expected = {'cam6': 'Second profile', 'cam7': profile['name']}
            self.assertEqual(names, expected)

    @unittest.skipUnless(
        hasattr(os, 'O_SEARCH') or hasattr(os, 'O_PATH'),
        'Search-only directory descriptors required',
    )
    def test_relative_profile_under_a_traverse_only_directory(self):
        parent = self.root / 'equipment'
        parent.mkdir()
        camera = self.document['cameras'][0]
        contents = yaml.safe_dump(camera['profile'])
        (parent / 'camera.yaml').write_text(contents, encoding='utf-8')
        camera['profile'] = 'equipment/camera.yaml'

        parent.chmod(0o111)
        self.addCleanup(parent.chmod, 0o700)
        if os.access(parent, os.R_OK):
            self.skipTest('This account can list the traverse-only directory.')

        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['profile']['id'], 'camera-a2a1920-160umbas')

    def test_json_profile_preserves_supplementary_unicode(self):
        camera = self.document['cameras'][0]
        identifier = 'camera-\U0001f4f7'
        profile = {**camera['profile'], 'id': identifier}
        path = self.root / 'camera.json'
        contents = json.dumps(profile, ensure_ascii=True)
        path.write_text(contents, encoding='utf-8')

        camera['profile'] = path.name
        plan = self.resolve().as_dict()
        self.assertEqual(plan['cameras'][0]['profile']['id'], identifier)

    @unittest.skipUnless(os.name == 'nt', 'Windows file handle paths')
    def test_input_reader_checks_the_open_handle_before_reading(self):
        expected = self.root / 'selected.yaml'
        expected.write_text('name: Selected profile', encoding='utf-8')
        other = self.root / 'other.yaml'
        other.write_text('name: Other profile', encoding='utf-8')

        with (
            other.open('rb') as source,
            patch.object(Path, 'open', return_value=source),
            patch.object(source, 'read') as read,
            self.assertRaises(ProjectError),
        ):
            load_experiment(expected, self.roots)

        read.assert_not_called()

    def test_plan_inputs_are_read_from_the_selected_regular_file(self):
        self.resolve()
        manifest = self.root / 'project.json'
        catalog = self.root / 'opensync.json'
        for path in (manifest, catalog):
            path.write_bytes((SAMPLES / path.name).read_bytes())

        original_fstat = os.fstat
        other_file = self.root / 'other.json'
        other_file.write_bytes(b'{}')
        other = other_file.stat()
        destination = self.document['destination']
        for path in (self.path, manifest, catalog):
            selected = path.stat()

            def opened_stat(descriptor):
                opened = original_fstat(descriptor)
                return other if os.path.samestat(selected, opened) else opened

            with (
                self.subTest(name=path.name),
                patch.object(os, 'fstat', side_effect=opened_stat),
                self.assertRaisesRegex(ProjectError, path.name),
            ):
                if path == self.path:
                    load_experiment(path, self.roots)
                else:
                    load_project_plan(self.root, self.roots, destination)

    def test_saved_records_keep_their_one_mib_read_limit(self):
        path = self.root / 'project.json'
        contents = b'{"name": "project"}'.ljust(MAX_RECORD_BYTES)
        path.write_bytes(contents)
        self.assertEqual(experiment._saved_record(path), {'name': 'project'})

        path.write_bytes(contents + b' ')
        with self.assertRaises(ProjectError):
            experiment._saved_record(path)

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
        with patch('opencapture.projects.folders._allows_run_directory', return_value=False):
            with self.assertRaises(ProjectError):
                self.resolve()
        state = self.root / '.opencapture'
        (state / 'runs').mkdir(parents=True)
        with patch.object(Path, 'home', return_value=self.root):
            with self.assertRaises(ProjectError):
                load_experiment(self.path, {'projects': state})

    def test_destination_checks_the_path_it_returns(self):
        with tempfile.TemporaryDirectory() as other:
            with patch(
                'opencapture.projects.folders.safe_child',
                return_value=Path(other).resolve(),
            ):
                with self.assertRaises(ProjectError):
                    capture_destination(self.roots, 'projects', 'runs')

    def test_destination_excludes_redirected_state_and_its_children(self):
        state = self.root / 'app-state'
        (state / 'files').mkdir(parents=True)

        with redirected_app_data(self.root, state):
            for folder in ('app-state', 'app-state/files'):
                with self.subTest(folder=folder), self.assertRaises(ProjectError):
                    capture_destination(self.roots, 'projects', folder)

            selected = capture_destination(self.roots, 'projects', 'runs')
            self.assertEqual(selected, (self.root / 'runs').resolve())

    def test_destination_excludes_app_data_by_directory_identity(self):
        state = self.root / 'AppState'
        (state / 'files').mkdir(parents=True)
        alias = self.root / 'state-alias'
        (alias / 'files').mkdir(parents=True)
        stat = Path.stat
        readable = True

        # Model a filesystem exposing the same directory under two names.
        def stat_path(path, *, follow_symlinks=True):
            if follow_symlinks and path.is_relative_to(alias):
                if path == alias and not readable:
                    raise PermissionError('Directory attributes are unavailable')
                path = state / path.relative_to(alias)
            return stat(path, follow_symlinks=follow_symlinks)

        with (
            redirected_app_data(self.root, state),
            patch.object(Path, 'stat', stat_path),
        ):
            for folder in ('state-alias', 'state-alias/files'):
                with self.subTest(folder=folder), self.assertRaises(ProjectError):
                    capture_destination(self.roots, 'projects', folder)

            readable = False
            with self.assertRaises(ProjectError):
                capture_destination(self.roots, 'projects', 'state-alias/files')

            sibling = capture_destination(self.roots, 'projects', 'runs')
            self.assertEqual(sibling, (self.root / 'runs').resolve())

    def test_destination_excludes_a_bind_mount_of_a_state_descendant(self):
        state = self.root / '.opencapture'
        profiles = state / 'equipment records' / 'profiles'
        (profiles / 'cameras').mkdir(parents=True)
        alias = self.root / 'mounted'
        (alias / 'cameras').mkdir(parents=True)
        stat = Path.stat

        # A bind mount preserves the source inode and changes its visible
        # parents. Model the kernel identities without mounting a filesystem.
        def mounted_stat(path, *, follow_symlinks=True):
            if path.is_relative_to(alias):
                path = profiles / path.relative_to(alias)
            if path.parent == self.root and path.name == '.OpenCapture':
                path = state
            return stat(path, follow_symlinks=follow_symlinks)

        def mount_field(path):
            return path.as_posix().replace(' ', r'\040')

        def kernel_mount(path):
            return path, b'11' if path.is_relative_to(alias) else b'10'

        backing = mount_field(Path('/.OpenCapture') / profiles.relative_to(state))
        rows = (
            f'10 1 8:1 / {mount_field(self.root)} rw - ext4 /dev/sda rw',
            f'11 10 8:1 {backing} {mount_field(alias)} rw - ext4 /dev/sda rw',
        )
        table = mock_open(read_data=os.fsencode('\n'.join(rows) + '\n'))
        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.object(Path, 'stat', mounted_stat),
            patch.object(project_folders.sys, 'platform', 'linux'),
            patch.object(project_folders, '_kernel_mount', kernel_mount),
            patch.object(project_folders, 'open', table, create=True),
        ):
            for relative in ('mounted', 'mounted/cameras'):
                with self.subTest(relative=relative), self.assertRaises(ProjectError):
                    capture_destination(self.roots, 'projects', relative)

            with self.assertRaises(ProjectError):
                capture_destination({'projects': alias}, 'projects', '')

            sibling = capture_destination(self.roots, 'projects', 'runs')
            self.assertEqual(sibling, (self.root / 'runs').resolve())

            with patch.object(table, 'side_effect', FileNotFoundError):
                with self.assertRaises(ProjectError):
                    capture_destination(self.roots, 'projects', 'mounted/cameras')
                selected = capture_destination(self.roots, 'projects', 'runs')
                self.assertEqual(selected, sibling)

    def test_unrelated_mounts_do_not_probe_protected_paths(self):
        state = self.root / '.opencapture'
        state.mkdir()
        collection = self.root / 'collection'
        volume = collection / 'instrument'
        (volume / 'runs').mkdir(parents=True)
        sibling = self.root / 'instrument-data'
        (sibling / 'runs').mkdir(parents=True)
        instrument = sibling / 'instrument'
        (instrument / 'runs').mkdir(parents=True)
        stat = Path.stat
        restricted = (state / 'instrument', state / 'runs')

        def stat_path(path, *, follow_symlinks=True):
            if any(path.is_relative_to(child) for child in restricted):
                raise PermissionError('Managed child denies attribute access')
            if path.is_relative_to(volume):
                path = source / path.relative_to(volume)
            if path.parent == self.root and path.name == '.OpenCapture':
                path = sibling
            return stat(path, follow_symlinks=follow_symlinks)

        def kernel_mount(path):
            return path, b'4' if path.is_relative_to(volume) else b'1'

        # The selected volume covers another mount at the same point.
        rows = [
            ('8:1', '/', self.root),
            ('8:1', '/.opencapture', collection),
            ('8:1', '/.opencapture', volume),
        ]
        lines = []
        for index, (device, root, point) in enumerate(rows, 1):
            name = point.as_posix().replace(' ', r'\040')
            lines.append(f'{index} 0 {device} {root} {name} rw - ext4 disk rw\n')

        point = volume.as_posix().replace(' ', r'\040')
        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.object(Path, 'stat', stat_path),
            patch.object(project_folders.sys, 'platform', 'linux'),
            patch.object(project_folders, '_kernel_mount', kernel_mount),
        ):
            roots = {'projects': volume}
            cases = (
                ('8:2', '/.opencapture', sibling),
                ('8:1', '/instrument-data', sibling),
                ('8:1', '/.OpenCapture', sibling),
                ('8:1', '/instrument-data/instrument', instrument),
            )
            for device, backing, source in cases:
                mount = f'4 0 {device} {backing} {point} rw - ext4 disk rw\n'
                table = mock_open(read_data=os.fsencode(''.join(lines) + mount))
                with (
                    self.subTest(device=device, backing=backing),
                    patch.object(project_folders, 'open', table, create=True),
                ):
                    selected = capture_destination(roots, 'projects', 'runs')
                    self.assertEqual(selected, (volume / 'runs').resolve())

    def test_windows_share_root_can_be_a_managed_descendant(self):
        state = self.root / '.opencapture'
        managed = state / 'equipment' / 'profiles'
        allowed = self.root / 'runs'
        (managed / 'cameras').mkdir(parents=True)
        (allowed / 'cameras').mkdir()

        class SharePath(PureWindowsPath):
            def stat(self):
                is_managed = self.drive.endswith('profiles')
                directory = managed if is_managed else allowed
                return directory.joinpath(*self.parts[1:]).stat()

        with patch.object(project_folders.sys, 'platform', 'win32'):
            for prefix in (r'\\bench', r'\\?\UNC\bench'):
                share = SharePath(prefix + r'\profiles')
                for path in (share, share / 'cameras'):
                    with self.subTest(path=path), self.assertRaises(ProjectError):
                        project_folders._check_outside_state(path, state)

                sibling = SharePath(prefix + r'\runs') / 'cameras'
                project_folders._check_outside_state(sibling, state)

    def test_windows_share_on_another_volume_skips_unreadable_app_data(self):
        state = self.root / '.opencapture'
        private = state / 'private'
        private.mkdir(parents=True)
        backing = self.root / 'runs'
        share_volume = state.stat().st_dev + 1

        class SharePath(PureWindowsPath):
            def stat(self):
                directory = backing.joinpath(*self.parts[1:])
                return SimpleNamespace(
                    st_dev=share_volume,
                    st_ino=directory.stat().st_ino,
                )

        scandir = os.scandir

        def list_directory(folder):
            if folder == private:
                raise PermissionError('Cannot list private app data.')
            return scandir(folder)

        share = SharePath(r'\\bench\runs')
        with (
            patch.object(project_folders.sys, 'platform', 'win32'),
            patch.object(os, 'scandir', side_effect=list_directory) as scan,
        ):
            project_folders._check_outside_state(share, state)

        scan.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows extended-length paths')
    def test_extended_path_excludes_app_data_and_its_children(self):
        state = self.root / 'app-state'
        (state / 'files').mkdir(parents=True)

        root = str(self.root.resolve())
        if root.startswith('\\\\'):
            root = 'UNC\\' + root[2:]
        extended = Path('\\\\?\\' + root)

        with redirected_app_data(self.root, state):
            selections = (
                (extended / 'app-state', ''),
                (extended / 'app-state' / 'files', ''),
                (extended, 'app-state'),
                (extended, 'app-state/files'),
            )
            for base, folder in selections:
                roots = {'projects': base}
                with (
                    self.subTest(base=base, folder=folder),
                    self.assertRaises(ProjectError),
                ):
                    capture_destination(roots, 'projects', folder)

            roots = {'projects': extended}
            selected = capture_destination(roots, 'projects', 'runs')
            self.assertTrue(selected.samefile(self.root / 'runs'))

    @unittest.skipUnless(os.name == 'nt', 'Windows directory creation right')
    def test_browsable_directory_can_deny_child_creation(self):
        import ctypes
        from ctypes import wintypes

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ('length', wintypes.DWORD),
                ('descriptor', ctypes.c_void_p),
                ('inherit', wintypes.BOOL),
            ]

        folder = self.root / 'restricted'
        security = ctypes.WinDLL('advapi32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        descriptor = ctypes.c_void_p()
        # Deny FILE_ADD_SUBDIRECTORY to everyone. Give the owner cleanup rights.
        dacl = 'D:(D;;0x4;;;WD)(A;;FA;;;OW)(A;;FA;;;SY)'
        converted = security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            dacl,
            1,
            ctypes.byref(descriptor),
            None,
        )
        if not converted:
            raise ctypes.WinError(ctypes.get_last_error())

        try:
            attributes = SecurityAttributes(
                ctypes.sizeof(SecurityAttributes),
                descriptor,
                False,
            )
            if not kernel.CreateDirectoryW(str(folder), ctypes.byref(attributes)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.LocalFree(descriptor)

        self.assertEqual(list(folder.iterdir()), [])
        with self.assertRaises(ProjectError):
            capture_destination(self.roots, 'projects', folder.name)
        self.assertEqual(list(folder.iterdir()), [])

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

            profile = Path(outside) / 'sync.yaml'
            contents = yaml.safe_dump(self.document['opensync']['profile'])
            profile.write_text(contents, encoding='utf-8')
            with self.assertRaises((OSError, ProjectError)):
                with experiment._open_input(link / profile.name):
                    self.fail('Opened an input outside the experiment directory')

            self.document['destination']['folder'] = 'external'
            with self.assertRaises(ProjectError):
                self.resolve()
            self.document['destination']['folder'] = 'runs'
            self.document['opensync']['profile'] = 'external/sync.yaml'
            with self.assertRaises(ProjectError):
                self.resolve()
