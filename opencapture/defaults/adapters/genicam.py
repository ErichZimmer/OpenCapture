"""
Capture monochrome images from an assigned, managed GenTL producer.
"""

import math
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from urllib.parse import unquote

import numpy as np
from genicam import genapi, gentl
from harvesters.util.pfnc import dict_by_ints
from PIL import Image

from opencapture.adapters.camera import (
    DEFAULT_DRAIN_TIMEOUT,
    CameraAdapter,
    Frame,
    StreamEvent,
    sensor_requested,
)
from opencapture.adapters.cti import camera_route, open_producer, producer_paths
from opencapture.validation import ProjectError, gentl_identity


MONO_DTYPES = {
    'Mono8': np.dtype('uint8'),
    'Mono10': np.dtype('uint16'),
    'Mono12': np.dtype('uint16'),
    'Mono16': np.dtype('uint16'),
}


def _buffer_info(buffer, name, default=None):
    try:
        return getattr(buffer, name)
    except (gentl.NotAvailableException, gentl.NotImplementedException):
        return default


def _copy_image(buffer, output):
    pixel_format, width, height = output
    payload_type = buffer.payload_type
    if payload_type not in (
        gentl.PAYLOADTYPE_INFO_IDS.PAYLOAD_TYPE_IMAGE,
        gentl.PAYLOADTYPE_INFO_IDS.PAYLOAD_TYPE_CHUNK_DATA,
    ):
        raise ValueError('Expected a GenTL image payload.')
    if (buffer.pixel_format, buffer.width, buffer.height) != output:
        raise ValueError('Delivered format or size differs from the configured image.')

    format_name = dict_by_ints.get(pixel_format)
    dtype = MONO_DTYPES.get(format_name)
    if dtype is None:
        raise ValueError(f'Unsupported GenTL pixel format {pixel_format:#010x}.')

    itemsize = dtype.itemsize
    if itemsize == 2:
        endian = _buffer_info(buffer, 'pixel_endianness')
        if endian == gentl.PIXELENDIANNESS_IDS.PIXELENDIANNESS_BIG:
            dtype = dtype.newbyteorder('>')
        elif endian == gentl.PIXELENDIANNESS_IDS.PIXELENDIANNESS_LITTLE:
            dtype = dtype.newbyteorder('<')
        elif buffer.tl_type == 'U3V':
            dtype = dtype.newbyteorder('<')
        else:
            raise ValueError('Producer did not identify the sample byte order.')

    stride = width * itemsize + _buffer_info(buffer, 'padding_x', 0)
    image_bytes = (height - 1) * stride + width * itemsize
    filled = buffer.size_filled
    offset = _buffer_info(buffer, 'image_offset')
    if offset is None:
        plain_image = payload_type == gentl.PAYLOADTYPE_INFO_IDS.PAYLOAD_TYPE_IMAGE
        if not plain_image or image_bytes != filled:
            raise ValueError('Producer did not identify the image offset.')
        offset = 0

    if offset + image_bytes > filled:
        raise ValueError('Incomplete image in the GenTL buffer.')

    view = np.ndarray(
        (height, width),
        dtype=dtype,
        buffer=buffer.raw_buffer,
        offset=offset,
        strides=(stride, itemsize),
    )
    return view.astype(dtype.newbyteorder('='), order='C', copy=True)


