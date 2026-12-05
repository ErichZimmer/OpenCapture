import math
import time
from collections import deque

import numpy as np
from PIL import Image, ImageDraw

from ..validation import (
    ProjectError,
    camera_exposure,
    check_camera_output,
    check_device_exposure,
    saved_camera_exposure,
    saved_camera_output,
)


class SynchronizationLost(Exception):
    # Each trigger requires one verified frame from every camera.
    pass


def project_exposures(workspace):
    profiles = {
        row['id']: row for row in workspace['opensync']['cameraProfiles']
    }
    files = workspace.get('cameraFiles', {})
    exposures = {}
    for camera in workspace['project']['cameras']:
        slot = camera['slot']
        profile = profiles[camera['profileId']]
        value = saved_camera_exposure(files.get(slot, {}), profile)
        exposures[camera['deviceId']] = camera_exposure(
            value,
            f'{slot} exposure',
            profile,
        )

    return exposures


class FixtureRig:
    source = 'Fixture cameras'
    supports_trigger = True
    min_rate = 0
    max_rate = 30.0

    def __init__(self, workspace):
        self.cameras = camera_records(workspace)
        self.exposures = project_exposures(workspace)
        self.limits = {}
        self.original = dict.fromkeys(self.exposures, 300)
        profiles = {
            row['id']: row for row in workspace['opensync']['cameraProfiles']
        }
        self.outputs = {}
        for camera in workspace['project']['cameras']:
            slot = camera['slot']
            profile = profiles[camera['profileId']]
            self.limits[camera['deviceId']] = (
                max(1, math.ceil(profile.get('minExposureUs') or 1)),
                profile.get('maxExposureUs'),
            )
            record = workspace.get('cameraFiles', {}).get(slot, {})
            output = saved_camera_output(record, profile)
            check_camera_output(slot, output, profile)
            bits = int(output['bitDepth'][4:])
            stages = output['sensorBinning'] + output['pixelBinning']
            factor = 2 ** stages
            width, height = 640 // factor, 384 // factor
            roi = record.get('roi') or {
                'xStart': 0,
                'yStart': 0,
                'xEnd': width,
                'yEnd': height,
            }
            if roi['xEnd'] > width:
                raise ProjectError(f'{slot}: X end exceeds {width}.')
            if roi['yEnd'] > height:
                raise ProjectError(f'{slot}: Y end exceeds {height}.')

            gain_db = max(-120, min(120, output['gainDb']))
            self.outputs[camera['deviceId']] = roi, bits, factor, gain_db

        self.trigger_count = 0
        self.pending = deque()
        self.mode = None

    def open(self):
        pass

    def preview(self, device_id):
        return self._image(device_id, int(time.monotonic() * 3))

    def _image(self, device_id, pose):
        index = next(i for i, camera in enumerate(self.cameras) if camera['deviceId'] == device_id)
        phase = (pose % 60) * math.tau / 60
        dx = 7 * math.sin(phase) + index * 12
        dy = 5 * math.cos(phase) - index * 3

        gain = min(2.1, max(0.08, math.sqrt(self.exposures[device_id] / 300)))
        roi, bits, factor, gain_db = self.outputs[device_id]
        gain *= 10 ** (gain_db / 20)
        width = roi['xEnd'] - roi['xStart']
        height = roi['yEnd'] - roi['yStart']
        dx -= roi['xStart'] * factor
        dy -= roi['yStart'] * factor
        image = Image.new('L', (width, height), 34)
        drawing = ImageDraw.Draw(image)

        def project(x, y):
            projected_x = 78 + x * (1 - y * 0.00024) + y * 0.12 + dx
            projected_y = 36 + y - x * 0.032 + dy
            return projected_x / factor, projected_y / factor

        corners = [
            project(0, 0),
            project(490, 0),
            project(490, 318),
            project(0, 318),
        ]
        drawing.polygon(corners, fill=191)

        for row in range(9):
            for col in range(14):
                x, y = project(24 + 34 * col, 23 + 34 * row)
                r = (7.3 - 0.09 * row) / factor
                drawing.ellipse((x - r, y - r, x + r, y + r), fill=26)
                if row == 4 and col == 6:
                    drawing.line((x - r * 1.8, y, x + r * 1.8, y), fill=26, width=3)
                    drawing.line((x, y - r * 1.8, x, y + r * 1.8), fill=26, width=3)

        levels = [min(255, round(value * gain)) for value in range(256)]

        image = image.point(levels)
        if bits > 8:
            pixels = np.asarray(image, dtype=np.uint16) << (bits - 8)
            image = Image.fromarray(pixels)
            image.info['sensorBits'] = bits

        return image

    def start(self, mode, rate):
        self.pending.clear()
        self.mode = mode
        if mode == 'timed':
            self.period = round(1_000_000_000 / rate)
            self.due = time.perf_counter_ns() + self.period

    def external_trigger(self):
        if self.mode == 'triggered':
            self.trigger_count += 1
            self.pending.append((self.trigger_count, time.perf_counter_ns()))

    def software_trigger(self):
        self.external_trigger()

    def next_group(self):
        if self.mode == 'timed' and time.perf_counter_ns() >= self.due:
            self.trigger_count += 1
            self.pending.append((self.trigger_count, self.due))
            self.due += self.period

        if not self.pending:
            return None

        trigger, timestamp = self.pending.popleft()
        frames = {
            device: {
                'triggerId': trigger,
                'triggerTimeNs': timestamp,
                'exposureUs': exposure,
                'image': self._image(device, trigger),
            }
            for device, exposure in self.exposures.items()
        }

        return trigger, frames

    def stop(self):
        self.mode = None
        self.pending.clear()

    def finish_groups(self):
        stopped = time.perf_counter_ns()
        while self.mode == 'timed' and self.due <= stopped:
            self.trigger_count += 1
            self.pending.append((self.trigger_count, self.due))
            self.due += self.period

        self.mode = None
        while self.pending:
            yield self.next_group()

    def close(self):
        self.stop()
        self.exposures = self.original.copy()


