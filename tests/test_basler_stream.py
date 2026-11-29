import copy
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import yaml

from opencapture.acquisition import AcquisitionController, StreamEvent
from opencapture.acquisition_hardware import BaslerStream
from opencapture.dataset import read_frame
from opencapture.experiment import load_experiment
from opencapture.simulated_acquisition import SimulatedDevices
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


class Feature:
    def __init__(self, value=None, choices=()):
        self.Value = value
        self.Symbolics = choices

    def SetValue(self, value):
        if self.Symbolics and value not in self.Symbolics:
            raise ValueError(f'Unsupported value {value}')
        self.Value = value


class BaslerStreamTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Mock()
        self.camera = Mock()
        self.sdk.InstantCamera.return_value = self.camera
        factory = self.sdk.TlFactory.GetInstance.return_value
        other = Mock()
        other.GetSerialNumber.return_value = 'other'
        self.info = Mock()
        self.info.GetSerialNumber.return_value = '123'
        factory.EnumerateDevices.return_value = [other, self.info]
        self.factory = factory

        for name in (
            'ExposureAuto', 'ExposureMode', 'AcquisitionMode', 'ExposureTime',
            'PixelFormat', 'TriggerSource', 'TriggerActivation', 'TriggerMode',
            'CounterSelector', 'CounterEventSource', 'CounterEventActivation',
            'CounterValue', 'ChunkModeActive', 'ChunkSelector', 'ChunkEnable',
        ):
            setattr(self.camera, name, Feature())
        self.camera.TriggerSelector = Feature('FrameStart', ['FrameStart'])
        self.camera.CounterValue.Value = 20
        self.camera.CounterStatus = Feature('CounterActive')
        self.camera.CanWaitForFrameTriggerReady.return_value = True
        self.camera.WaitForFrameTriggerReady.return_value = True
        self.camera.GetNodeMap.return_value.GetNode.return_value = None
        self.camera.IsCameraDeviceRemoved.return_value = False
        self.assignment = {
            'alias': 'cam7',
            'serial': '123',
            'pixel_format': 'Mono12',
            'trigger_input': 'Line2',
            'exposure_us': 380,
            'trigger_edge': 'rising',
        }

    def open(self):
        stream = BaslerStream(self.assignment, ('A', 'B'), self.sdk)
        self.addCleanup(stream.close)
        return stream

    def test_serial_configuration_counter_alignment_and_late_frame(self):
        stream = self.open()
        stream.arm()
        self.factory.CreateDevice.assert_called_once_with(self.info)
        self.assertEqual(self.camera.TriggerSource.Value, 'Line2')
        self.assertEqual(self.camera.TriggerMode.Value, 'On')
        self.assertFalse(stream.diagnostics['overtrigger_supported'])

        result = Mock()
        result.GrabSucceeded.return_value = True
        result.Array = np.array([[0, 4095]], dtype=np.uint16)
        result.GetNumberOfSkippedImages.return_value = 0
        result.GetBlockID.return_value = 73
        result.GetTimeStamp.return_value = 121000
        result.ChunkCounterSelector = Feature('Counter1')
        result.ChunkCounterValue = Feature(21)
        self.camera.RetrieveResult.return_value = nullcontext(result)
        self.camera.CounterValue.Value = 21
        ready = self.camera.GetGrabResultWaitObject.return_value.Wait
        ready.side_effect = [False, True, False]

        stream.finish()
        self.assertIsNone(stream.read())
        frame = stream.read()
        self.assertEqual((frame.sample, frame.role), (None, None))
        self.assertTrue(stream.requires_complete_sequence)
        self.assertEqual((frame.device_frame_id, frame.device_timestamp_ticks), (73, 121000))
        result.Array[0, 1] = 0
        self.assertEqual(frame.pixels[0, 1], 4095)
        self.assertIs(stream.read(), StreamEvent.DRAINED)

    def test_grab_metadata_failure_preserves_unpaired_pixels(self):
        stream = self.open()
        stream.arm()
        for getter in ('GetBlockID', 'GetTimeStamp', 'GetNumberOfSkippedImages'):
            with self.subTest(getter=getter):
                result = Mock()
                result.Array = np.array([[7, 4095]], dtype=np.uint16)
                result.GetBlockID.return_value = 73
                result.GetTimeStamp.return_value = 121000
                getattr(result, getter).side_effect = OSError('metadata unavailable')
                self.camera.RetrieveResult.return_value = nullcontext(result)

                frame = stream.read()
                result.Array.fill(0)
                self.assertEqual(frame.pixels.tolist(), [[7, 4095]])
                self.assertIsNone(frame.sample)
                self.assertIsNone(frame.role)
                self.assertIn('metadata unavailable', frame.timing_error)
                self.assertIs(stream.read_event(), StreamEvent.OVERFLOW)
                if getter != 'GetBlockID':
                    self.assertEqual(frame.device_frame_id, 73)

    def test_cutoff_reconciles_previously_observed_input_edges(self):
        for transferred in (True, False):
            with self.subTest(transferred=transferred):
                self.camera.CounterValue.Value = 20
                stream = self.open()
                stream.arm()
                stream.finish()
                self.camera.CounterValue.Value = 21
                ready = self.camera.GetGrabResultWaitObject.return_value.Wait
                ready.return_value = False
                self.assertIsNone(stream.read())
                stream.stop_accepting_triggers()

                self.camera.CounterValue.Value = 100
                if transferred:
                    result = Mock()
                    result.Array = np.array([[4095]], dtype=np.uint16)
                    result.ChunkCounterValue.Value = 21
                    result.GetNumberOfSkippedImages.return_value = 0
                    self.camera.RetrieveResult.return_value = nullcontext(result)
                    ready.return_value = True
                    self.assertEqual(stream.read().pixels.tolist(), [[4095]])

                ready.return_value = False
                stream.finish_deadline = 0
                self.assertIs(stream.read(), StreamEvent.DRAINED)
                expected = None if transferred else StreamEvent.INPUT_GAP
                self.assertIs(stream.read_event(), expected)
                stream.close()

    def test_trigger_window_contains_midpoint_under_variable_clock_rate(self):
        stream = self.open()
        stream.assignment['profile'] = {
            'triggerDelayUs': 0,
            'triggerJitterUs': 0,
            'clockDriftPpm': 100,
        }
        stream.clock_anchor = (0, 0, 0)
        stream.adapter.timestamp_latch = Mock(
            return_value=(2_000_000_000, 2_000_000_000, 2_000_000),
        )

        for ticks in (999_900, 1_000_100):
            early, late = stream._trigger_window(ticks)
            self.assertLessEqual(early, 1_000_000_000)
            self.assertGreaterEqual(late, 1_000_000_000)

        del stream.assignment['profile']['clockDriftPpm']
        with self.assertRaisesRegex(RuntimeError, 'clock rate bound'):
            stream._trigger_window(1_000_000)

    def test_trigger_window_includes_both_fractional_tick_extremes(self):
        stream = self.open()
        stream.assignment['profile'] = {
            'triggerDelayUs': 0,
            'triggerJitterUs': 0,
            'clockDriftPpm': 0,
        }
        for latch_phase, exposure_phase in ((900, 50), (50, 900)):
            with self.subTest(latch_phase=latch_phase):
                stream.clock_anchor = latch_phase, latch_phase, 0
                end = 10_000 + latch_phase
                stream.adapter.timestamp_latch = Mock(return_value=(end, end, 10))

                early, late = stream._trigger_window(5)
                self.assertLessEqual(early, 5000 + exposure_phase)
                self.assertGreaterEqual(late, 5000 + exposure_phase)

    def test_frame_start_chunks_and_tail_without_live_counter(self):
        self.sdk.CameraEventHandler = object
        self.camera.CounterEventSource = Feature('FrameStart', ['FrameStart'])
        self.camera.EventSelector = Feature('ExposureEnd', ['FrameStartOvertrigger'])
        self.camera.EventNotification = Feature('Off', ['Off', 'On'])
        self.camera.GetNodeMap.return_value.GetNode.side_effect = {
            'EventSelector': self.camera.EventSelector,
        }.get
        del self.camera.CounterStatus
        del self.camera.CounterValue
        del self.camera.CounterEventActivation

        stream = BaslerStream(self.assignment, ('single_exposure',), self.sdk)
        self.addCleanup(stream.close)
        stream.arm()
        self.assertTrue(stream.requires_complete_sequence)
        self.assertTrue(stream.diagnostics['overtrigger_supported'])

        result = Mock()
        result.Array = np.array([[123]], dtype=np.uint16)
        result.GetNumberOfSkippedImages.return_value = 0
        result.ChunkCounterValue = Feature(81)
        self.camera.RetrieveResult.return_value = nullcontext(result)
        ready = self.camera.GetGrabResultWaitObject.return_value.Wait
        ready.side_effect = [False, False, True, True, False]

        with patch('opencapture.acquisition_hardware.time.monotonic') as clock:
            clock.return_value = 0.0
            stream.finish()
            self.assertIsNone(stream.read())

            clock.return_value = 1.2
            self.assertIsNone(stream.read())
            self.assertEqual(stream.read().pixels.tolist(), [[123]])
        result.ChunkCounterValue.Value = 83
        self.assertIsNone(stream.read().sample)
        self.assertIs(stream.read_event(), StreamEvent.OVERFLOW)
        stream.finish_deadline = 0
        self.assertIs(stream.read(), StreamEvent.DRAINED)

    def test_device_cutoff_preserves_buffered_results_despite_continuing_edges(self):
        stream = self.open()
        stream.arm()
        accepting = True
        buffered = [21, 22]
        result = Mock()
        result.GetNumberOfSkippedImages.return_value = 0
        result.Array = np.array([[1]], dtype=np.uint16)

        def stop_exposures():
            nonlocal accepting
            accepting = False

        def input_edge(_):
            if accepting:
                buffered.append(self.camera.CounterValue.Value + 1)
            self.camera.CounterValue.Value += 1
            return bool(buffered)

        def retrieve(*args):
            result.ChunkCounterValue.Value = buffered.pop(0)
            return nullcontext(result)

        self.camera.AcquisitionStop.Execute.side_effect = stop_exposures
        self.camera.GetGrabResultWaitObject.return_value.Wait.side_effect = input_edge
        self.camera.RetrieveResult.side_effect = retrieve

        stream.stop_accepting_triggers()
        stream.finish()
        self.assertIsNotNone(stream.read().pixels)
        self.assertIsNotNone(stream.read().pixels)
        self.camera.StopGrabbing.assert_not_called()

        stream.finish_deadline = 0
        self.assertIs(stream.read(), StreamEvent.DRAINED)
        self.camera.AcquisitionStop.Execute.assert_called_once()
        self.camera.StopGrabbing.assert_not_called()
        stream.close()
        self.camera.StopGrabbing.assert_called_once()

    def check_stalled_camera_operation(self, operation):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        document = experiment_document()
        document['destination']['folder'] = ''
        samples = 1000 if operation == 'latch' else 1
        document['capture'].update(mode='single_exposure', samples=samples)
        peer = copy.deepcopy(document['cameras'][0])
        document['cameras'][0]['alias'] = 'cam0'
        document['cameras'].append({**peer, 'serial': '123'})
        document['opensync']['outputs'][2] = 'camera-0'
        experiment = root / 'plan.yaml'
        experiment.write_text(yaml.safe_dump(document), encoding='utf-8')
        plan = load_experiment(experiment, {'projects': root})

        entered = threading.Event()
        release = threading.Event()
        stopped = threading.Event()

        def stall(*args):
            entered.set()
            if not release.wait(15):
                raise RuntimeError('The fixture did not release the camera.')

        sdk = self.sdk
        calls = {
            'save': sdk.FeaturePersistence.Save,
            'restore': sdk.FeaturePersistence.Load,
            'stop': self.camera.StopGrabbing,
            'cutoff': self.camera.AcquisitionStop.Execute,
            'latch': self.camera.TimestampLatch.Execute,
        }
        calls[operation].side_effect = stall
        if operation == 'restore':
            self.camera.ExposureMode.SetValue = Mock(side_effect=OSError('feature failed'))
        self.camera.IsGrabbing.side_effect = lambda: self.camera.StartGrabbing.called
        self.camera.GetGrabResultWaitObject.return_value.Wait.return_value = False
        if operation == 'latch':
            self.camera.TimestampLatchValue.Value = 3
            result = Mock()
            result.Array = np.array([[73]], dtype=np.uint8)
            result.GetBlockID.return_value = 1
            result.GetTimeStamp.return_value = 2
            result.GetNumberOfSkippedImages.return_value = 0
            result.ChunkCounterValue.Value = 21
            self.camera.RetrieveResult.return_value = nullcontext(result)
            self.camera.GetGrabResultWaitObject.return_value.Wait.side_effect = (
                lambda _: not self.camera.RetrieveResult.called
            )

        class PartialRig(SimulatedDevices):
            def program_until_stopped(self, resolved, cancelled):
                self.cancelled = cancelled
                self.program(resolved)

            def open_camera(self, assignment):
                if assignment['serial'] == '123':
                    stream = BaslerStream(
                        assignment,
                        self.roles,
                        sdk,
                        cancel_preparation=self.cancelled,
                    )
                    if operation == 'latch':
                        stream.clock_anchor = (0, 0, 1)
                        stream.assignment['profile'].update(triggerJitterUs=0, triggerDelayUs=0)
                    return stream

                peer = super().open_camera(assignment)
                if operation in ('cutoff', 'latch'):
                    read = peer.read
                    peer.read = lambda: read() if peer.finishing else None
                return peer

            def disarm_sequence(self):
                if operation == 'cutoff':
                    raise OSError('OpenSync clock disable unconfirmed')

            def stop(self):
                super().stop()
                # The healthy peer has one exposure waiting for transfer.
                self.edges = self.illuminated = 1
                stopped.set()

        controller = AcquisitionController(
            {'projects': root},
            PartialRig,
            root / 'host.lock',
            start_timeout=0.5,
            drain_timeout=0.2,
        )
        controller.start('blocked-sdk', plan)
        try:
            self.assertTrue(entered.wait(8))
            if operation in ('save', 'latch'):
                controller.stop('blocked-sdk')
            with controller.condition:
                finalized = controller.condition.wait_for(
                    lambda: controller.snapshot('blocked-sdk').state == 'Finalized',
                    timeout=5,
                )
            self.assertTrue(finalized)

            final = controller.snapshot('blocked-sdk')
            self.assertEqual(final.outcome, 'failure')
            self.assertTrue(final.cleanup_required)
            healthy = next(camera for camera in final.cameras if camera.slot == 'cam0')
            self.assertEqual(healthy.saved, 1, final)
            if operation in ('cutoff', 'latch'):
                pending = 'frame read' if operation == 'latch' else 'trigger cutoff'
                self.assertIn(pending + ' still pending', ' '.join(final.faults))
                folder = Path(final.output_directory)
                self.assertEqual(len(list((folder / 'images/cam0').glob('*.tif'))), 1)
                self.camera.Close.assert_not_called()
            if operation == 'latch':
                self.assertTrue(stopped.is_set())

            if operation == 'restore':
                self.assertIn('feature failed', ' '.join(final.faults))
            with self.assertRaisesRegex(ProjectError, 'busy'):
                controller.start('other', plan)
            with self.assertRaisesRegex(ProjectError, 'pending'):
                controller.retry_cleanup('blocked-sdk')
        finally:
            release.set()
            controller.retry_cleanup('blocked-sdk')

        self.assertFalse(controller.host.is_locked)
        calls[operation].assert_called_once()
        self.camera.Close.assert_called_once()
        if operation == 'save':
            self.camera.StartGrabbing.assert_not_called()
        if operation == 'latch':
            (original,) = (folder / 'images/cam7').glob('unpaired_*.tif')
            self.assertEqual(read_frame(original).tolist(), [[73]])

    def test_second_camera_snapshot_can_stall_during_stop(self):
        self.check_stalled_camera_operation('save')

    def test_partial_setup_failure_restores_camera_under_bounded_cleanup(self):
        self.check_stalled_camera_operation('restore')

    def test_stalled_stop_grabbing_allows_peer_drain_and_cleanup_retry(self):
        self.check_stalled_camera_operation('stop')

    def test_stalled_acquisition_stop_preserves_peer_and_reserves_host(self):
        self.check_stalled_camera_operation('cutoff')

    def test_stalled_timestamp_latch_preserves_peer_and_inflight_pixels(self):
        self.check_stalled_camera_operation('latch')

    def test_frame_start_counter_cannot_identify_ab_roles(self):
        self.camera.CounterEventSource = Feature('FrameStart', ['FrameStart'])
        with self.assertRaisesRegex(RuntimeError, 'Double Exposure.*Line2'):
            self.open().arm()

        self.camera.StartGrabbing.assert_not_called()

    def pair_stream(self, spacing, frequency):
        capture = {
            'samples': 2,
            'interframe_us': spacing,
            'repetition_frequency_hz': frequency,
        }
        self.assignment['profile'] = {
            'triggerDelayUs': 0,
            'triggerJitterUs': 1,
            'clockDriftPpm': 100,
        }
        self.camera.GetNodeMap.return_value.GetNode.side_effect = {
            'GevTimestampTickFrequency': Feature(1_000_000),
        }.get
        stream = BaslerStream(
            self.assignment,
            ('A', 'B'),
            self.sdk,
            capture,
            sync_period_ppm=100,
        )
        stream.adapter.timestamp_latch = Mock(return_value=(0, 0, 0))
        self.addCleanup(stream.close)
        return stream

    def test_qualified_clock_extremes_preserve_long_ab_pairs(self):
        stream = self.pair_stream(500_000, 0.5)
        stream.arm()
        # 500,000 us at the fastest/slowest allowed duration and
        # camera rate produces 500,100 or 499,900 ticks after rounding.
        samples = enumerate((1, 500_101, 2_000_001, 2_499_901), start=1)
        actual = [stream._pair_identity(edge, ticks) for edge, ticks in samples]
        self.assertEqual(actual, [(1, 'A'), (1, 'B'), (2, 'A'), (2, 'B')])

    def test_ambiguous_ab_cadence_is_rejected_before_grabbing(self):
        # Nominal gaps differ by 40 us, but their qualified ranges overlap.
        stream = self.pair_stream(499_980, 1)
        with self.assertRaisesRegex(RuntimeError, 'cannot distinguish'):
            stream.arm()

        self.camera.StartGrabbing.assert_not_called()

    def test_unsupported_setting_and_readiness(self):
        self.camera.TriggerSource = Feature('Line1', ['Line1'])
        with self.assertRaisesRegex(RuntimeError, '123.*TriggerSource=Line2'):
            stream = self.open()
            stream.arm()
        stream.close()
        self.camera.Close.assert_called_once()

        self.camera.TriggerSource = Feature('Line2')
        self.camera.WaitForFrameTriggerReady.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'readiness'):
            self.open().arm()
