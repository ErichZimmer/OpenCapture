import unittest
from contextlib import nullcontext
from unittest.mock import Mock

import numpy as np

from opencapture.acquisition import StreamEvent
from opencapture.acquisition_hardware import BaslerStream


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
        ready.side_effect = [False, True, True, False]

        stream.finish()
        self.assertIsNone(stream.read())
        self.assertIsNone(stream.read().sample)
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
        self.camera.StopGrabbing.assert_called_once()

    def test_frame_start_counter_cannot_identify_ab_roles(self):
        self.camera.CounterEventSource = Feature('FrameStart', ['FrameStart'])
        with self.assertRaisesRegex(RuntimeError, 'Double Exposure.*Line2'):
            self.open().arm()

        self.camera.StartGrabbing.assert_not_called()

    def test_ambiguous_ab_cadence_is_rejected_before_grabbing(self):
        capture = {'samples': 2, 'interframe_us': 500, 'repetition_frequency_hz': 1000}
        self.assignment['profile'] = {'triggerJitterUs': 2}
        self.camera.GetNodeMap.return_value.GetNode.side_effect = {
            'GevTimestampTickFrequency': Feature(1_000_000),
        }.get
        stream = BaslerStream(self.assignment, ('A', 'B'), self.sdk, capture)
        self.addCleanup(stream.close)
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
