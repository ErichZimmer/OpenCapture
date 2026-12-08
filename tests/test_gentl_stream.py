import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, Mock, PropertyMock, patch

import genicam
import numpy as np
from genicam import gentl

from opencapture.adapters.cti import install_cti
from opencapture.adapters.discovery import scan_genicam
from opencapture.adapters.registry import AdapterRegistry, selected_camera
from opencapture.experiment import camera_assignment, resolve_acquisition
from opencapture.projects.assignments import reconcile_camera_ids
from opencapture.user_state import UserState
from opencapture.validation import ProjectError
from tests.fixtures.gentl_buffer import ImageBuffer
from tests.fixtures.gentl_camera import Feature, GenTLCameraFixture
from tests.test_experiment import experiment_document


class GenTLStreamTests(GenTLCameraFixture):
    def test_independent_streams_stop_restore_and_reopen(self):
        frames = []
        with ExitStack() as stack:
            streams = []
            for serial in ('A', 'B'):
                adapter, assignment = self.camera(serial)
                stack.enter_context(adapter.open(assignment))
                adapter.configure_output(assignment)
                stream = adapter.create_stream(assignment, ('single_exposure',))
                stack.callback(stream.close)
                stream.arm()
                self.assertFalse(stream.identifies_trigger_edges)
                self.assertEqual(stream.frame_size_bytes(), 12)
                streams.append(stream)

            for value, stream in enumerate(streams, 1025):
                pixels = np.arange(value, value + 6, dtype=np.uint16).reshape(2, 3)
                buffer = ImageBuffer(pixels, 5, padding=3, offset=2)
                self.devices[stream.serial].try_fetch.return_value = buffer
                frame = stream.read()
                frames.append(frame.pixels)
                self.assertTrue(buffer.queued)
                self.assertEqual(frame.device_frame_id, 5)
                self.assertEqual((frame.sample, frame.role), (1, 'single_exposure'))
                self.assertEqual(frame.pixels.dtype, np.uint16)
                self.assertTrue(frame.pixels.flags.owndata)
                np.testing.assert_array_equal(frame.pixels, pixels)
                stream.stop_accepting_triggers()
                self.devices[stream.serial].try_fetch.return_value = None
                stream.finish_by(0)
                self.assertEqual(stream.read().value, 'drained')

        self.assertEqual(frames[0][0, 0], 1025)
        self.assertEqual(frames[1][0, 0], 1026)
        self.assertEqual(len(self.producers), 1)
        self.assertTrue(self.producers[0].closed)
        for device in self.devices.values():
            device.destroy.assert_called_once()
            nodes = device.remote_device.node_map
            self.assertEqual(nodes.TriggerSource.value, 'Line2')
            self.assertEqual(nodes.ExposureTime.value, 100)

        adapter, assignment = self.camera('B')
        buffer = ImageBuffer(frames[1], 6, padding=1)
        self.devices['B'].try_fetch.return_value = buffer
        with adapter.open(assignment):
            adapter.configure_output(assignment)
            preview = adapter.preview()
            self.assertTrue(buffer.queued)
            np.testing.assert_array_equal(np.asarray(preview), frames[1])
        self.devices['B'].remote_device.node_map.TriggerSoftware.execute.assert_called_once()
        self.devices['A'].remote_device.node_map.TriggerSoftware.execute.assert_not_called()

    def test_failed_device_release_can_be_retried_before_producer_reset(self):
        adapter, assignment = self.camera('A')
        device = self.devices['A']
        device.destroy.side_effect = [RuntimeError('device release failed'), None]
        with self.assertRaisesRegex(RuntimeError, 'device release failed'):
            with adapter.open(assignment):
                adapter.set_exposure(350)
        self.assertFalse(self.producers[0].closed)
        adapter.close()
        self.assertTrue(self.producers[0].closed)
        self.assertEqual(device.remote_device.node_map.ExposureTime.value, 100)

    def test_timeout_and_malformed_images_release_resources(self):
        for failure in ('timeout', 'packed', 'truncated', 'wrong ROI'):
            with self.subTest(failure=failure):
                adapter, assignment = self.camera('A')
                buffer = ImageBuffer(np.zeros((2, 3), dtype=np.uint16), 1)
                if failure == 'packed':
                    buffer.pixel_format = 0x010C0006
                if failure == 'truncated':
                    buffer.size_filled -= 1
                if failure == 'wrong ROI':
                    buffer.width -= 1
                device = self.devices['A']
                device.try_fetch.return_value = None if failure == 'timeout' else buffer
                with self.assertRaises((TimeoutError, ValueError)):
                    with adapter.open(assignment):
                        adapter.preview()

                self.assertTrue(self.producers[-1].closed)
                self.assertEqual(buffer.queued, failure != 'timeout')
                self.assertEqual(device.remote_device.node_map.TriggerMode.value, 'Off')

    def test_optional_image_offset_requires_known_image_boundaries(self):
        adapter, assignment = self.camera('A')
        device = self.devices['A']
        nodes = device.remote_device.node_map
        pixels = np.array([[11, 22], [33, 44]], dtype=np.uint8)
        nodes.PixelFormat.value = 'Mono8'
        nodes.PixelFormat.get_int_value = Mock(return_value=0x01080001)
        nodes.Width.value = 2

        with adapter.open(assignment):
            for padding, prefix in ((0, b''), (1, b''), (1, b'XY')):
                buffer = ImageBuffer(pixels, 1, padding=padding)
                if prefix:
                    kinds = gentl.PAYLOADTYPE_INFO_IDS
                    buffer.payload_type = kinds.PAYLOAD_TYPE_CHUNK_DATA
                    buffer.raw_buffer[:0] = prefix
                    buffer.size_filled += len(prefix)

                device.try_fetch.return_value = buffer
                missing = PropertyMock(side_effect=gentl.NotAvailableException)
                with patch.object(
                    ImageBuffer, 'image_offset', missing, create=True,
                ):
                    if prefix:
                        with self.assertRaisesRegex(ValueError, 'offset'):
                            adapter.preview()
                    else:
                        np.testing.assert_array_equal(adapter.preview(), pixels)
                self.assertTrue(buffer.queued)

    def test_packed_format_reported_by_camera_and_buffer_is_rejected(self):
        adapter, assignment = self.camera('A')
        device = self.devices['A']
        nodes = device.remote_device.node_map
        # Four packed 12-bit samples and ten padding bytes per row.
        buffer = ImageBuffer(np.zeros((2, 4), dtype=np.uint16), 1, padding=10)
        packed_row = bytes.fromhex('23 61 45 89 c7 ab') + bytes(10)
        buffer.raw_buffer = bytearray(packed_row * buffer.height)
        buffer.size_filled = len(buffer.raw_buffer)
        buffer.pixel_format = 0x010C0047  # Mono12p

        nodes.Width.value = buffer.width
        nodes.PixelFormat.value = 'Mono12p'
        nodes.PixelFormat.get_int_value = lambda: buffer.pixel_format

        with adapter.open(assignment):
            stream = adapter.create_stream(assignment, ('single_exposure',))
            try:
                stream.arm()
                device.try_fetch.return_value = buffer
                with self.assertRaises(ValueError):
                    stream.read()
            finally:
                stream.close()

        self.assertTrue(buffer.queued)
        self.assertTrue(self.producers[0].closed)

    def test_gain_binning_and_roi_are_restored_after_partial_configuration(self):
        adapter, assignment = self.camera('A')
        nodes = self.devices['A'].remote_device.node_map
        for name, value in (
            ('BinningSelector', 'Region0'),
            ('BinningHorizontal', 1), ('BinningVertical', 1),
            ('BinningHorizontalMode', 'Average'), ('BinningVerticalMode', 'Average'),
            ('OffsetX', 1), ('OffsetY', 0), ('Gain', 1.5), ('GainAuto', 'Continuous'),
        ):
            setattr(nodes, name, Feature(value))
        nodes.Gain.min, nodes.Gain.max = 0, 6
        nodes.Gain.has_inc = lambda: False
        assignment.update(
            sensor_binning=True,
            profile={'sensorBinning': True},
            roi={'xStart': 0, 'xEnd': 2, 'yStart': 0, 'yEnd': 2},
            gain_db=2.5,
        )

        with adapter.open(assignment):
            adapter.configure_output(assignment)
            self.assertEqual(nodes.BinningVertical.value, 2)
            self.assertEqual(nodes.BinningHorizontalMode.value, 'Sum')
            self.assertEqual((nodes.Width.value, nodes.Height.value), (2, 2))
            self.assertEqual((nodes.GainAuto.value, nodes.Gain.value), ('Off', 2.5))

        with self.assertRaisesRegex(RuntimeError, 'Gain'):
            with adapter.open(assignment):
                adapter.configure_output({**assignment, 'gain_db': 7})

        self.assertEqual(nodes.BinningHorizontal.value, 1)
        self.assertEqual(nodes.BinningVerticalMode.value, 'Average')
        self.assertEqual(nodes.BinningSelector.value, 'Region0')
        self.assertEqual((nodes.OffsetX.value, nodes.Width.value), (1, 3))
        self.assertEqual((nodes.GainAuto.value, nodes.Gain.value), ('Continuous', 1.5))

    def test_missing_identity_prevents_pair_arm(self):
        adapter, assignment = self.camera('A')
        stream = adapter.create_stream(assignment, ('A', 'B'))
        try:
            with self.assertRaisesRegex(ValueError, 'A/B trigger order'):
                stream.arm()
        finally:
            stream.close()
        self.devices['A'].start.assert_not_called()
        self.assertTrue(self.producers[0].closed)

    def test_frame_start_chunks_read_counter1_and_restore_selector(self):
        adapter, assignment = self.camera('A')
        device = self.devices['A']
        nodes = device.remote_device.node_map
        nodes.CounterSelector = Feature('Counter1')
        nodes.CounterSelector.symbolics = ['Counter1']
        nodes.CounterEventSource = Feature('FrameStart')
        nodes.CounterEventSource.symbolics = ['FrameStart']
        nodes.ChunkModeActive = Feature(False)
        nodes.ChunkSelector = Feature('CounterValue')
        nodes.ChunkSelector.symbolics = ['CounterValue']
        nodes.ChunkEnable = Feature(False)
        nodes.ChunkCounterSelector = Feature('Counter2')
        counts = {'Counter1': 40, 'Counter2': 90}

        class CounterChunk:
            @property
            def value(self):
                return counts[nodes.ChunkCounterSelector.value]

        nodes.ChunkCounterValue = CounterChunk()
        stream = adapter.create_stream(assignment, ('single_exposure',))
        try:
            stream.arm()
            pixels = np.zeros((2, 3), dtype=np.uint16)
            for number in (1, 2):
                counts['Counter1'] += 1
                buffer = ImageBuffer(pixels, number)
                device.try_fetch.return_value = buffer
                frame = stream.read()
                self.assertEqual(frame.sample, number)
                self.assertEqual(nodes.ChunkCounterSelector.value, 'Counter2')
                self.assertTrue(buffer.queued)
        finally:
            stream.close()

    def line_counter(self):
        nodes = self.devices['A'].remote_device.node_map
        for name, value in (
            ('CounterSelector', 'Counter1'), ('CounterEventSource', 'Off'),
            ('CounterEventActivation', 'RisingEdge'), ('CounterStatus', 'CounterActive'),
            ('CounterValue', 20), ('ChunkModeActive', False),
            ('ChunkSelector', 'CounterValue'), ('ChunkEnable', False),
            ('ChunkCounterSelector', 'Counter1'), ('ChunkCounterValue', 21),
        ):
            setattr(nodes, name, Feature(value))
        nodes.CounterSelector.symbolics = ['Counter1']
        nodes.CounterEventSource.symbolics = ['Line1']
        nodes.ChunkSelector.symbolics = ['CounterValue']
        return nodes

    def test_physical_edge_counter_detects_gap(self):
        adapter, assignment = self.camera('A')
        nodes = self.line_counter()
        stream = adapter.create_stream(assignment, ('A', 'B'))
        try:
            stream.arm()
            self.assertTrue(stream.identifies_trigger_edges)
            for count, role in [(21, 'A'), (23, None)]:
                nodes.ChunkCounterValue.value = count
                buffer = ImageBuffer(np.zeros((2, 3), dtype=np.uint16), count)
                self.devices['A'].try_fetch.return_value = buffer
                self.assertEqual(stream.read().role, role)
                self.assertTrue(buffer.queued)
            self.assertEqual(stream.read_event().value, 'input_gap')
        finally:
            stream.close()
        self.assertFalse(nodes.ChunkModeActive.value)
        self.assertEqual(nodes.CounterEventSource.value, 'Off')

    def test_inactive_line_counter_allows_only_delivered_order(self):
        nodes = self.line_counter()
        nodes.CounterStatus.value = 'CounterTriggerWait'
        adapter, assignment = self.camera('A')
        with ExitStack() as stack:
            stream = adapter.create_stream(assignment, ('single_exposure',))
            stack.callback(stream.close)
            stream.arm()
            self.assertFalse(stream.identifies_trigger_edges)
            self.assertIsNone(stream.counted_input_edges())

            pixels = np.zeros((2, 3), dtype=np.uint16)
            for index in (1, 2):
                buffer = ImageBuffer(pixels, index)
                self.devices['A'].try_fetch.return_value = buffer
                frame = stream.read()
                self.assertEqual(
                    (frame.sample, frame.role), (index, 'single_exposure'),
                )
            self.assertIsNone(stream.read_event())

        self.devices['A'].try_fetch.return_value = None
        stream = adapter.create_stream(assignment, ('A', 'B'))
        try:
            with self.assertRaisesRegex(RuntimeError, 'inactive'):
                stream.arm()
        finally:
            stream.close()
        self.assertFalse(nodes.ChunkModeActive.value)

    def test_frame_id_rollover_and_gap(self):
        nodes = self.line_counter()
        for transport, second_id, continuous in (
            ('GEV', 1, True),
            ('GEV', 2, False),
            ('GEV', 65536, True),
            ('U3V', 1, False),
        ):
            with self.subTest(transport=transport, second_id=second_id):
                adapter, assignment = self.camera('A')
                stream = adapter.create_stream(assignment, ('A', 'B'))
                device = self.devices['A']
                device.try_fetch.return_value = None
                try:
                    stream.arm()
                    pixels = np.zeros((2, 3), dtype=np.uint16)
                    for count, frame_id in enumerate((65535, second_id), 21):
                        nodes.ChunkCounterValue.value = count
                        buffer = ImageBuffer(pixels, frame_id)
                        buffer.tl_type = transport
                        device.try_fetch.return_value = buffer
                        frame = stream.read()
                        self.assertTrue(buffer.queued)

                    expected = (1, 'B') if continuous else (None, None)
                    self.assertEqual((frame.sample, frame.role), expected)
                    if continuous:
                        self.assertIsNone(stream.read_event())
                    else:
                        self.assertEqual(stream.read_event().value, 'overflow')
                finally:
                    stream.close()

    def test_exclusive_empty_producer_alongside_working_producer(self):
        from harvesters.core import Harvester

        empty_path = self.path.with_name('empty.cti')
        empty = MagicMock()
        empty.__enter__.return_value = empty
        empty.device_info_list = []
        empty.has_revised_device_info_list = True

        def open_probe(path):
            self.assertEqual(Path(path), empty_path)
            if not empty.reset.called and not empty.__exit__.called:
                raise RuntimeError('GenTL producer is already in use.')

        probe = Mock()
        probe.open.side_effect = open_probe
        with (
            patch('harvesters.core.Harvester', side_effect=[empty, Harvester()]),
            patch.object(gentl.GenTLProducer, 'create_producer', return_value=probe),
        ):
            records, issues = scan_genicam([empty_path, self.path])

        self.assertEqual(issues, [])
        self.assertEqual({row['serial'] for row in records}, {'A', 'B'})

    def test_long_discovered_route_survives_assignment_plan_and_reopen(self):
        info = self.infos[0]
        info.parent.id_ = '{9481f65b-ee57-4327-8c71-41c99ab63175}'
        info.id_ = 'USB Vision camera:1721/000000000100000001'
        info.vendor = 'Fixture Imaging Devices'
        records, issues = scan_genicam([self.path])
        self.assertEqual(issues, [])
        record = next(row for row in records if row['serial'] == 'A')
        self.assertGreater(len(record['id']), 120)

        document = experiment_document()
        row = document['cameras'][0]
        row.update(camera_assignment('cam7', record, row['profile'], {}))
        assignment = resolve_acquisition(document)['cameras'][0]
        self.assertEqual(assignment['device_id'], record['id'])

        driver = selected_camera('genicam', self.registry)
        with driver().open(assignment) as adapter:
            self.assertIs(adapter.acquirer, self.devices['A'])

    def test_legacy_and_pinned_identity(self):
        adapter, assignment = self.camera('A')
        native = assignment['device_id']
        legacy = 'gentl:Fixture:A'
        row = {'id': native, 'serial': 'A', 'vendor': 'Fixture', 'adapter': 'genicam'}
        assignment['device_id'] = legacy
        with patch.object(adapter, 'scan', return_value=([row], [])):
            with adapter.open(assignment):
                self.assertIs(adapter.acquirer, self.devices['A'])
        other = {**row, 'id': native.replace('custom.cti', 'second.cti')}
        with patch.object(adapter, 'scan', return_value=([other, row], [])):
            with self.assertRaisesRegex(ProjectError, 'ambiguous'):
                with adapter.open(assignment):
                    self.fail('Opened ambiguous serial')

        discovered = {native: row.copy()}
        reconcile_camera_ids(discovered, [{**row, 'id': legacy}], {legacy})
        self.assertEqual(discovered[legacy]['nativeId'], native)
        replaced = {other['id']: other}
        reconcile_camera_ids(replaced, [discovered[legacy]], {legacy})
        self.assertNotIn(legacy, replaced)

        assignment['device_id'] = native
        self.infos.pop(0)
        with self.assertRaisesRegex(ProjectError, 'unavailable'):
            with adapter.open(assignment):
                self.fail('Reopened a different device')
        self.assertTrue(self.producers[-1].closed)


