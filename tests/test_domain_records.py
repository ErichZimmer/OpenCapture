import unittest
from dataclasses import replace

from opencapture.acquisition.camera import ResolvedCamera
from opencapture.profiles import CameraProfile
from opencapture.profiles.definitions import parse_profile_record
from opencapture.projects.assignments import read_synchronizer_assignment
from opencapture.projects.store import SAMPLES, read_record
from opencapture.validation import catalog_index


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
        self.assertNotIn('device_id', record)
        self.assertEqual(ResolvedCamera.from_record(record), camera)

        assigned = replace(
            camera,
            device_id='gentl:Basler:12345',
            profile=replace(camera.profile, trigger_input=0),
        )
        record = assigned.as_record()
        reopened = ResolvedCamera.from_record(record)
        self.assertEqual(reopened, assigned)
        self.assertEqual(record['profile']['triggerInput'], 0)

        record['profile']['triggerInput'] = 7
        self.assertEqual(reopened.profile.trigger_input, 0)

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

    def test_single_and_multi_input_routing_round_trip(self):
        project = read_record(SAMPLES / 'project.json')
        catalog = read_record(SAMPLES / 'opensync.json')
        sync = project['synchronizer']
        ids = catalog_index(catalog)
        single = read_synchronizer_assignment(sync, ids)
        self.assertEqual(single.as_record(), sync)
        self.assertIsInstance(single.trigger, str)

        ids['profiles'][single.profile_id]['triggerChannels'] = 2
        sync['trigger'] = ['rising', 'disabled']
        multi = read_synchronizer_assignment(sync, ids)
        self.assertEqual(multi.as_record(), sync)
        multi.as_record()['trigger'].clear()
        sync['registrations'].clear()
        self.assertEqual(multi.trigger, ('rising', 'disabled'))
        self.assertEqual(single.registrations, multi.registrations)
