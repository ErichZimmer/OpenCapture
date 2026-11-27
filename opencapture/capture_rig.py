"""Calibration camera/trigger boundary and the built-in deterministic fixture rig."""

import math
import time
from collections import deque
from PIL import Image, ImageDraw


class SynchronizationLost(Exception):
    """A trigger could not be matched to one verified frame from every camera."""


class FixtureRig:
    source = "Fixture cameras"
    supports_trigger = True
    min_rate = 0.001
    max_rate = 30.0

    def __init__(self, workspace):
        self.cameras = camera_records(workspace)
        self.exposures = {camera["deviceId"]: 300.0 for camera in self.cameras}
        self.limits = {key: (1.0, 1000000.0) for key in self.exposures}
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
        index = next(i for i, camera in enumerate(self.cameras) if camera["deviceId"] == device_id)
        phase = (pose % 60) * math.tau / 60
        dx = 7 * math.sin(phase) + index * 12
        dy = 5 * math.cos(phase) - index * 3
        gain = min(2.1, max(.08, math.sqrt(self.exposures[device_id] / 300)))
        image = Image.new("L", (640, 384), 34)
        drawing = ImageDraw.Draw(image)
        def project(x, y):
            return (78 + x * (1 - y * .00024) + y * .12 + dx, 36 + y - x * .032 + dy)
        drawing.polygon([project(0, 0), project(490, 0), project(490, 318), project(0, 318)], fill=191)
        for row in range(9):
            for col in range(14):
                x, y = project(24 + 34 * col, 23 + 34 * row)
                r = 7.3 - .09 * row
                drawing.ellipse((x-r, y-r, x+r, y+r), fill=26)
                if row == 4 and col == 6:
                    drawing.line((x-r*1.8, y, x+r*1.8, y), fill=26, width=3)
                    drawing.line((x, y-r*1.8, x, y+r*1.8), fill=26, width=3)
        return image.point([min(255, round(value * gain)) for value in range(256)])

    def start(self, mode, rate):
        self.pending.clear()
        self.mode = mode
        self.period = round(1000000000 / rate)
        self.due = time.perf_counter_ns() + self.period

    def external_trigger(self):
        if self.mode == "triggered":
            self.trigger_count += 1
            self.pending.append((self.trigger_count, time.perf_counter_ns()))

    def software_trigger(self):
        self.external_trigger()

    def next_group(self):
        if self.mode == "timed" and time.perf_counter_ns() >= self.due:
            self.trigger_count += 1
            self.pending.append((self.trigger_count, self.due))
            self.due += self.period
        if not self.pending:
            return None
        trigger, timestamp = self.pending.popleft()
        frames = {device: {"triggerId": trigger, "triggerWindowNs": (timestamp, timestamp),
                           "exposureUs": exposure, "image": self._image(device, trigger)}
                  for device, exposure in self.exposures.items()}
        return trigger, frames

    def stop(self):
        self.mode = None
        self.pending.clear()

    def finish_groups(self):
        stopped = time.perf_counter_ns()
        while self.mode == "timed" and self.due <= stopped:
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
    devices = {device["id"]: device for device in workspace["opensync"]["cameraDevices"]}
    return [{"deviceId": item["deviceId"], "slot": item["slot"], "serial": devices[item["deviceId"]]["serial"]}
            for item in workspace["project"]["cameras"]]


class BaslerOpenSyncRig:
    """Connect shared camera and synchronizer adapters acquired from the capture host.

    The synchronizer adapter supplies firmware capabilities and a camera-only common trigger
    sequence. The camera adapter returns full-resolution frames with verified trigger identities
    and a triggerWindowNs pair in the host perf_counter_ns clock for each frame.
    """

    source = "Basler / OpenSync"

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
        self.min_rate, self.max_rate = .001, 100
        assignment = self.workspace["project"]["synchronizer"]
        if assignment["deviceId"] is not None:
            self.sync_open = True
            self.opensync.open(assignment)
            self.supports_trigger = "*TRG" in self.opensync.commands()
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

    def software_trigger(self):
        if not self.supports_trigger:
            raise RuntimeError("The connected OpenSync firmware does not support *TRG.")
        self.opensync.trigger()

    def next_group(self):
        # The adapter returns None while waiting. A missing/overtriggered frame raises
        # SynchronizationLost. A camera-local frame counter is not a common trigger ID.
        self.opensync.check_running()
        return self.basler.poll_trigger_group()

    def stop(self):
        if self.sync_open:
            self.opensync.stop_and_verify()
        if self.cameras_open:
            self.basler.disarm_and_drain()

    def finish_groups(self):
        self.opensync.stop_and_verify()
        yield from self.basler.drain_trigger_groups()

    def close(self):
        self.stop()
        if self.cameras_open:
            if self.original:
                self.basler.set_exposures(self.original)
                if self.basler.exposures() != self.original:
                    raise RuntimeError("The prior camera exposures could not be confirmed.")
                self.original = {}
            self.basler.close()
            self.cameras_open = False
        if self.sync_open:
            self.opensync.close()
            self.sync_open = False
