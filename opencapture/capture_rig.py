"""Calibration camera/trigger boundary and the built-in deterministic fixture rig."""

import math
import time
from collections import deque

from PIL import Image, ImageDraw


class SynchronizationLost(Exception):
    """A trigger could not be matched to one verified frame from every camera."""


class FixtureRig:
    source = 'Fixture cameras'
    supports_trigger = True
    min_rate = 0.001
    max_rate = 30.0

    def __init__(self, workspace):
        self.cameras = camera_records(workspace)
        self.exposures = {camera['deviceId']: 300.0 for camera in self.cameras}
        self.limits = {device: (1.0, 1_000_000.0) for device in self.exposures}
        self.original = self.exposures.copy()

        self.trigger_count = 0
        self.pending = deque()
        self.mode = None

    def open(self):
        pass

    def set_exposures(self, values):
        self.exposures.update(values)

    def preview(self, device_id):
        return self._image(device_id, int(time.monotonic() * 3))

    def _image(self, device_id, pose):
        index = next(i for i, camera in enumerate(self.cameras) if camera['deviceId'] == device_id)
        phase = (pose % 60) * math.tau / 60
        dx = 7 * math.sin(phase) + index * 12
        dy = 5 * math.cos(phase) - index * 3

        gain = min(2.1, max(0.08, math.sqrt(self.exposures[device_id] / 300)))
        image = Image.new('L', (640, 384), 34)
        drawing = ImageDraw.Draw(image)

        def project(x, y):
            projected_x = 78 + x * (1 - y * 0.00024) + y * 0.12 + dx
            projected_y = 36 + y - x * 0.032 + dy
            return projected_x, projected_y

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
                r = 7.3 - 0.09 * row
                drawing.ellipse((x - r, y - r, x + r, y + r), fill=26)
                if row == 4 and col == 6:
                    drawing.line((x - r * 1.8, y, x + r * 1.8, y), fill=26, width=3)
                    drawing.line((x, y - r * 1.8, x, y + r * 1.8), fill=26, width=3)

        levels = [min(255, round(value * gain)) for value in range(256)]

        return image.point(levels)

    def start(self, mode, rate):
        self.pending.clear()
        self.mode = mode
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
                'triggerWindowNs': (timestamp, timestamp),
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


class BaslerOpenSyncRig:
    """Connect shared camera and synchronizer adapters acquired from the capture host.

    The synchronizer adapter supplies firmware capabilities and a camera-only common trigger
    sequence. The camera adapter returns full-resolution frames with verified trigger identities
    and a triggerWindowNs pair in the host perf_counter_ns clock for each frame.
    """

    source = 'Basler / OpenSync'

    def __init__(self, workspace, basler, opensync):
        self.cameras = camera_records(workspace)
        self.basler = basler
        self.opensync = opensync
        self.workspace = workspace

        self.original = {}
        self.sync_open = False
        self.cameras_open = False

    def open(self):
        self.supports_trigger = False
        self.min_rate, self.max_rate = 0.001, 100

        assignment = self.workspace['project']['synchronizer']
        if assignment['deviceId'] is not None:
            self.sync_open = True
            self.opensync.open(assignment)
            self.supports_trigger = '*TRG' in self.opensync.commands()
            self.min_rate, self.max_rate = self.opensync.rate_limits()

        self.cameras_open = True
        self.basler.open(self.cameras)
        self.original = self.basler.exposures()
        self.exposures = self.original.copy()
        self.limits = self.basler.exposure_limits()

    def set_exposures(self, values):
        self.basler.set_exposures(values)
        self.exposures = self.basler.exposures()

    def preview(self, device_id):
        return self.basler.preview(device_id)

    def start(self, mode, rate):
        self.opensync.prepare_camera_triggers(self.cameras, mode, rate)
        self.basler.arm(self.cameras)
        self.opensync.start()

        self.software_wait = deque()
        self.transfer_ns = 1_000_000_000 + round(max(self.exposures.values()) * 1_000)
        self.period_ns = round(1_000_000_000 / rate) if mode == 'timed' else 0
        self.timed_by = time.perf_counter_ns() + self.period_ns * 3 // 2

    def software_trigger(self):
        if not self.supports_trigger:
            raise RuntimeError('The connected OpenSync firmware does not support *TRG.')

        sent = time.perf_counter_ns()
        self.opensync.trigger()
        self.software_wait.append((sent, time.perf_counter_ns() + self.transfer_ns))

    def _observe(self, packet, now):
        if not packet:
            if self.software_wait and now >= self.software_wait[0][1]:
                message = 'An acknowledged OpenSync trigger produced no camera group.'
                raise SynchronizationLost(message)

            if self.period_ns and now >= self.timed_by + self.transfer_ns:
                raise SynchronizationLost('The cameras missed a timed OpenSync trigger.')

            return packet

        _, frames = packet
        first = min(frame['triggerWindowNs'][0] for frame in frames.values())
        last = max(frame['triggerWindowNs'][1] for frame in frames.values())

        if self.period_ns:
            if first > self.timed_by:
                raise SynchronizationLost('The cameras missed a timed OpenSync trigger.')
            self.timed_by = last + self.period_ns * 3 // 2

        if self.software_wait:
            sent, deadline = self.software_wait[0]
            if first > deadline:
                message = 'An acknowledged OpenSync trigger produced no camera group.'
                raise SynchronizationLost(message)
            if last >= sent:
                self.software_wait.popleft()

        return packet

    def next_group(self):
        # The adapter returns None while waiting. A missing/overtriggered frame raises
        # SynchronizationLost. A camera-local frame counter is not a common trigger ID.
        self.opensync.check_running()
        packet = self.basler.poll_trigger_group()

        return self._observe(packet, time.perf_counter_ns())

    def stop(self):
        if self.sync_open:
            self.opensync.stop_and_verify()
        if self.cameras_open:
            self.basler.disarm_and_drain()

    def finish_groups(self):
        stop_requested = time.perf_counter_ns()
        self.opensync.stop_and_verify()

        for packet in self.basler.drain_trigger_groups():
            yield self._observe(packet, time.perf_counter_ns())

        # If every camera missed an issued edge, no camera counter can start a timeout.
        # Let in-flight frames finish even if Stop immediately followed the command.
        while self.software_wait or (self.period_ns and self.timed_by <= stop_requested):
            packet = self.basler.poll_trigger_group()
            packet = self._observe(packet, time.perf_counter_ns())
            if packet:
                yield packet
            else:
                time.sleep(0.002)

    def close(self):
        self.stop()

        if self.cameras_open:
            if self.original:
                self.basler.set_exposures(self.original)
                if self.basler.exposures() != self.original:
                    raise RuntimeError('The prior camera exposures could not be confirmed.')
                self.original = {}
            self.basler.close()
            self.cameras_open = False

        if self.sync_open:
            self.opensync.close()
            self.sync_open = False
