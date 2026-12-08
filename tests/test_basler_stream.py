from unittest.mock import Mock

import numpy as np

from opencapture.adapters.camera import StreamEvent
from tests.fixtures.gentl_buffer import ImageBuffer
from tests.fixtures.gentl_camera import Feature, GenTLCameraFixture


class BaslerStreamTests(GenTLCameraFixture):
    def frame_start_camera(self):
        # The acA2500-60um reports FrameStart as its only counter source.
        # It exposes FrameStartOvertrigger but no CounterValue or CounterStatus.
        adapter, assignment = self.camera('A')
        device = self.devices['A']
        nodes = device.remote_device.node_map
        for name, value, choices in (
            ('TriggerSelector', 'FrameStart', ['FrameBurstStart', 'FrameStart']),
            ('CounterSelector', 'Counter1', ['Counter1', 'Counter2']),
            ('CounterEventSource', 'FrameStart', ['FrameStart']),
            ('ChunkSelector', 'Timestamp', ['Timestamp', 'CounterValue']),
            ('EventSelector', 'ExposureEnd', ['ExposureEnd', 'FrameStartOvertrigger']),
            ('AcquisitionStatusSelector', 'FrameTriggerWait', ['FrameTriggerWait']),
        ):
            feature = Feature(value)
            feature.symbolics = choices
            setattr(nodes, name, feature)

        nodes.ChunkModeActive = Feature(False)
        nodes.ChunkEnable = Feature(False)
        nodes.ChunkCounterValue = Feature(41)
        nodes.EventNotification = Feature('Off')
        nodes.AcquisitionStatus = Feature(True)
        nodes.PixelFormat.value = 'Mono8'
        nodes.PixelFormat.get_int_value = Mock(return_value=0x01080001)
        assignment.update(pixel_format='Mono8', exposure_us=300)
        device.remote_device.register_node_callback.return_value = 1

        return adapter, assignment, device

    def test_frame_start_pair_requires_remote_event_delivery(self):
        adapter, assignment, device = self.frame_start_camera()
        remote = device.remote_device
        remote.node_map.EventFrameStartOvertriggerData = Feature(0)
        for monitors in ({}, {remote: Mock(is_running=lambda: False)}):
            with self.subTest(monitors=monitors):
                device._module_event_monitor_thread_dict = monitors
                stream = adapter.create_stream(assignment, ('A', 'B'))
                try:
                    with self.assertRaisesRegex(ValueError, 'A/B trigger order'):
                        stream.arm()
                    self.assertFalse(
                        stream.diagnostics['overtrigger_supported']
                    )
                    device.start.assert_not_called()
                finally:
                    stream.close()

        stream = adapter.create_stream(assignment, ('single_exposure',))
        try:
            stream.arm()
            self.assertFalse(stream.diagnostics['overtrigger_supported'])
            self.assertEqual(remote.node_map.EventNotification.value, 'Off')
        finally:
            stream.close()

    def test_aca2500_frame_start_counter_without_live_input_count(self):
        adapter, assignment, device = self.frame_start_camera()
        nodes = device.remote_device.node_map
        device._module_event_monitor_thread_dict[device.remote_device] = (
            Mock(is_running=lambda: True)
        )
        stream = adapter.create_stream(assignment, ('A', 'B'))
        try:
            stream.arm()
            self.assertFalse(stream.identifies_trigger_edges)
            self.assertIsNone(stream.counted_input_edges())
            self.assertEqual(nodes.TriggerSource.value, 'Line1')
            self.assertEqual(nodes.TriggerMode.value, 'On')
            self.assertEqual(nodes.EventNotification.value, 'On')

            pixels = np.arange(6, dtype=np.uint8).reshape(2, 3)
            buffer = ImageBuffer(pixels, 7)
            device.try_fetch.return_value = buffer
            frame = stream.read()
            self.assertEqual((frame.sample, frame.role), (1, 'A'))
            self.assertEqual(frame.device_frame_id, 7)
            self.assertTrue(buffer.queued)
            np.testing.assert_array_equal(frame.pixels, pixels)

            registered = device.remote_device.register_node_callback.call_args
            registered.kwargs['callback'](nodes.EventSelector, None)
            self.assertIs(stream.read_event(), StreamEvent.OVERTRIGGER)
            stream.stop_accepting_triggers()
        finally:
            stream.close()

        self.assertEqual(nodes.EventNotification.value, 'Off')
        self.assertEqual(nodes.ChunkSelector.value, 'Timestamp')
        self.assertFalse(nodes.ChunkModeActive.value)
        self.assertEqual(nodes.TriggerMode.value, 'Off')
        device.remote_device.deregister_node_callback.assert_called_once_with(1)
        device.destroy.assert_called_once()
        self.assertTrue(self.producers[0].closed)
