import numpy as np
from PIL import Image

from opencapture.adapters.camera import CameraAdapter, Frame, StreamEvent

from .bench_sync import BenchSync


class BenchClock(BenchSync):
    samples = 0

    def load(self, clock_params, pulse_params):
        super().load(clock_params, pulse_params)
        BenchClock.samples = 0
        self.limit = clock_params['bcounter']

    def status(self):
        status = self.state
        if status == 'RUNNING' and self.limit:
            BenchClock.samples = self.limit
            self.state = 'IDLE'
        return status

    def trigger(self):
        super().trigger()
        BenchClock.samples += 1


class PatternStream:
    identifies_trigger_edges = True

    def __init__(self, camera, assignment, roles):
        self.camera = camera
        self.slot = assignment['alias']
        self.serial = assignment['serial']
        self.roles = roles
        self.order = 0
        self.finished = False

    def arm(self):
        self.camera.events.append(('arm', self.slot))

    def frame_size_bytes(self):
        width, height = self.camera.size
        return width * height * self.camera.dtype.itemsize

    def read(self):
        sample, role = divmod(self.order, len(self.roles))
        if sample < BenchClock.samples:
            self.order += 1
            pixels = np.full(
                self.camera.size[::-1],
                self.camera.marker + role,
                self.camera.dtype,
            )
            return Frame(sample + 1, self.roles[role], pixels)
        if self.finished:
            return StreamEvent.DRAINED
        return None

    def read_event(self):
        return None

    def finish(self):
        self.finished = True

    def close(self):
        self.camera.events.append(('close stream', self.slot))


class PatternCamera(CameraAdapter):
    exposure_limits = (10, 1000)
    pixel_format = 'Mono8'
    events = []

    def configure_shutter(self, mode):
        type(self).last_shutter = mode

    def _check_bit_depth(self, pixel_format):
        self.pixel_format = pixel_format
        self.dtype = np.dtype('uint8' if pixel_format == 'Mono8' else 'uint16')

    def _check_gain(self, gain_db):
        type(self).last_gain = gain_db

    def _enable_sensor_binning(self):
        self.factor = 2

    def _check_resolution(self):
        type(self).last_factor = self.factor
        size = 16 // self.factor
        return size, size

    def _check_roi(self, roi, resolution):
        self.size = resolution
        if roi is not None:
            if roi['xEnd'] > resolution[0] or roi['yEnd'] > resolution[1]:
                raise ValueError('X end or Y end outside the sensor.')
            self.size = (
                roi['xEnd'] - roi['xStart'],
                roi['yEnd'] - roi['yStart'],
            )

    @classmethod
    def scan(cls):
        return [{
            'id': f'{cls.vendor}:123',
            'name': f'{cls.vendor} camera',
            'model': 'Pattern',
            'vendor': cls.vendor,
            'serial': '123',
            'connection': 'USB3',
            'port': 'fixture',
        }], []

    def create_stream(self, assignment, roles, cancelled=None):
        if assignment.get('shutter_mode') == 'piv_adjustable':
            self.set_exposure(assignment['exposure_us'])
        type(self).stream_exposure = assignment['exposure_us']
        self.events.append(('stream', assignment['device_id'], tuple(roles)))
        return PatternStream(self, assignment, roles)

    def connect(self, assignment):
        self.factor = 1
        self.events.append(('open', assignment.get('device_id')))
        self.exposure_us = 300

    exposure_us = 300

    def set_exposure(self, exposure_us):
        self.exposure_us = exposure_us

    def preview(self):
        type(self).preview_exposure = self.exposure_us
        pixels = np.full(self.size[::-1], self.marker, self.dtype)
        image = Image.fromarray(pixels)
        image.info['sensorBits'] = int(self.pixel_format.removeprefix('Mono'))
        return image

    def close(self):
        type(self).closing_exposure = self.exposure_us
        self.set_exposure(300)
        self.events.append(('close session', self.exposure_us))
