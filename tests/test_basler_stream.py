import copy
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import yaml

from opencapture.acquisition.controller import AcquisitionController, StreamEvent
from opencapture.acquisition.simulated import SimulatedDevices
from opencapture.adapters.genicam import BaslerStream, GenICamAdapter
from opencapture.calibration.hardware import hardware_rig_factory
from opencapture.dataset import read_frame
from opencapture.experiment import load_experiment
from opencapture.host import capture_host_lock
from opencapture.validation import ProjectError
from tests.test_capture_adapters import SerialFixture
from tests.test_experiment import experiment_document


class Feature:
    def __init__(self, value=None, choices=()):
        self.Value = value
        self.Symbolics = choices

    def IsReadable(self):
        return True

    def SetValue(self, value):
        if self.Symbolics and value not in self.Symbolics:
            raise ValueError(f'Unsupported value {value}')
        self.Value = value


class UnreadableSelector:
    def IsReadable(self):
        return False

    @property
    def Symbolics(self):
        raise AssertionError('Cannot read selector choices.')


class BaslerStreamTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Mock()
        self.camera = Mock()
        self.camera.IsGrabbing.side_effect = lambda: (
            self.camera.StartGrabbing.call_count
            > self.camera.StopGrabbing.call_count
        )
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
        self.camera.PixelFormat.Symbolics = ('Mono8', 'Mono10', 'Mono12')
        for name in ('Width', 'Height', 'OffsetX', 'OffsetY'):
            node = Feature(0)
            node.Min = 0 if name.startswith('Offset') else 1
            node.Max = 64
            node.Inc = 1
            setattr(self.camera, name, node)

        self.camera.TriggerSelector = Feature('FrameStart', ['FrameStart'])
        self.camera.CounterValue.Value = 20
        self.camera.CounterStatus = Feature('CounterActive')
        self.camera.CanWaitForFrameTriggerReady.return_value = True
        self.camera.WaitForFrameTriggerReady.return_value = True
        self.camera.GetGrabResultWaitObject.return_value.Wait.return_value = False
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

    def binning_nodes(self, *, sensor=True):
        camera = self.camera
        stages = {}
        for name in (('Region1', 'Sensor') if sensor else ('Region1',)):
            stages[name] = {
                'BinningHorizontal': Feature(1),
                'BinningVertical': Feature(1),
            }
        for axis in ('Horizontal', 'Vertical'):
            stages['Region1'][f'Binning{axis}Mode'] = Feature('Sum')

        selector = Feature('Region1', tuple(stages))
        gain = Feature(2)
        gain.Min, gain.Max, gain.Inc = 0, 12, 0.1
        nodes = {'GainAuto': Feature('Continuous'), 'Gain': gain}
        nodes['BinningSelector'] = selector if sensor else UnreadableSelector()

        def get_node(name):
            return nodes.get(name, stages[selector.Value].get(name))

        camera.GetNodeMap.return_value.GetNode.side_effect = get_node

        class Size(Feature):
            Min = Inc = 1

            def __init__(self, axis):
                super().__init__(40)
                self.axis = axis

            @property
            def Max(self):
                size = 64
                for stage in stages.values():
                    size //= stage[self.axis].Value
                return size

        camera.Width = Size('BinningHorizontal')
        camera.Height = Size('BinningVertical')
        camera.OffsetX.Value = 8
        return nodes, stages

    def assert_no_binning_lookups(self):
        lookup = self.camera.GetNodeMap.return_value.GetNode
        names = [call.args[0] for call in lookup.call_args_list]
        self.assertFalse(any(name.startswith('Binning') for name in names))

    def enable_sensor(self):
        self.assignment.update(
            profile={'sensorBinning': True},
            sensor_binning=True,
        )

    def test_sensor_sum_then_unbinned_capture(self):
        nodes, stages = self.binning_nodes()
        sensor = stages['Sensor']
        for axis in ('Horizontal', 'Vertical'):
            sensor[f'Binning{axis}Mode'] = Feature('Average')

        self.enable_sensor()
        self.assignment.update(gain_db=4.25)
        stream = self.open()
        stream.arm()
        self.assertEqual(nodes['BinningSelector'].Value, 'Sensor')
        self.assertEqual(self.camera.Width.Value, 32)
        self.assertEqual(self.camera.Height.Value, 32)
        self.assertEqual(self.camera.OffsetX.Value, 0)
        self.assertEqual(nodes['GainAuto'].Value, 'Off')
        self.assertEqual(nodes['Gain'].Value, 4.25)
        self.assertEqual(self.camera.PixelFormat.Value, 'Mono12')
        for axis in ('BinningHorizontal', 'BinningVertical'):
            self.assertEqual(sensor[axis].Value, 2)
            self.assertEqual(sensor[axis + 'Mode'].Value, 'Sum')
            self.assertEqual(stages['Region1'][axis].Value, 1)

        stream.close()
        for axis in ('BinningHorizontal', 'BinningVertical'):
            self.assertEqual(sensor[axis].Value, 1)

        self.camera.GetNodeMap.return_value.GetNode.reset_mock()
        nodes['BinningSelector'] = UnreadableSelector()
        self.assignment['sensor_binning'] = False
        stream = self.open()
        stream.arm()
        self.assertEqual(self.camera.Width.Value, 64)
        self.assertEqual(self.camera.Height.Value, 64)
        stream.close()
        self.assert_no_binning_lookups()

    def test_rejected_gain_without_binning(self):
        nodes, _ = self.binning_nodes(sensor=False)
        adapter = GenICamAdapter()
        adapter.camera = self.camera
        self.assignment['gain_db'] = 2.03
        with patch.object(nodes['Gain'], 'SetValue'):
            adapter.configure_output(self.assignment)
            self.assignment['gain_db'] = 3
            with self.assertRaisesRegex(RuntimeError, 'cam7.*Gain.*read back'):
                adapter.configure_output(self.assignment)

        self.assignment['gain_db'] = 13
        with self.assertRaisesRegex(RuntimeError, 'cam7.*Gain.*outside'):
            adapter.configure_output(self.assignment)
        self.assert_no_binning_lookups()

    def test_unsupported_request_is_rejected_before_open(self):
        self.assignment.update(
            profile={'sensorBinning': False},
            sensor_binning=True,
        )
        with self.assertRaisesRegex(ProjectError, 'cam7.*Sensor Binning'):
            self.open().arm()
        self.factory.EnumerateDevices.assert_not_called()

    def test_unavailable_sensor_never_uses_other_stage(self):
        nodes, _ = self.binning_nodes(sensor=False)
        self.enable_sensor()
        unavailable = UnreadableSelector()
        unavailable.IsAvailable = lambda: False
        unavailable.IsReadable = lambda: True
        for selector in (
            None,
            UnreadableSelector(),
            unavailable,
            Feature('Region1', ('Region1',)),
        ):
            nodes['BinningSelector'] = selector
            stream = self.open()
            message = 'cam7.*123.*Sensor Binning.*unavailable'
            with self.assertRaisesRegex(RuntimeError, message):
                stream.arm()
            stream.close()

        self.camera.StartGrabbing.assert_not_called()
        lookup = self.camera.GetNodeMap.return_value.GetNode
        names = [call.args[0] for call in lookup.call_args_list]
        self.assertNotIn('BinningHorizontal', names)

    def test_partial_change_and_failed_reset_can_retry(self):
        _, stages = self.binning_nodes()
        self.enable_sensor()
        horizontal = stages['Sensor']['BinningHorizontal']
        vertical = stages['Sensor']['BinningVertical']
        stream = self.open()
        with (
            patch.object(vertical, 'SetValue', side_effect=OSError('write')),
            self.assertRaisesRegex(RuntimeError, 'cam7.*Vertical.*write'),
        ):
            stream.arm()
        self.assertEqual(horizontal.Value, 2)
        self.camera.StartGrabbing.assert_not_called()

        with (
            patch.object(horizontal, 'SetValue'),
            self.assertRaisesRegex(RuntimeError, '123.*restore 1×1'),
        ):
            stream.close()
        stream.close()
        self.assertEqual((horizontal.Value, vertical.Value), (1, 1))

    def test_output_changes_cannot_silently_disable_binning(self):
        _, stages = self.binning_nodes()
        self.enable_sensor()
        sensor = stages['Sensor']
        feature = self.camera.PixelFormat

        def set_format(value):
            feature.Value = value
            sensor['BinningVertical'].Value = 1

        stream = self.open()
        with (
            patch.object(feature, 'SetValue', set_format),
            self.assertRaisesRegex(RuntimeError, 'cam7.*Vertical.*read back'),
        ):
            stream.arm()
        stream.close()
        self.assertEqual(sensor['BinningHorizontal'].Value, 1)
        self.camera.StartGrabbing.assert_not_called()

    def test_binned_roi_failure_restores_both_axes(self):
        _, stages = self.binning_nodes()
        self.enable_sensor()
        self.assignment['roi'] = {
            'xStart': 4, 'yStart': 1, 'xEnd': 33, 'yEnd': 9,
        }
        stream = self.open()
        with self.assertRaisesRegex(RuntimeError, 'cam7.*X end exceeds 32'):
            stream.arm()
        stream.close()
        self.camera.StartGrabbing.assert_not_called()
        for axis in ('BinningHorizontal', 'BinningVertical'):
            self.assertEqual(stages['Sensor'][axis].Value, 1)

    def test_camera_increments_readback_and_full_frame(self):
        self.camera.Width.Min = 4
        self.camera.Width.Inc = 3
        self.camera.OffsetX.Inc = 2
        self.assignment['roi'] = {
            'xStart': 2, 'yStart': 1, 'xEnd': 9, 'yEnd': 6,
        }
        stream = self.open()
        stream.arm()
        self.assertEqual(stream.frame_size_bytes(), 7 * 5 * 2)
        self.assertEqual(self.camera.OffsetX.Value, 2)
        stream.close()

        del self.assignment['roi']
        self.assignment['pixel_format'] = 'Mono8'
        stream = self.open()
        stream.arm()
        self.assertEqual(stream.frame_size_bytes(), 64 * 64)
        self.assertEqual(self.camera.OffsetX.Value, 0)
        self.assertEqual(self.camera.OffsetY.Value, 0)

    def test_idle_check_restores_existing_crop_and_format(self):
        camera = self.camera

        class Width(Feature):
            Min = 2
            Inc = 2

            @property
            def Max(self):
                return 40 - camera.OffsetX.Value

        camera.Width = Width(16)
        camera.OffsetX.Value = 6
        camera.Height.Value = 32
        camera.PixelFormat.Value = 'Mono8'
        names = ('Width', 'Height', 'OffsetX', 'OffsetY', 'PixelFormat')

        def settings():
            return [getattr(camera, name).Value for name in names]

        original = settings()

        def restore(*args):
            for name, value in zip(names, original):
                getattr(camera, name).SetValue(value)

        self.sdk.FeaturePersistence.Load.side_effect = restore
        self.enterContext(patch(
            'opencapture.adapters.genicam._pylon', return_value=self.sdk,
        ))
        adapter = GenICamAdapter()
        with adapter.open(self.assignment):
            adapter.configure_output(self.assignment)
            self.assertEqual(settings(), [40, 64, 0, 0, 'Mono12'])
        self.assertEqual(settings(), original)

        self.assignment['roi'] = {
            'xStart': 1, 'yStart': 1, 'xEnd': 6, 'yEnd': 4,
        }
        with self.assertRaisesRegex(RuntimeError, 'cam7.*Width'):
            with adapter.open(self.assignment):
                adapter.configure_output(self.assignment)
        self.assertEqual(settings(), original)
        camera.StartGrabbing.assert_not_called()
        camera.GrabOne.assert_not_called()

    def test_reject_unavailable_and_silently_changed_features(self):
        self.camera.PixelFormat.Symbolics = ('Mono8', 'Mono12Packed')
        with self.assertRaisesRegex(RuntimeError, 'cam7.*Bit depth.*Mono12'):
            self.open().arm()

        self.camera.PixelFormat.Symbolics = ('Mono12',)
        self.assignment['roi'] = {
            'xStart': 3, 'yStart': 1, 'xEnd': 11, 'yEnd': 6,
        }
        self.camera.OffsetX.Inc = 2
        with self.assertRaisesRegex(RuntimeError, 'cam7.*OffsetX.*steps'):
            self.open().arm()

        self.camera.OffsetX.Inc = 1
        self.camera.Width.Value = 7
        with patch.object(self.camera.Width, 'SetValue'):
            with self.assertRaisesRegex(RuntimeError, 'cam7.*Width.*read back'):
                self.open().arm()
        self.camera.StartGrabbing.assert_not_called()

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
        self.assertEqual((frame.sample, frame.role), (1, 'A'))
        self.assertTrue(stream.requires_complete_sequence)
        self.assertEqual((frame.device_frame_id, frame.device_timestamp_ticks), (73, 121000))
        result.Array[0, 1] = 0
        self.assertEqual(frame.pixels[0, 1], 4095)
        self.assertIs(stream.read(), StreamEvent.DRAINED)

    def test_missing_timestamps_do_not_change_frame_order(self):
        stream = self.open()
        stream.arm()
        result = Mock()
        result.Array = np.array([[7, 4095]], dtype=np.uint16)
        result.GetBlockID.return_value = 73
        result.GetTimeStamp.side_effect = OSError('timestamp unavailable')
        result.GetNumberOfSkippedImages.return_value = 0
        result.ChunkCounterValue = Feature(21)
        self.camera.RetrieveResult.return_value = nullcontext(result)
        self.camera.GetGrabResultWaitObject.return_value.Wait.return_value = True

        frame = stream.read()
        self.assertEqual((frame.sample, frame.role), (1, 'A'))
        self.assertIsNone(frame.device_timestamp_ticks)
        self.assertIsNone(stream.read_event())

        result.GetNumberOfSkippedImages.side_effect = OSError('counter unavailable')
        frame = stream.read()
        result.Array.fill(0)
        self.assertEqual(frame.pixels.tolist(), [[7, 4095]])
        self.assertIsNone(frame.sample)
        self.assertIsNone(frame.role)
        self.assertIs(stream.read_event(), StreamEvent.OVERFLOW)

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

        with patch('opencapture.adapters.genicam.time.monotonic') as clock:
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
        samples = 1000 if operation == 'retrieve' else 1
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
            'retrieve': self.camera.RetrieveResult,
        }
        calls[operation].side_effect = stall
        if operation == 'restore':
            self.camera.ExposureMode.SetValue = Mock(side_effect=OSError('feature failed'))
        self.camera.GetGrabResultWaitObject.return_value.Wait.return_value = False
        if operation == 'retrieve':
            result = Mock()
            result.Array = np.array([[73]], dtype=np.uint8)
            result.GetBlockID.return_value = 1
            result.GetTimeStamp.return_value = 2
            result.GetNumberOfSkippedImages.return_value = 0
            result.ChunkCounterValue.Value = 21
            def retrieve(*args):
                stall()
                return nullcontext(result)

            self.camera.RetrieveResult.side_effect = retrieve

        class PartialRig(SimulatedDevices):
            def program_until_stopped(self, resolved, cancelled):
                self.cancelled = cancelled
                self.program(resolved)

            def start(rig):
                super().start()
                if operation == 'retrieve':
                    ready = self.camera.GetGrabResultWaitObject.return_value.Wait
                    ready.side_effect = lambda _: not self.camera.RetrieveResult.called

            def open_camera(self, assignment):
                if assignment['serial'] == '123':
                    stream = BaslerStream(
                        assignment,
                        self.roles,
                        sdk,
                        cancel_preparation=self.cancelled,
                    )
                    return stream

                peer = super().open_camera(assignment)
                if operation in ('cutoff', 'retrieve'):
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
            focus_preview=True,
            start_timeout=0.5,
            drain_timeout=0.2,
        )
        controller.start('blocked-sdk', plan)
        try:
            self.assertTrue(entered.wait(8))
            if operation in ('save', 'retrieve'):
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
            if operation in ('cutoff', 'retrieve'):
                pending = 'frame read' if operation == 'retrieve' else 'trigger cutoff'
                self.assertIn(pending + ' still pending', ' '.join(final.faults))
                folder = Path(final.output_directory)
                self.assertEqual(len(list((folder / 'images/cam0').glob('*.tif'))), 1)
                self.camera.Close.assert_not_called()
            if operation == 'retrieve':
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
        if operation == 'retrieve':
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

    def test_stalled_grab_preserves_peer_and_inflight_pixels(self):
        self.check_stalled_camera_operation('retrieve')

    def test_frame_start_counter_supports_ab_when_overtrigger_events_exist(self):
        self.sdk.CameraEventHandler = object
        self.camera.CounterEventSource = Feature('FrameStart', ['FrameStart'])
        self.camera.EventSelector = Feature('ExposureEnd', ['FrameStartOvertrigger'])
        self.camera.EventNotification = Feature('Off', ['Off', 'On'])
        self.camera.GetNodeMap.return_value.GetNode.side_effect = {
            'EventSelector': self.camera.EventSelector,
        }.get

        stream = self.open()
        stream.arm()
        self.assertTrue(stream.frame_start_counter)
        self.assertTrue(stream.requires_complete_sequence)
        self.assertTrue(stream.diagnostics['overtrigger_supported'])

    def test_callback_cleanup_retries_before_releasing_camera(self):
        self.sdk.CameraEventHandler = object
        self.camera.EventSelector = Feature('FrameStartOvertrigger')
        self.camera.EventSelector.Symbolics = ['FrameStartOvertrigger']
        self.camera.GetNodeMap.return_value.GetNode.side_effect = {
            'EventSelector': self.camera.EventSelector,
        }.get

        for borrowed in (False, True):
            with self.subTest(borrowed=borrowed):
                self.camera.reset_mock()
                self.sdk.FeaturePersistence.Load.reset_mock()
                self.camera.EventNotification = Feature('Off')
                stream = BaslerStream(
                    self.assignment,
                    ('A', 'B'),
                    self.sdk,
                    camera=self.camera if borrowed else None,
                )
                self.addCleanup(stream.close)
                if borrowed:
                    # Fail after registration but before StartGrabbing.
                    self.camera.EventNotification.Symbolics = ['Off']
                    with self.assertRaisesRegex(RuntimeError, 'EventNotification'):
                        stream.arm()
                else:
                    stream.arm()
                    reading = stream.begin_read()

                register = self.camera.RegisterCameraEventHandler
                handler, node = register.call_args.args[:2]
                unregister = self.camera.DeregisterCameraEventHandler
                unregister.side_effect = [False, True]
                with self.assertRaisesRegex(RuntimeError, 'handler removal'):
                    stream.close()

                if not borrowed:
                    self.assertTrue(reading.done())
                    self.camera.StopGrabbing.assert_called_once()
                self.assertIs(stream.handler, handler)
                self.assertIs(stream.camera, self.camera)
                unregister.assert_called_once_with(handler, node)
                self.sdk.FeaturePersistence.Load.assert_not_called()
                self.camera.Close.assert_not_called()

                stream.close()
                stream.close()
                self.assertEqual(unregister.call_count, 2)
                self.assertIsNone(stream.handler)
                self.assertIsNone(stream.camera)
                self.assertEqual(self.camera.Close.call_count, int(not borrowed))

    def test_calibration_uses_assigned_frame_start_stream_and_drains(self):
        self.check_calibration(sensor=True)

    def test_aca_calibration_never_looks_up_binning_nodes(self):
        self.check_calibration(sensor=False)
        self.assert_no_binning_lookups()

    def check_calibration(self, sensor):
        self.sdk.CameraEventHandler = object
        self.camera.CounterEventSource = Feature('FrameStart', ['FrameStart'])
        self.camera.EventSelector = Feature('FrameStartOvertrigger')
        self.camera.EventSelector.Symbolics = ['FrameStartOvertrigger']
        self.camera.EventNotification = Feature('Off')
        nodes, stages = self.binning_nodes(sensor=sensor)
        nodes['EventSelector'] = self.camera.EventSelector
        self.camera.PixelFormat.Value = 'Mono8'
        self.camera.ExposureTime.Value = 300
        self.camera.ExposureTime.Min = 10
        self.camera.ExposureTime.Max = 1000
        del self.camera.CounterValue
        del self.camera.CounterEventActivation

        port = SerialFixture()
        detected = {
            'id': 'opensync:S123',
            'identity': port.values['*IDN'],
            'port': 'COM5',
        }
        device = 'gentl:basler:123'
        workspace = {
            'project': {
                'cameras': [{'slot': 'cam0', 'deviceId': device, 'profileId': 'ace'}],
                'synchronizer': {
                    'deviceId': detected['id'],
                    'profileId': 'sync',
                    'outputs': ['diode-1', 'camera-0'] + ['unassigned'] * 6,
                },
            },
            'opensync': {
                'cameraDevices': [{'id': device, 'serial': '123'}],
                'cameraProfiles': [{
                    'id': 'ace',
                    'name': 'a2A1920-160umBAS' if sensor else 'acA2500-60um',
                    'adapter': 'genicam',
                    'triggerInput': 2,
                    'triggerTtlWidthUs': 100,
                    'bitDepths': ['Mono8', 'Mono10'],
                    'minGainDb': 0,
                    'maxGainDb': 12,
                    'sensorBinning': sensor,
                }],
                'devices': [{'id': detected['id'], 'serial': 'S123'}],
                'profiles': [{'id': 'sync', 'adapter': 'opensync'}],
            },
        }

        def restore(*args):
            self.camera.ExposureTime.SetValue(300)

        self.sdk.FeaturePersistence.Load.side_effect = restore

        def connect(*args, **kwargs):
            port.is_open = True
            return port

        self.enterContext(
            patch.dict(sys.modules, pypylon=SimpleNamespace(pylon=self.sdk))
        )
        self.enterContext(
            patch('opencapture.adapters.opensync.Serial', side_effect=connect)
        )
        self.enterContext(patch(
            'opencapture.adapters.opensync.scan_opensync',
            return_value=([detected], []),
        ))
        workspace['cameraFiles'] = {
            'cam0': {
                'exposureUs': 400,
                'bitDepth': 'Mono10',
                'gainDb': 3.5,
                'sensorBinning': sensor,
                'roi': {'xStart': 15, 'yStart': 15, 'xEnd': 16, 'yEnd': 16},
            },
        }
        rig = hardware_rig_factory()(workspace)
        rig.open()
        self.assertFalse(port.is_open)

        self.addCleanup(rig.close)
        result = Mock()
        result.GrabSucceeded.return_value = True
        result.Array = np.array([[500]], dtype=np.uint16)
        self.camera.GrabOne.return_value = nullcontext(result)
        self.assertEqual(rig.preview(device).getpixel((0, 0)), 500)
        self.assertEqual(self.camera.PixelFormat.Value, 'Mono10')
        self.assertEqual(nodes['Gain'].Value, 3.5)
        for stage in stages.values():
            self.assertEqual(stage['BinningHorizontal'].Value, 1)
        rig.start('timed', 5)
        if sensor:
            self.assertEqual(stages['Sensor']['BinningHorizontal'].Value, 2)
        self.assertEqual(self.camera.TriggerSource.Value, 'Line2')
        self.assertEqual(self.camera.WaitForFrameTriggerReady.call_count, 2)
        self.assertEqual(port.values[':PULS0:BCO'], '0')
        self.assertEqual(port.values[':PULS1:STAT'], '0')
        self.assertEqual(port.values[':PULS2:STAT'], '1')
        self.assertEqual(port.values[':PULS2:BUF'], 'ON,100US,OFF,0.044US')

        packets = []
        for count, pixel in ((81, 1023), (82, 500)):
            result = Mock()
            result.GrabSucceeded.return_value = True
            result.Array = np.array([[pixel]], dtype=np.uint16)
            result.GetNumberOfSkippedImages.return_value = 0
            result.ChunkCounterValue = Feature(count)
            packets.append(result)

        ready = self.camera.GetGrabResultWaitObject.return_value.Wait
        ready.side_effect = lambda timeout: bool(packets)
        self.camera.RetrieveResult.side_effect = (
            lambda *args: nullcontext(packets.pop(0))
        )

        identity, frames = rig.next_group()
        self.assertEqual(identity, '1/1')
        self.assertEqual(frames[device]['exposureUs'], 400)
        self.assertEqual(frames[device]['image'].getpixel((0, 0)), 1023)
        ((identity, frames),) = list(rig.finish_groups())
        self.assertEqual(identity, '1/2')
        self.assertEqual(frames[device]['image'].getpixel((0, 0)), 500)

        rig.stop()
        rig.stop()
        for stage in stages.values():
            self.assertEqual(stage['BinningHorizontal'].Value, 1)
            self.assertEqual(stage['BinningVertical'].Value, 1)
        self.assertFalse(port.is_open)
        self.assertEqual(self.camera.ExposureTime.Value, 300)
        self.camera.AcquisitionStop.Execute.assert_called_once()
        self.camera.DeregisterCameraEventHandler.assert_called_once()

        rig.start('triggered', 1)
        self.assertEqual(self.camera.ExposureTime.Value, 400)
        self.assertEqual(port.values[':PULS0:TRIG:MOD'], 'TRIG')
        result.ChunkCounterValue.SetValue(90)
        result.Array[0, 0] = 900
        packets.append(result)
        identity, frames = rig.next_group()
        self.assertEqual(identity, '2/1')
        self.assertEqual(frames[device]['image'].getpixel((0, 0)), 900)

        rig.close()
        self.assertEqual(self.camera.ExposureTime.Value, 300)
        self.assertFalse(port.is_open)

    def test_removed_camera_restores_same_serial_during_cleanup_retry(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        document = experiment_document()
        document['destination']['folder'] = ''
        document['capture'].update(mode='single_exposure', samples=1)
        document['cameras'][0]['serial'] = '123'
        path = root / 'plan.yaml'
        path.write_text(yaml.safe_dump(document), encoding='utf-8')
        plan = load_experiment(path, {'projects': root})

        camera = self.camera
        camera.IsOpen.return_value = True
        snapshots = []

        def save_settings(filename, nodes):
            snapshot = Path(filename)
            snapshot.write_text('saved-settings', encoding='utf-8')
            snapshots.append(snapshot)

        replacement = Mock()
        replacement.IsGrabbing.return_value = False
        replacement.IsOpen.return_value = True
        replacement_nodes = replacement.GetNodeMap.return_value

        def restore_settings(filename, nodes, validate):
            self.assertIs(nodes, replacement_nodes)
            self.assertTrue(validate)
            self.assertEqual(
                Path(filename).read_text(encoding='utf-8'), 'saved-settings',
            )

        self.sdk.FeaturePersistence.Save.side_effect = save_settings
        self.sdk.FeaturePersistence.Load.side_effect = restore_settings
        factory = self.factory
        sdk = self.sdk

        class DisconnectingRig(SimulatedDevices):
            def open_camera(self, assignment):
                return BaslerStream(assignment, self.roles, sdk)

            def start(self):
                super().start()
                camera.IsCameraDeviceRemoved.return_value = True
                camera.GetGrabResultWaitObject.side_effect = OSError('USB removed')
                factory.EnumerateDevices.return_value = []

        lock = root / 'host.lock'
        controller = AcquisitionController(
            {'projects': root},
            DisconnectingRig,
            lock,
            focus_preview=True,
            drain_timeout=0.15,
        )
        controller.start('disconnected', plan)
        final = controller.wait('disconnected')
        self.assertEqual(final.outcome, 'failure')
        self.assertTrue(final.cleanup_required)
        snapshot, = snapshots
        self.assertTrue(snapshot.is_file())
        self.camera.DestroyDevice.assert_called_once()
        self.sdk.FeaturePersistence.Load.assert_not_called()

        with self.assertRaisesRegex(ProjectError, 'busy'):
            controller.start('other', plan)

        fresh = Mock()
        fresh.GetSerialNumber.return_value = '123'
        other = Mock()
        other.GetSerialNumber.return_value = '124'
        factory.EnumerateDevices.return_value = [other, fresh]
        sdk.InstantCamera.return_value = replacement
        controller.retry_cleanup('disconnected')

        factory.CreateDevice.assert_called_with(fresh)
        replacement.Open.assert_called_once()
        sdk.FeaturePersistence.Load.assert_called_once()
        replacement.Close.assert_called_once()
        self.assertFalse(snapshot.exists())
        self.assertFalse(controller.snapshot('disconnected').cleanup_required)
        with capture_host_lock(lock) as ownership:
            self.assertTrue(ownership.is_locked)

    def test_restore_error_discards_handle_before_removal_flag_updates(self):
        stream = self.open()
        stream.arm()
        settings = self.sdk.FeaturePersistence
        settings.Load.side_effect = [OSError('USB link lost'), None]

        with self.assertRaisesRegex(RuntimeError, 'USB link lost'):
            stream.close()

        self.camera.DestroyDevice.assert_called_once()
        replacement = Mock()
        replacement.IsOpen.return_value = True
        replacement.IsGrabbing.return_value = False
        self.sdk.InstantCamera.return_value = replacement
        stream.close()

        replacement.Open.assert_called_once()
        self.assertEqual(settings.Load.call_count, 2)
        self.assertIs(
            settings.Load.call_args.args[1], replacement.GetNodeMap.return_value,
        )
        replacement.Close.assert_called_once()

    def test_readiness_recheck_rejects_pending_overtrigger(self):
        stream = self.open()
        stream.arm()
        stream.events.append(StreamEvent.OVERTRIGGER)

        with self.assertRaisesRegex(RuntimeError, 'reported overtrigger'):
            stream.verify_ready()

    def test_readiness_recheck_rejects_a_pre_arm_frame_or_edge(self):
        stream = self.open()
        stream.arm()

        ready = self.camera.GetGrabResultWaitObject.return_value.Wait
        ready.return_value = True
        with self.assertRaisesRegex(RuntimeError, 'trigger before capture start'):
            stream.verify_ready()

        ready.return_value = False
        self.camera.CounterValue.Value += 1
        with self.assertRaisesRegex(RuntimeError, 'trigger before capture start'):
            stream.verify_ready()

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
