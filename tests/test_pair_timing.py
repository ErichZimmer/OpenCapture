import unittest

from opencapture.adapters.opensync import pulse_settings
from opencapture.experiment import resolve_acquisition
from opencapture.projects.store import SAMPLES, read_record
from opencapture.user_state import STARTER
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


class PairTimingTests(unittest.TestCase):
    def setUp(self):
        self.catalog = read_record(SAMPLES / 'opensync.json')
        self.document = experiment_document()
        self.camera = self.document['cameras'][0]
        self.camera.update(alias='cam0', exposure_us=100)
        self.camera['profile'].update(
            triggerDelayUs=20,
            minInterframeUs=60,
            maxFrameRateHz=60,
        )
        self.peer = {**self.camera, 'alias': 'cam1', 'serial': '456'}
        self.document['cameras'].append(self.peer)
        self.document['capture'].update(
            interframe_us=80,
            diode_pulse_duration_us=20,
            repetition_frequency_hz=5,
        )
        sync = self.document['opensync']
        sync['laser_profile'].update(
            minDurationUs=10,
            maxDurationUs=25,
            minSeparationUs=70,
            maxSeparationUs=250,
        )
        sync['outputs'][1:3] = ['camera-0', 'camera-1']

    def plan(self, **settings):
        capture = {**self.document['capture'], **settings}
        plan = resolve_acquisition({**self.document, 'capture': capture})
        sequence = plan['sequence']
        pulses = sequence['pulse_params']
        return sequence, [pulse['data'] for pulse in pulses.values()]

    def test_diode_centers_and_shutter_boundaries_at_different_rates(self):
        for spacing, edges in (
            (80, [100, 120, 180, 200]),
            (100, [90, 110, 190, 210]),
            (240, [20, 40, 260, 280]),
        ):
            for rate in (5, 20):
                with self.subTest(spacing=spacing, rate=rate):
                    sequence, channels = self.plan(
                        interframe_us=spacing,
                        repetition_frequency_hz=rate,
                    )
                    self.assertEqual(sequence['programmed_ab_spacing_us'], 160)
                    self.assertEqual(sequence['programmed_illumination_separation_us'], spacing)
                    self.assertEqual(channels[0], [edge / 1e6 for edge in edges])
                    self.assertEqual(channels[1], [0, 1e-6, 160e-6, 161e-6])
                    self.assertEqual(channels[2], channels[1])

    def test_per_output_widths_preserve_optical_and_active_edges(self):
        path = STARTER / 'profiles' / 'camera-aca2500-60um.json'
        profile = read_record(path)
        self.camera.update(profile=profile, exposure_us=300)
        self.peer.update(
            profile={**profile, 'id': 'custom', 'triggerTtlWidthUs': 12.25},
            exposure_us=300,
        )
        self.document['capture']['interframe_us'] = 115

        sequence, rising = self.plan()
        self.assertEqual(sequence['programmed_ab_spacing_us'], 395)
        self.assertEqual(sequence['programmed_illumination_separation_us'], 115)
        self.assertEqual(rising[0], [297e-6, 317e-6, 412e-6, 432e-6])
        self.assertEqual(rising[1], [0, 100e-6, 395e-6, 495e-6])
        self.assertEqual(rising[2], [0, 12.25e-6, 395e-6, 407.25e-6])

        self.peer['trigger_edge'] = 'falling'
        shifted, falling = self.plan()
        self.assertEqual(
            shifted['events_per_sample'],
            sequence['events_per_sample'],
        )
        self.assertEqual(
            falling[0],
            [309.25e-6, 329.25e-6, 424.25e-6, 444.25e-6],
        )
        self.assertEqual(
            falling[1],
            [12.25e-6, 112.25e-6, 407.25e-6, 507.25e-6],
        )
        self.assertEqual(falling[2], [0, 12.25e-6, 395e-6, 407.25e-6])

        self.document['opensync']['trigger'] = ['rising']
        self.document['capture'].update(
            timing='hardware',
            repetition_frequency_hz=None,
        )
        with self.assertRaisesRegex(ProjectError, 'allow 12.25'):
            self.plan(trigger_delay_us=12)
        _, triggered = self.plan(trigger_delay_us=12.25)
        self.assertEqual(triggered, falling)

    def test_opensync_camera_pair_preserves_the_internal_low_gap(self):
        document = experiment_document()
        camera = document['cameras'][0]
        camera['exposure_us'] = 995
        camera['profile']['triggerTtlWidthUs'] = 100

        sequence = resolve_acquisition(document)['sequence']
        clock = sequence['clock_params']
        pulses = sequence['pulse_params']
        settings = dict(pulse_settings(clock, pulses))
        self.assertEqual(settings[':PULS2:BUF'], 'ON,100US,OFF,995US,ON,100US')

    def test_camera_pulses_need_distinct_edges_and_must_fit(self):
        for width, error in (
            (160, 'overlapping'),
            (161, 'overlapping'),
            (1e-20, 'too close'),
        ):
            with self.subTest(width=width):
                self.camera['profile']['triggerTtlWidthUs'] = width
                with self.assertRaisesRegex(ProjectError, error):
                    self.plan()

        self.camera['profile']['triggerTtlWidthUs'] = 200_000
        with self.assertRaisesRegex(ProjectError, 'fit'):
            self.plan(mode='single_exposure')

    def test_fractional_width_cannot_fill_the_period(self):
        document = experiment_document()
        document['capture'].update(
            mode='single_exposure',
            samples=1,
            repetition_frequency_hz=312_500,
        )
        camera = document['cameras'][0]
        camera['exposure_us'] = 2
        camera['profile']['triggerTtlWidthUs'] = 3.2
        with self.assertRaisesRegex(ProjectError, 'sample period'):
            resolve_acquisition(document)

        camera['profile']['triggerTtlWidthUs'] = 3.1
        plan = resolve_acquisition(document)
        pulse = plan['sequence']['pulse_params']['channel_2']
        self.assertEqual(pulse['data'], [0, 3.1e-6])

    def test_camera_pulse_must_end_before_the_programmed_clock_repeats(self):
        document = experiment_document()
        document['capture'].update(
            mode='single_exposure',
            samples=2,
            repetition_frequency_hz=9,
        )
        profile = document['cameras'][0]['profile']
        # Below the exact period, but equal in floating-point seconds.
        profile['triggerTtlWidthUs'] = 111_111.1111111111
        with self.assertRaisesRegex(ProjectError, 'sample period'):
            resolve_acquisition(document)

        # The serialized width equals the rounded clock period.
        profile['triggerTtlWidthUs'] = 111_111.111111
        with self.assertRaisesRegex(ProjectError, 'sample period'):
            resolve_acquisition(document)

        # A final edge 20 ns before the clock repeats leaves a valid gap.
        profile['triggerTtlWidthUs'] = 111_111.091111
        sequence = resolve_acquisition(document)['sequence']
        clock = sequence['clock_params']
        pulses = sequence['pulse_params']
        self.assertLess(pulses['channel_2']['data'][-1], clock['period'])

        settings = dict(pulse_settings(clock, pulses))
        self.assertEqual(settings[':PULS0:PER'], '111111.111111US')
        self.assertEqual(settings[':PULS2:BUF'], 'ON,111111.091111US')

    def test_diode_limits_and_containment(self):
        for spacing, error in (
            (69, 'profile minimum'),
            (79, 'shutter gap'),
            (241, 'fit in every camera exposure'),
            (251, 'profile maximum'),
        ):
            with self.subTest(spacing=spacing), self.assertRaisesRegex(ProjectError, error):
                self.plan(interframe_us=spacing)

        for width in (9, 26):
            with self.assertRaisesRegex(ProjectError, 'Diode pulse duration'):
                self.plan(diode_pulse_duration_us=width)

        _, channels = self.plan(interframe_us=81, diode_pulse_duration_us=19.5)
        self.assertEqual(channels[0], [99.75e-6, 119.25e-6, 180.75e-6, 200.25e-6])

    def test_each_shipped_shutter_gap(self):
        profiles = self.catalog['cameraProfiles']
        for record, gap in zip(profiles, (65, 95), strict=True):
            self.camera['profile'] = self.peer['profile'] = record
            with self.assertRaisesRegex(ProjectError, 'shutter gap'):
                self.plan(interframe_us=gap + 19)
            sequence, _ = self.plan(interframe_us=gap + 20)
            self.assertEqual(sequence['programmed_ab_spacing_us'], 100 + gap)

    def test_required_pair_timing_and_jitter_margin(self):
        profile = self.camera['profile']
        for field in ('triggerDelayUs', 'minInterframeUs'):
            for value, error in ((None, 'cam1'), (21, 'identical')):
                self.peer['profile'] = {**profile, field: value}
                with self.assertRaisesRegex(ProjectError, error):
                    self.plan()

        self.peer['profile'] = {**profile, 'triggerJitterUs': 1}
        with self.assertRaisesRegex(ProjectError, 'fit in every camera exposure'):
            self.plan()
        self.plan(interframe_us=82)

    def test_pair_recovery_uses_worst_case_shutter_gap(self):
        for delay, jitter, available, rejected in (
            (0, 0, 55, 60),
            (20, 2, 51, 52),
            (0, 2, 53, 54),
        ):
            with self.subTest(delay=delay, jitter=jitter):
                self.camera['profile']['triggerDelayUs'] = delay
                self.peer['profile'] = {
                    **self.camera['profile'],
                    'triggerJitterUs': jitter,
                    'exposureJitterUs': 5,
                    'blindTimeUs': rejected,
                }
                with self.assertRaisesRegex(ProjectError, 'recovery'):
                    self.plan(interframe_us=100)

                self.peer['profile']['blindTimeUs'] = available
                _, channels = self.plan(interframe_us=100)
                self.assertEqual(channels[2], [0, 1e-6, 160e-6, 161e-6])

    def test_flashlamp_optical_events_and_electrical_edges(self):
        capture = self.document['capture']
        capture['interframe_us'] = 60
        del capture['diode_pulse_duration_us']
        sync = self.document['opensync']
        sync['laser_profile'] = self.catalog['laserProfiles'][0]
        first, second = sync['laser_profile']['oscillators']
        first.update(qSwitchToLightDelayUs=1.25, qSwitchWidthUs=110.5)
        second.update(
            qSwitchToLightDelayUs=90.5,
            flashlampWidthUs=40.25,
            fullPowerDelayUs=137,
        )
        sync['outputs'][:6] = [
            'flashlamp-1', 'q-switch-1', 'flashlamp-2', 'q-switch-2',
            'camera-0', 'camera-1',
        ]

        sequence, channels = self.plan()
        lights = [
            (event['offset_us'], event['illumination_duration_us'])
            for event in sequence['events_per_sample']
            if event['illumination_output']
        ]
        self.assertEqual(lights, [(120, 0), (180, 0)])

        # At 25%, the leads are 296.25 and 296.75 µs before rounding.
        # Lamp 2 sets the common pre-roll of 207.5 µs.
        self.assertEqual(channels[0], [30.25e-6, 60.25e-6])
        self.assertEqual(channels[1], [326.25e-6, 436.75e-6])
        self.assertEqual(channels[2], [0, 40.25e-6])
        self.assertEqual(channels[3], [297e-6, 327e-6])
        self.assertEqual(
            channels[4],
            [207.5e-6, 208.5e-6, 367.5e-6, 368.5e-6],
        )
        self.assertEqual(channels[5], channels[4])

        sync['trigger'] = ['rising']
        capture.update(timing='hardware', repetition_frequency_hz=None)
        with self.assertRaisesRegex(ProjectError, r'allow 207\.5'):
            self.plan(trigger_delay_us=207.25)
        _, triggered = self.plan(trigger_delay_us=207.5)
        self.assertEqual(triggered, channels)
        _, triggered = self.plan(trigger_delay_us=300)
        self.assertEqual(triggered[2], [92.5e-6, 132.75e-6])