def camera_records(workspace):
    devices = {device['id']: device for device in workspace['opensync']['cameraDevices']}
    records = []

    for assignment in workspace['project']['cameras']:
        device_id = assignment['deviceId']
        records.append(
            {
                'deviceId': device_id,
                'slot': assignment['slot'],
                'serial': devices[device_id]['serial'],
            }
        )

    return records


class HardwareCaptureRig:
    """
    Coordinate the wired calibration inputs and restore camera settings.

    The assigned synchronizer drives the common trigger. Camera input counters identify
    which frames belong to each capture group.
    """

    source = 'Hardware'

    def __init__(self, workspace, camera_devices, synchronizer):
        self.cameras = camera_records(workspace)
        self.exposures = project_exposures(workspace)
        self.camera_devices = camera_devices
        self.synchronizer = synchronizer
        self.workspace = workspace

        self.original = {}
        self.sync_open = False
        self.cameras_open = False
        self.sequence_pending = False

    def _open_sync(self):
        self.supports_trigger = False
        self.min_rate, self.max_rate = 0, None

        assignment = self.workspace['project']['synchronizer']
        if assignment['deviceId'] is not None:
            self.sync_open = True
            self.synchronizer.open(assignment)
            self.supports_trigger = self.synchronizer.supports_trigger
            self.min_rate, self.max_rate = self.synchronizer.rate_limits()

    def _open_cameras(self, cameras):
        self.cameras_open = True
        self.camera_devices.open(cameras)
        self.original = self.camera_devices.exposures().copy()
        limits = self.camera_devices.exposure_limits()
        for camera in cameras:
            device = camera['deviceId']
            check_device_exposure(
                camera['slot'],
                self.exposures[device],
                limits[device],
            )

        return limits

    def open(self):
        self._open_sync()
        self.limits = self._open_cameras(self.cameras)
        self.stop()

    def _apply_exposures(self, values):
        self.camera_devices.set_exposures(values)
        measured = self.camera_devices.exposures()
        for device, value in values.items():
            if measured[device] != value:
                raise ProjectError(f'{device} did not accept {value} µs.')

    def preview(self, device_id):
        camera = next(c for c in self.cameras if c['deviceId'] == device_id)
        try:
            self._open_cameras([camera])
            value = self.exposures[device_id]
            self._apply_exposures({device_id: value})
            return self.camera_devices.preview(device_id)
        finally:
            self._close_cameras()

    def start(self, mode, rate):
        self._open_sync()
        self._open_cameras(self.cameras)
        self._apply_exposures(self.exposures)

        # The adapter owns cleanup of a partially loaded sequence.
        self.synchronizer.prepare_camera_triggers(self.cameras, mode, rate)
        self.sequence_pending = True
        self.camera_devices.arm(self.cameras)
        self.synchronizer.start()

        self.software_wait = deque()
        self.transfer_timeout = 1 + max(self.exposures.values()) / 1_000_000
        self.period = 1 / rate if mode == 'timed' else None
        self.timed_deadline = self._timed_deadline(time.monotonic())

    def _timed_deadline(self, now):
        if self.period is None:
            return None

        return now + self.period + self.transfer_timeout

    def software_trigger(self):
        if not self.supports_trigger:
            raise RuntimeError('The synchronizer does not support a software trigger.')

        self.synchronizer.trigger()
        self.software_wait.append(time.monotonic() + self.transfer_timeout)

    def _observe(self, packet):
        now = time.monotonic()
        if packet:
            self.timed_deadline = self._timed_deadline(now)
            if self.software_wait:
                self.software_wait.popleft()
        elif self.software_wait and now >= self.software_wait[0]:
            message = 'An acknowledged software trigger produced no group.'
            raise SynchronizationLost(message)
        elif self.timed_deadline is not None and now >= self.timed_deadline:
            raise SynchronizationLost('Cameras missed a timed synchronizer trigger.')

        return packet

    def next_group(self):
        self.synchronizer.check_running()
        packet = self.camera_devices.poll_trigger_group()

        return self._observe(packet)

    def _stop_sequence(self):
        if self.sequence_pending:
            self.synchronizer.stop_and_verify()
            self.sequence_pending = False

    def stop(self):
        try:
            self._stop_sequence()
        finally:
            try:
                self._close_cameras()
            finally:
                if self.sync_open and not self.sequence_pending:
                    self.synchronizer.close()
                    self.sync_open = False

    def finish_groups(self):
        self._stop_sequence()
        self.timed_deadline = None

        for packet in self.camera_devices.drain_trigger_groups():
            yield self._observe(packet)

        if self.software_wait:
            message = 'An acknowledged software trigger produced no group.'
            raise SynchronizationLost(message)

    def _close_cameras(self):
        if not self.cameras_open:
            return

        restores_settings = getattr(
            self.camera_devices,
            'restores_camera_settings_on_close',
            False,
        )
        if restores_settings is not True:
            self.camera_devices.disarm_and_drain()
            if self.original:
                self.camera_devices.set_exposures(self.original)
                if self.camera_devices.exposures() != self.original:
                    message = 'The prior camera exposures could not be confirmed.'
                    raise RuntimeError(message)

        self.camera_devices.close()
        self.original = {}
        self.cameras_open = False

    def close(self):
        self.stop()