class GenICamAdapter(CameraAdapter):
    producer_paths = staticmethod(producer_paths)

    def __init__(self, state=None):
        self.state = state
        self.resources = ExitStack()
        self.acquirer = None
        self.nodes = None
        self.undo = []
        self.route = None

    @classmethod
    def from_state(cls, state):
        return cls(state)

    @classmethod
    def scan(cls, producers=None):
        from opencapture.adapters.discovery import scan_genicam

        return scan_genicam(producers)

    def _resolve(self, assignment, paths):
        serial = assignment['serial']
        identifier = assignment.get('device_id')
        identity = gentl_identity(identifier) if identifier else None
        if identifier and (identity is None or identity[1] != serial):
            raise ProjectError('The GenTL ID conflicts with the saved camera identity.')
        if identifier and identifier.startswith('gentl-cti:'):
            return identifier

        records, issues = self.scan(paths)
        matches = [
            row['id'] for row in records
            if row['serial'] == serial and (
                identity is None or row['vendor'].casefold() == identity[0].casefold()
            )
        ]
        if len(matches) != 1:
            name = identifier or serial
            problem = 'ambiguous' if matches else 'unavailable'
            raise ProjectError(' '.join([f'Camera {name} is {problem}.', *issues]))
        return matches[0]

    def _attach(self, paths, serial):
        from harvesters.core import ParameterKey, ParameterSet

        parts = self.route.split(':')
        bundle, filename, _, device_id = map(unquote, parts[1:5])
        path = next(
            (p for p in paths if (p.parent.name, p.name) == (bundle, filename)),
            None,
        )
        if path is None:
            raise ProjectError(f'Managed producer {bundle}/{filename} is unavailable.')

        with ExitStack() as resources:
            producer = resources.enter_context(open_producer(path))
            matches = [
                info for info in producer.device_info_list
                if info.id_ == device_id and camera_route(path, info) == self.route
            ]
            if len(matches) != 1:
                problem = 'ambiguous' if matches else 'unavailable'
                raise ProjectError(f'Camera {serial} on {filename} is {problem}.')

            config = ParameterSet({
                ParameterKey.ENABLE_EVENT_MONITOR: True,
                ParameterKey.TIMEOUT_PERIOD_ON_UPDATE_EVENT_DATA_CALL: 1,
            })
            self.acquirer = producer.create(matches[0], config=config)
            self.resources = resources.pop_all()

        self.nodes = self.acquirer.remote_device.node_map

    def connect(self, assignment):
        paths = self.producer_paths(self.state)
        self.serial = assignment['serial']
        self.route = self._resolve(assignment, paths)
        self._attach(paths, self.serial)

        for name, value in (
            ('AcquisitionMode', 'Continuous'),
            ('ExposureAuto', 'Off'),
            ('ExposureMode', 'Timed'),
        ):
            if self.optional(name) is not None:
                self.set_feature(name, value)

        selector = self.optional('TriggerSelector')
        if selector is not None:
            for trigger in selector.symbolics:
                self.set_feature('TriggerSelector', trigger)
                self.set_feature('TriggerMode', 'Off')
            self.set_feature('TriggerSelector', 'FrameStart')
        elif self.optional('TriggerMode') is not None:
            self.set_feature('TriggerMode', 'Off')

    def optional(self, name):
        node = getattr(self.nodes, name, None)
        return node if node is not None and genapi.is_available(node) else None

    def set_feature(self, name, value, *, tolerance=0):
        node = self.optional(name)
        if node is None:
            raise ValueError(f'{self.serial}: {name} is unavailable.')
        previous = node.value
        if previous != value:
            # Record every selector transition to restore banked features
            # and dependent ROI limits in reverse configuration order.
            self.undo.append((name, previous))
            node.value = value
        actual = node.value
        if actual != value and not (
            tolerance and math.isclose(actual, value, abs_tol=tolerance)
        ):
            raise ValueError(f'{name}={value!r} read back {actual!r}.')
        return actual

    def restore(self, checkpoint):
        while len(self.undo) > checkpoint:
            name, value = self.undo[-1]
            node = getattr(self.nodes, name)
            if node.value != value:
                node.value = value
            if node.value != value:
                raise RuntimeError(f'Could not restore {name}={value!r}.')
            self.undo.pop()

    def close(self):
        try:
            if self.undo and self.acquirer is None:
                self._attach(self.producer_paths(self.state), self.serial)
            if self.acquirer is not None:
                self.acquirer.stop()
                self.restore(0)
        finally:
            if self.acquirer is not None:
                self.acquirer.destroy()
                self.acquirer = self.nodes = None
            self.resources.close()

    def _check_bit_depth(self, pixel_format):
        if pixel_format not in MONO_DTYPES:
            raise ValueError(f'Unsupported monochrome format {pixel_format}.')
        self.set_feature('PixelFormat', pixel_format)

    def _check_gain(self, gain_db):
        if self.optional('GainAuto') is not None:
            self.set_feature('GainAuto', 'Off')
        gain = self.optional('Gain')
        if gain is None:
            return super()._check_gain(gain_db)

        if not gain.min <= gain_db <= gain.max:
            raise ValueError(f'Gain {gain_db} dB outside {gain.min} to {gain.max} dB.')

        step = gain.inc if gain.has_inc() else 0.1
        self.set_feature('Gain', gain_db, tolerance=step / 2 + 1e-6)

    def _enable_sensor_binning(self):
        self.set_feature('BinningSelector', 'Sensor')
        self._check_resolution()
        for name in ('Width', 'Height'):
            self.set_feature(name, getattr(self.nodes, name).min)

        for axis in ('BinningHorizontal', 'BinningVertical'):
            self.set_feature(axis, 2)
            if self.optional(axis + 'Mode') is not None:
                self.set_feature(axis + 'Mode', 'Sum')

    def _verify_binning(self):
        if self.nodes.BinningSelector.value != 'Sensor':
            raise ValueError('Camera changed the selected binning stage.')
        for axis in ('BinningHorizontal', 'BinningVertical'):
            mode = self.optional(axis + 'Mode')
            sum_mode = mode is None or mode.value == 'Sum'
            if getattr(self.nodes, axis).value != 2 or not sum_mode:
                raise ValueError(f'{axis} did not retain 2× Sensor Sum.')

    def _check_resolution(self):
        for name in ('OffsetX', 'OffsetY'):
            if self.optional(name) is not None:
                self.set_feature(name, 0)
        return self.nodes.Width.max, self.nodes.Height.max

    def _check_roi(self, roi, resolution):
        width, height = resolution
        x = y = 0
        if roi is not None:
            x, y = roi['xStart'], roi['yStart']
            width, height = roi['xEnd'] - x, roi['yEnd'] - y

        settings = {'Width': width, 'Height': height}
        for name, value in (('OffsetX', x), ('OffsetY', y)):
            if value or self.optional(name) is not None:
                settings[name] = value
        for name, value in settings.items():
            self.set_feature(name, value)
        for name, value in settings.items():
            if getattr(self.nodes, name).value != value:
                raise ValueError(f'{name} did not retain {value}.')

    @property
    def exposure_us(self):
        return self.nodes.ExposureTime.value

    @property
    def exposure_limits(self):
        exposure = self.nodes.ExposureTime
        return exposure.min, exposure.max

    @property
    def pixel_format(self):
        return self.nodes.PixelFormat.value

    def set_exposure(self, exposure_us):
        self.set_feature('ExposureTime', exposure_us)

    def output(self):
        return (
            self.nodes.PixelFormat.get_int_value(),
            self.nodes.Width.value,
            self.nodes.Height.value,
        )

    def start(self):
        if len(self.acquirer.data_streams) != 1:
            raise ValueError('Expected one GenTL image stream per camera.')
        self.acquirer.start()

    def preview(self):
        checkpoint = len(self.undo)
        try:
            self.set_feature('TriggerMode', 'Off')
            self.set_feature('TriggerSource', 'Software')
            self.set_feature('TriggerMode', 'On')
            output = self.output()
            self.start()
            self.nodes.TriggerSoftware.execute()
            timeout = 1 + self.exposure_us / 1_000_000
            buffer = self.acquirer.try_fetch(timeout=timeout, is_raw=True)
            if buffer is None:
                raise TimeoutError(f'{self.serial}: software trigger timed out.')
            try:
                pixels = _copy_image(buffer, output)
            finally:
                buffer.parent.queue_buffer(buffer)
            image = Image.fromarray(pixels)
            image.info['sensorBits'] = int(self.pixel_format[4:])
            return image
        finally:
            self.acquirer.stop()
            self.restore(checkpoint)

    def create_stream(self, assignment, roles, cancelled=None):
        return GenTLStream(self, assignment, roles, cancelled)