class GenTLDiscoveryTests(unittest.TestCase):
    def test_managed_simulated_producer_and_invalid_neighbor(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = UserState(root / 'state')
        broken = root / 'invalid.cti'
        broken.write_bytes(b'invalid producer')
        invalid = install_cti(state, 'broken', [broken]) / broken.name

        viky = Path(genicam.__file__).with_name('viky.cti')
        if not viky.is_file():
            self.skipTest('GenICam test producer unavailable.')
        installed = install_cti(state, 'simulated', [viky])
        records, issues = scan_genicam([invalid, installed / viky.name, installed / viky.name])
        self.assertTrue(any(invalid.name in issue for issue in issues))
        self.assertGreaterEqual(len(records), 2)
        self.assertEqual(len(records), len({row['id'] for row in records}))

        registry = AdapterRegistry(state)
        for cycle in range(2):
            with self.subTest(cycle=cycle), ExitStack() as sessions:
                for index, record in enumerate(records[:2]):
                    adapter = selected_camera('genicam', registry)()
                    assignment = {
                        'alias': f'cam{index}',
                        'serial': record['serial'],
                        'device_id': record['id'],
                        'pixel_format': 'Mono8',
                    }
                    sessions.enter_context(adapter.open(assignment))
                    adapter.configure_output(assignment)
                    adapter.start()
                    # Viky is free-running and has no software trigger node.
                    buffer = adapter.acquirer.try_fetch(timeout=2, is_raw=True)
                    self.assertIsNotNone(buffer)
                    try:
                        self.assertEqual(buffer.width, adapter.nodes.Width.max)
                        self.assertEqual(buffer.height, adapter.nodes.Height.max)
                    finally:
                        buffer.parent.queue_buffer(buffer)
