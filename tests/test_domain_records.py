import json
import unittest
from dataclasses import replace
from pathlib import Path

from opencapture.acquisition.camera import ResolvedCamera
from opencapture.profiles.definitions import parse_profile_record
from opencapture.projects.assignments import catalog_index, read_synchronizer_assignment
from opencapture.validation import ProjectError

SAMPLES = Path(__file__).resolve().parents[1] / 'opencapture' / 'samples'


def sample(name):
    return json.loads((SAMPLES / name).read_bytes())


class DomainRecordTests(unittest.TestCase):
    def test_adapter_record_is_independent_and_preserves_gpio_zero(self):
        camera = ResolvedCamera(
            alias='cam0',
            serial='12345',
            profile=parse_profile_record(
                'cameraProfiles', sample('catalog.json')['cameraProfiles'][0],
            ),
            pixel_format='Mono12',
            exposure_us=100,
            trigger_input='Line0',
            trigger_edge='rising',
            synchronizer_output=5,
            expected_frames=4,
        )

        record = camera.as_record()
        self.assertNotIn('device_id', record)
        self.assertEqual(ResolvedCamera.from_record(record), camera)

        assigned = replace(
            camera,
            device_id='gentl-cti:bench:fixture.cti:USB3:12345:Basler:12345',
            profile=replace(
                camera.profile,
                trigger_input=0,
                trigger_ttl_width_us=12.5,
            ),
        )
        record = assigned.as_record()
        reopened = ResolvedCamera.from_record(record)
        self.assertEqual(reopened, assigned)
        self.assertEqual(record['profile']['triggerInput'], 0)
        self.assertEqual(record['profile']['triggerTtlWidthUs'], 12.5)

        record['profile']['triggerInput'] = 7
        self.assertEqual(reopened.profile.trigger_input, 0)

    def test_profiles_reject_adapter_display_names(self):
        catalog = sample('catalog.json')
        for category, name in (
            ('cameraProfiles', 'GenICam'),
            ('profiles', 'OpenSync'),
        ):
            with self.subTest(category=category):
                record = {**catalog[category][0], 'adapter': name}
                with self.assertRaises(ProjectError):
                    parse_profile_record(category, record)

    def test_invalid_camera_widths_are_rejected(self):
        record = sample('catalog.json')['cameraProfiles'][0]
        for width in (None, 0, -1, True, '1', float('nan'), float('inf')):
            with self.subTest(width=width):
                record['triggerTtlWidthUs'] = width
                with self.assertRaisesRegex(ProjectError, 'triggerTtlWidthUs'):
                    parse_profile_record('cameraProfiles', record)

    def test_each_laser_kind_keeps_its_own_timing_fields(self):
        width = 2**53 + 1
        source = {
            'id': 'flashlamp',
            'name': 'Flashlamp',
            'kind': 'flashlamp',
            'fundamentalFrequencyHz': 15,
            'oscillators': [{'qSwitchWidthUs': width}, {}],
        }
        flashlamp = parse_profile_record('laserProfiles', source)
        source['oscillators'][0]['qSwitchWidthUs'] = 1
        record = flashlamp.as_record()

        self.assertEqual(record['oscillators'][0]['qSwitchWidthUs'], width)
        self.assertEqual(record['fundamentalFrequencyHz'], 15)
        self.assertNotIn('maxFrequencyHz', record)
        reopened = parse_profile_record('laserProfiles', record)
        self.assertEqual(reopened, flashlamp)

        source = {
            'id': 'diode',
            'name': 'Diode',
            'kind': 'diode',
            'maxFrequencyHz': 10,
        }
        diode = parse_profile_record('laserProfiles', source)
        record = diode.as_record()
        self.assertEqual(record['maxFrequencyHz'], 10)
        self.assertNotIn('oscillators', record)
        self.assertEqual(parse_profile_record('laserProfiles', record), diode)

    def test_optional_trigger_limits_are_independent(self):
        source = {
            'id': 'timer',
            'name': 'Timer',
            'adapter': 'opensync',
            'outputChannels': 2,
            'externalTrigger': True,
            'externalGate': False,
        }
        for kind in ('Internal', 'External'):
            low = f'min{kind}RateHz'
            high = f'max{kind}RateHz'
            for key in (low, high):
                for value in (0, -1, True, '1', float('inf'), float('nan')):
                    with self.subTest(key=key, value=value):
                        with self.assertRaises(ValueError):
                            parse_profile_record(
                                'profiles',
                                {**source, key: value},
                            )

            with self.assertRaises(ValueError):
                parse_profile_record('profiles', {**source, low: 3, high: 2})

        source.update(minInternalRateHz=2, maxExternalRateHz=1)
        profile = parse_profile_record('profiles', source)
        self.assertIsNone(profile.max_internal_rate_hz)
        self.assertIsNone(profile.min_external_rate_hz)
        self.assertEqual(profile.min_internal_rate_hz, 2)
        self.assertEqual(profile.max_external_rate_hz, 1)
        reopened = parse_profile_record('profiles', profile.as_record())
        self.assertEqual(reopened, profile)

    def test_invalid_signal_settings_are_rejected_at_assignment(self):
        sync = sample('project.json')['synchronizer']
        ids = catalog_index(sample('catalog.json'))
        for field, values in (
            ('outputLevels', ['TTL']),
            ('outputLevels', ['5 V'] * 8),
            ('gated', [0] * 8),
            ('triggerVoltages', [1.59]),
            ('gateVoltages', [20.1]),
            ('gateVoltages', [True]),
            ('gateVoltages', [float('nan')]),
        ):
            with self.subTest(field=field, values=values):
                with self.assertRaises(ProjectError):
                    read_synchronizer_assignment({**sync, field: values}, ids)

    def test_scalar_routing_round_trip_rejects_channel_lists(self):
        project = sample('project.json')
        catalog = sample('catalog.json')
        sync = project['synchronizer']
        ids = catalog_index(catalog)
        single = read_synchronizer_assignment(sync, ids)
        self.assertEqual(single.as_record(), sync)
        self.assertIsInstance(single.trigger, str)

        for obsolete in ([], ['rising'], ['rising', 'disabled']):
            with self.subTest(obsolete=obsolete), self.assertRaises(ProjectError):
                read_synchronizer_assignment({**sync, 'trigger': obsolete}, ids)