class GenTLStream:
    requires_complete_sequence = True

    def __init__(self, adapter, assignment, roles, cancelled=None):
        sensor_requested(assignment)
        self.adapter = adapter
        self.assignment = assignment
        self.roles = roles
        self.cancelled = cancelled
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.owns_session = adapter.acquirer is None
        self.checkpoint = None
        self.reader = None
        self.events = deque()
        self.diagnostics = {'overtrigger_supported': False, 'settings': {}}
        self.event_token = None
        self.counter_source = None
        self.baseline = None
        self.last_edge = 0
        self.last_id = None
        self.intact = True
        self.finish_deadline = None
        self.cutoff = False
        self.input_edges = None
        self.started = False

    def _set(self, name, value):
        actual = self.adapter.set_feature(name, value)
        self.diagnostics['settings'][name] = actual

    def _configure_counter(self, line, activation):
        adapter = self.adapter
        selector = adapter.optional('CounterSelector')
        if selector is None or 'Counter1' not in selector.symbolics:
            return

        checkpoint = len(adapter.undo)
        self._set('CounterSelector', 'Counter1')
        source_node = adapter.optional('CounterEventSource')
        sources = source_node.symbolics if source_node is not None else ()
        source = line if line in sources else 'FrameStart'
        if source not in sources or adapter.optional('ChunkModeActive') is None:
            adapter.restore(checkpoint)
            return
        self._set('ChunkModeActive', True)
        chunks = adapter.optional('ChunkSelector')
        if chunks is None or 'CounterValue' not in chunks.symbolics:
            adapter.restore(checkpoint)
            return

        self._set('CounterEventSource', source)
        if source == line:
            required = ('CounterEventActivation', 'CounterValue', 'CounterStatus')
            if all(adapter.optional(name) is not None for name in required):
                self._set('CounterEventActivation', activation)
            elif 'FrameStart' in sources:
                source = 'FrameStart'
                self._set('CounterEventSource', source)
            else:
                adapter.restore(checkpoint)
                return
        self._set('ChunkSelector', 'CounterValue')
        if adapter.optional('ChunkEnable') is None:
            adapter.restore(checkpoint)
            return
        self._set('ChunkEnable', True)
        self.counter_source = source

    def _on_overtrigger(self, node, context):
        self.events.append(StreamEvent.OVERTRIGGER)

    def _configure_events(self):
        from harvesters.core import Callback

        acquirer = self.adapter.acquirer
        events = self.events

        class IncompleteBuffer(Callback):
            def emit(self, context):
                events.append(StreamEvent.OVERFLOW)

        acquirer.add_callback(acquirer.Events.INCOMPLETE_BUFFER, IncompleteBuffer())
        selector = self.adapter.optional('EventSelector')
        if selector is None or 'FrameStartOvertrigger' not in selector.symbolics:
            return

        # Harvester 1.4.3 exposes remote registration status only through
        # its per-module monitor threads. Node callbacks alone are local.
        remote = acquirer.remote_device
        monitor = acquirer._module_event_monitor_thread_dict.get(remote)
        if monitor is None or not monitor.is_running():
            return

        self._set('EventSelector', 'FrameStartOvertrigger')
        if self.adapter.optional('EventNotification') is None:
            return
        self.event_token = remote.register_node_callback(
            node_name='EventFrameStartOvertriggerData',
            callback=self._on_overtrigger,
        )
        if self.event_token is not None:
            self._set('EventNotification', 'On')
            self.diagnostics['overtrigger_supported'] = True

    def arm(self):
        adapter = self.adapter
        if self.owns_session:
            adapter.connect(self.assignment)
            adapter.configure_output(self.assignment)
        self.checkpoint = len(adapter.undo)
        if self.cancelled is not None and self.cancelled.is_set():
            return

        line = self.assignment['trigger_input']
        rising = self.assignment['trigger_edge'] == 'rising'
        activation = 'RisingEdge' if rising else 'FallingEdge'
        if self.assignment.get('shutter_mode') != 'piv_fixed':
            self._set('ExposureTime', self.assignment['exposure_us'])
        self._set('TriggerMode', 'Off')
        self._set('TriggerSource', line)
        self._set('TriggerActivation', activation)
        self._configure_counter(line, activation)
        self._configure_events()
        if len(self.roles) > 1 and not (
            self.identifies_trigger_edges
            or (self.counter_source and self.diagnostics['overtrigger_supported'])
        ):
            raise ValueError(f'{self.serial}: cannot identify A/B trigger order.')

        self._set('TriggerMode', 'On')
        status = adapter.optional('AcquisitionStatusSelector')
        self.check_ready = status is not None and 'FrameTriggerWait' in status.symbolics
        if self.check_ready:
            self._set('AcquisitionStatusSelector', 'FrameTriggerWait')
        self.output = adapter.output()
        if self.cancelled is not None and self.cancelled.is_set():
            return

        adapter.start()
        self.started = True
        if self.identifies_trigger_edges:
            if adapter.nodes.CounterStatus.value == 'CounterActive':
                self.baseline = int(adapter.nodes.CounterValue.value)
            elif len(self.roles) > 1:
                raise RuntimeError(f'{self.serial}: input counter is inactive.')
            else:
                self.counter_source = None

        self.verify_ready()

    def verify_ready(self):
        adapter = self.adapter
        if not adapter.acquirer.is_armed():
            raise RuntimeError(f'{self.serial}: acquisition is not armed.')
        if self.check_ready:
            deadline = time.monotonic() + 1.5
            while not adapter.nodes.AcquisitionStatus.value:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'{self.serial}: FrameTriggerWait timed out.')
                time.sleep(0.001)

        buffer = adapter.acquirer.try_fetch(timeout=0.001, is_raw=True)
        if buffer is not None:
            buffer.parent.queue_buffer(buffer)
        if buffer is not None or self.events or self.counted_input_edges():
            raise RuntimeError(f'{self.serial}: camera activity before capture start.')

    def frame_size_bytes(self):
        _, width, height = self.output
        return width * height * (1 if self.assignment['pixel_format'] == 'Mono8' else 2)

    @property
    def identifies_trigger_edges(self):
        return self.counter_source == self.assignment['trigger_input']

    def counted_input_edges(self):
        if self.identifies_trigger_edges and self.baseline is not None:
            return int(self.adapter.nodes.CounterValue.value) - self.baseline
        return None

    def read_event(self):
        return self.events.popleft() if self.events else None

    def begin_read(self):
        if self.reader is None:
            self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.slot)
        return self.reader.submit(self.read)

    def _chunk_count(self):
        nodes = self.adapter.nodes
        selector = self.adapter.optional('ChunkCounterSelector')
        if selector is None:
            if self.identifies_trigger_edges:
                raise ValueError('Cannot select Counter1 for input-edge chunks.')
            return int(nodes.ChunkCounterValue.value)

        previous = selector.value
        if previous == 'Counter1':
            return int(nodes.ChunkCounterValue.value)

        # Chunk nodes belong to the fetched buffer. Restore its selection
        # while the same chunk is still attached to the remote node map.
        try:
            selector.value = 'Counter1'
            return int(nodes.ChunkCounterValue.value)
        finally:
            selector.value = previous

    def _frame(self, buffer):
        pixels = _copy_image(buffer, self.output)
        frame_id = _buffer_info(buffer, 'frame_id')
        timestamp = _buffer_info(buffer, 'timestamp')
        edge = self.last_edge + 1
        if self.counter_source:
            try:
                count = self._chunk_count()
                if self.baseline is None:
                    self.baseline = count - 1
                edge = count - self.baseline
            except Exception as error:
                self.intact = False
                self.events.append(StreamEvent.OVERFLOW)
                self.diagnostics['counter_error'] = str(error)

        if edge != self.last_edge + 1:
            self.intact = False
            gap = self.identifies_trigger_edges and edge > self.last_edge + 1
            self.events.append(StreamEvent.INPUT_GAP if gap else StreamEvent.OVERFLOW)
        elif (
            frame_id is not None and self.last_id is not None
            and frame_id != self.last_id + 1
            and not (
                self.last_id == 65535 and frame_id == 1
                and buffer.tl_type == 'GEV'
            )
        ):
            self.intact = False
            self.events.append(StreamEvent.OVERFLOW)

        self.last_id = frame_id
        self.last_edge = max(self.last_edge, edge)
        if not self.intact:
            return Frame(None, None, pixels, frame_id, timestamp)

        sample, phase = divmod(edge - 1, len(self.roles))
        return Frame(sample + 1, self.roles[phase], pixels, frame_id, timestamp)

    def read(self):
        if not self.started:
            return StreamEvent.DRAINED

        buffer = self.adapter.acquirer.try_fetch(timeout=0.001, is_raw=True)
        if buffer is not None:
            try:
                return self._frame(buffer)
            finally:
                buffer.parent.queue_buffer(buffer)

        if self.finish_deadline is None:
            return None
        if not self.cutoff:
            self._observe_input_edges()
        missing = self.input_edges is not None and self.input_edges > self.last_edge
        if self.input_edges is None or missing:
            if time.monotonic() < self.finish_deadline:
                return None
            if missing:
                self.events.append(StreamEvent.INPUT_GAP)
        return StreamEvent.DRAINED

    def _observe_input_edges(self):
        observed = self.counted_input_edges()
        if observed is not None:
            if observed < max(self.last_edge, self.input_edges or 0):
                self.events.append(StreamEvent.OVERFLOW)
            self.input_edges = max(self.input_edges or 0, observed)

    def stop_accepting_triggers(self):
        if self.started and not self.cutoff:
            # Leave transport buffers queued until the controller drains them.
            try:
                self._observe_input_edges()
            finally:
                self.adapter.nodes.AcquisitionStop.execute()
            self.cutoff = True

    def finish_by(self, deadline):
        self.finish_deadline = deadline

    def finish(self):
        self.finish_by(time.monotonic() + DEFAULT_DRAIN_TIMEOUT)

    def close(self):
        if self.reader is not None:
            self.reader.shutdown()
            self.reader = None
        acquirer = self.adapter.acquirer
        if acquirer is None:
            self.adapter.close()
            return

        try:
            acquirer.stop()
            self.started = False
            acquirer.remove_callback(acquirer.Events.INCOMPLETE_BUFFER)
            if self.event_token is not None:
                acquirer.remote_device.deregister_node_callback(self.event_token)
                self.event_token = None
            if self.checkpoint is not None:
                self.adapter.restore(self.checkpoint)
        except Exception:
            self.adapter.close()
            raise

        if self.owns_session:
            self.adapter.close()


camera_adapter = GenICamAdapter
