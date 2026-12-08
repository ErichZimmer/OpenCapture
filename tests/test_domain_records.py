import unittest
from dataclasses import replace

from opencapture.acquisition.camera import ResolvedCamera
from opencapture.profiles import CameraProfile
from opencapture.profiles.definitions import parse_profile_record
from opencapture.projects.assignments import read_synchronizer_assignment
from opencapture.projects.store import SAMPLES, read_record
from opencapture.validation import ProjectError, catalog_index


class DomainRecordTests(unittest.TestCase):
    def test_adapter_record_is_independent_and_preserves_gpio_zero(self):
        camera = ResolvedCamera(
            alias='cam0',
            serial='12345',
            profile=CameraProfile('camera', 'Camera', 'genicam'),
            pixel_format='Mono12',
            exposure_us=100,
            trigger_input='Line0',
            trigger_edge='rising',
            synchronizer_output=5,
            expected_frames=4,
        )

        record = camera.as_record()
        self.assertNotIn('triggerInput', record['profile'])
        self.assertNotIn('triggerTtlWidthUs', record['profile'])
        self.assertNotIn('device_id', record)
        self.assertEqual(ResolvedCamera.from_record(record), camera)

        assigned = replace(
            camera,
            device_id='gentl:Basler:12345',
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

    def test_invalid_camera_widths_are_rejected(self):
        record = CameraProfile('camera', 'Camera', 'genicam').as_record()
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

    def test_legacy_opensync_counts_open_as_capabilities(self):
        catalog = read_record(SAMPLES / 'opensync.json')
        record = catalog['profiles'][0]
        for key in ('externalTrigger', 'externalGate'):
            self.assertIs(record.pop(key), True)
        record.update(triggerChannels=1, gateChannels=1)

        profile = parse_profile_record('profiles', record)
        indexed = catalog_index(catalog)['profiles'][profile.id]
        for normalized in (profile.as_record(), indexed):
            self.assertIs(normalized['externalTrigger'], True)
            self.assertIs(normalized['externalGate'], True)
            self.assertNotIn('triggerChannels', normalized)
            self.assertNotIn('gateChannels', normalized)

    def test_optional_trigger_limits_are_independent(self):
        source = {
            'id': 'timer',
            'name': 'Timer',
            'adapter': 'opensync',
            'outputChannels': 2,
            'triggerChannels': 1,
            'gateChannels': 0,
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
        sync = read_record(SAMPLES / 'project.json')['synchronizer']
        ids = catalog_index(read_record(SAMPLES / 'opensync.json'))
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

    def test_saved_input_routing_is_independent_of_capabilities(self):
        project = read_record(SAMPLES / 'project.json')
        catalog = read_record(SAMPLES / 'opensync.json')
        sync = project['synchronizer']
        ids = catalog_index(catalog)
        single = read_synchronizer_assignment(sync, ids)
        self.assertEqual(single.as_record(), sync)
        self.assertIsInstance(single.trigger, str)

        ids['profiles'][single.profile_id]['externalTrigger'] = False
        sync['trigger'] = 'rising'
        saved = read_synchronizer_assignment(sync, ids)
        self.assertEqual(saved.as_record(), sync)
        sync['registrations'].clear()
        self.assertEqual(single.registrations, saved.registrations)
