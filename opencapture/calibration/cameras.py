import time
from contextlib import ExitStack

from PIL import Image

from ..adapters.camera import StreamEvent, validate_frame_pixels
from ..adapters.registry import selected_camera
from ..validation import ProjectError
from .rig import SynchronizationLost


def camera_wiring(wiring, record):
    wires = wiring['cameras']
    device = record.get('deviceId')
    if device in wires:
        return wires[device]

    serial = record['serial']
    if serial not in wires:
        raise ProjectError(f'No calibration wiring for camera {serial}.')

    return wires[serial]


class CalibrationCameras:
    restores_camera_settings_on_close = True

    def __init__(self, wiring, assignments, registry):
        self.wiring = wiring
        self.assignments = assignments
        self.registry = registry
        self.adapters = {}
        self.sessions = {}
        self.streams = {}
        self.pending = {}
        self.drained = set()
        self.epoch = 0
        self.deadline = None
        self.finishing = False

    def open(self, cameras):
        for record in cameras:
            device = record['deviceId']
            assignment = self.assignments[device]
            adapter_id = assignment['profile']['adapter']
            adapter = selected_camera(adapter_id, self.registry)()
            self.adapters[device] = adapter
            session = adapter.open(assignment)
            session.__enter__()
            self.sessions[device] = session
            adapter.configure_output(assignment)

    def exposures(self):
        return {key: adapter.exposure_us for key, adapter in self.adapters.items()}

    def exposure_limits(self):
        return {key: adapter.exposure_limits for key, adapter in self.adapters.items()}

    def set_exposures(self, values):
        with ExitStack() as rollback:
            for device, value in values.items():
                adapter = self.adapters[device]
                rollback.callback(adapter.set_exposure, adapter.exposure_us)
                adapter.set_exposure(value)

            rollback.pop_all()

    def preview(self, device):
        return self.adapters[device].preview()

    def arm(self, cameras):
        self.epoch += 1
        self.expected = 1
        self.finishing = False
        self.transfer_timeout = 1 + max(self.exposures().values()) / 1_000_000
        for record in cameras:
            device = record['deviceId']
            line = camera_wiring(self.wiring, record)['input']
            if line is None:
                serial = record['serial']
                raise ProjectError(f'Choose Trigger input in the camera profile for {serial}.')

            adapter = self.adapters[device]
            assignment = {
                **self.assignments[device],
                'trigger_input': line,
                'trigger_edge': 'rising',
                'exposure_us': adapter.exposure_us,
            }
            self.assignments[device] = assignment
            stream = adapter.create_stream(assignment, ('single_exposure',))
            self.streams[device] = stream
            if (stream.slot, stream.serial) != (record['slot'], record['serial']):
                raise ProjectError('The calibration stream has the wrong camera identity.')

            stream.arm()
            if len(cameras) > 1 and not getattr(stream, 'identifies_trigger_edges', False):
                raise ProjectError(
                    f'{stream.serial} cannot identify common triggers on {line} '
                    'for multi-camera calibration.'
                )

        for stream in self.streams.values():
            verify = getattr(stream, 'verify_ready', None)
            if verify is not None:
                verify()

        self.next_counter_check = time.monotonic()

    def _check_event(self, stream, event):
        if event is StreamEvent.DISCONNECTED:
            raise RuntimeError(f'Camera {stream.serial} disconnected.')
        if event is not None:
            message = f'{stream.slot} reported {event.value.replace("_", " ")}.'
            raise SynchronizationLost(message)

    def poll_trigger_group(self):
        for device, stream in self.streams.items():
            self._check_event(stream, stream.read_event())
            if device in self.pending or device in self.drained:
                continue

            packet = stream.read()
            self._check_event(stream, stream.read_event())
            if packet is None:
                continue
            if packet is StreamEvent.DRAINED:
                if not self.finishing:
                    raise RuntimeError(f'{stream.slot} stopped grabbing.')
                self.drained.add(device)
                continue
            if isinstance(packet, StreamEvent):
                self._check_event(stream, packet)
            if packet.sample != self.expected or packet.role != 'single_exposure':
                raise SynchronizationLost('A camera skipped or repeated a trigger.')

            assignment = self.assignments[device]
            try:
                validate_frame_pixels(
                    packet.pixels,
                    assignment['pixel_format'],
                    assignment.get('roi'),
                )
            except ValueError as error:
                raise ValueError(f'{stream.slot}: {error}') from error

            image = Image.fromarray(packet.pixels)
            bits = assignment['pixel_format'].removeprefix('Mono')
            image.info['sensorBits'] = int(bits)
            self.pending[device] = {
                'triggerId': f'{self.epoch}/{self.expected}',
                'exposureUs': assignment['exposure_us'],
                'image': image,
            }

        if len(self.pending) == len(self.streams) and self.pending:
            frames, self.pending = self.pending, {}
            identity = f'{self.epoch}/{self.expected}'
            self.expected += 1
            self.deadline = None
            return identity, frames

        if self.pending and self.drained:
            raise SynchronizationLost('A final trigger has an incomplete camera group.')

        now = time.monotonic()
        if self.deadline is None and (self.pending or now >= self.next_counter_check):
            self.next_counter_check = now + 0.1
            if self.pending or self._camera_counted_edge():
                self.deadline = now + self.transfer_timeout

        if self.deadline is not None and now >= self.deadline:
            message = 'The common trigger did not produce a frame from every camera.'
            raise SynchronizationLost(message)

        return None

    def _camera_counted_edge(self):
        for device, stream in self.streams.items():
            if device in self.drained:
                continue

            count = getattr(stream, 'counted_input_edges', None)
            edges = count() if count is not None else None
            if edges is not None and edges >= self.expected:
                return True

        return False

    def _close_stream(self, device):
        self.streams[device].close()
        del self.streams[device]

    def disarm_and_drain(self):
        with ExitStack() as cleanup:
            for device in self.streams:
                cleanup.callback(self._close_stream, device)

        self.pending.clear()
        self.drained.clear()
        self.deadline = None

    def drain_trigger_groups(self):
        deadline = time.monotonic() + self.transfer_timeout
        self.finishing = True
        for stream in self.streams.values():
            cutoff = getattr(stream, 'stop_accepting_triggers', None)
            if cutoff is not None:
                cutoff()

        for stream in self.streams.values():
            finish_by = getattr(stream, 'finish_by', None)
            if finish_by is None:
                stream.finish()
            else:
                finish_by(deadline)

        while len(self.drained) < len(self.streams):
            expired = time.monotonic() >= deadline
            packet = self.poll_trigger_group()
            if packet is not None:
                yield packet
            elif len(self.drained) < len(self.streams):
                if expired:
                    raise SynchronizationLost('Timed out draining the calibration cameras.')
                time.sleep(0.002)

    def _close_session(self, device):
        session = self.sessions.pop(device, None)
        if session is None:
            self.adapters[device].close()
        else:
            session.__exit__(None, None, None)

        del self.adapters[device]

    def close(self):
        try:
            self.disarm_and_drain()
        finally:
            # A failed stream may still own callbacks on its borrowed camera.
            with ExitStack() as cleanup:
                for device in self.adapters:
                    if device not in self.streams:
                        cleanup.callback(self._close_session, device)
