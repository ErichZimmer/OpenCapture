"""
Simulate one OpenSync sequence and a separate frame cursor for each camera.

Camera edges follow the programmed timing on the controller clock.
Camera reads consume emitted edges, including frames queued after stop.
"""

import math
import time

import numpy as np

from .controller import Frame, StreamEvent
from .sequence import finite_waveform


def simulated_region(camera):
    # The two-pixel test pattern bottoms out at one output pixel.
    size = 1 if camera.get('sensor_binning') else 2
    roi = camera.get('roi')
    if roi is None:
        return 0, 0, size, size

    for axis in ('x', 'y'):
        if roi[axis + 'End'] > size:
            slot = camera['alias']
            raise ValueError(f'{slot}: {axis.upper()} end exceeds {size}.')

    return roi['xStart'], roi['yStart'], roi['xEnd'], roi['yEnd']


class SimulatedCamera:
    def __init__(self, sync, camera):
        self.sync = sync
        self.slot = camera['alias']
        self.serial = camera['serial']
        self.bits = int(camera['pixel_format'].removeprefix('Mono'))
        gain_db = max(-120, min(120, camera.get('gain_db', 0)))
        self.binned = camera.get('sensor_binning', False)
        self.gain = 10 ** (gain_db / 20)
        self.region = simulated_region(camera)
        self.order = 0
        self.armed = False
        self.end_order = None

    @property
    def finishing(self):
        return self.end_order is not None

    def arm(self):
        self.first_edge = self.sync.current_edges()
        self.armed = True

    def read_event(self):
        return None

    def frame_size_bytes(self):
        x, y, right, bottom = self.region
        return (right - x) * (bottom - y) * (1 if self.bits == 8 else 2)

    def read(self):
        if not self.armed:
            raise RuntimeError(f'{self.slot} is not armed.')
        if self.finishing and self.order >= self.end_order:
            return StreamEvent.DRAINED

        edge = self.first_edge + self.order
        if edge >= self.sync.edges:
            return None

        roles = self.sync.roles
        awaiting_pulse = edge >= self.sync.illuminated
        if awaiting_pulse and not self.finishing:
            return None

        sample_index, role_index = divmod(edge, len(roles))
        self.order += 1

        peak = (1 << self.bits) - 1
        sample = sample_index + 1
        x, y, right, bottom = self.region
        first = sample & peak if self.binned else int(self.slot[3:])
        pattern = (first, sample & peak, self.order & peak, peak)
        pattern = [min(peak, round(n * self.gain)) for n in pattern]
        pixels = np.array(
            [
                [pattern[2 * row + col] for col in range(x, right)]
                for row in range(y, bottom)
            ],
            dtype=np.uint8 if self.bits == 8 else np.uint16,
        )

        if awaiting_pulse:
            return Frame(None, None, pixels)
        return Frame(sample, roles[role_index], pixels)

    def finish(self):
        if not self.finishing:
            self.end_order = self.sync.current_edges() - self.first_edge
        return self.end_order

    def close(self):
        self.armed = False


class SimulatedDevices:
    def __init__(self, selector, *, clock=time.monotonic):
        self.selector = selector
        self.clock = clock
        self.state = 'IDLE'
        self.edges = 0
        self.physical_wait = None

    def program(self, plan):
        for camera in plan['cameras']:
            simulated_region(camera)

        sequence = plan['sequence']
        self.roles = tuple(sequence['frame_roles'])
        events = sequence['events_per_sample']
        waveform = finite_waveform(plan)
        shift = waveform.event_shift_us
        self.offsets = [
            (shift + event['offset_us']) / 1_000_000
            for event in events
            if event['camera_outputs']
        ]
        if self.roles == ('A', 'B') and len(self.offsets) == 1:
            # A native shutter opens B internally after Exposure 1 and the gap.
            interval = sequence['programmed_ab_spacing_us']
            delay = plan['cameras'][0]['profile']['triggerDelayUs']
            self.offsets.append((shift + delay + interval) / 1_000_000)

        pulse_ends = [
            (shift + event['offset_us'] + event['illumination_duration_us']) / 1_000_000
            for event in events
            if event['illumination_output'] is not None
        ]
        # Both autocorrelation pulses illuminate the same camera frame.
        if self.roles == ('autocorrelation',):
            pulse_ends = [max(pulse_ends)]
        self.light_offsets = pulse_ends
        self.sample_duration = waveform.end_us / 1_000_000

        capture = plan['capture']
        self.total = capture['samples'] * len(self.roles)
        self.frequency = capture['repetition_frequency_hz']
        self.warm_up = capture['warm_up_triggers'] or 0
        self.sequence_end = None
        if self.frequency is not None:
            final_period = self.warm_up + capture['samples'] - 1
            self.sequence_end = final_period / self.frequency + self.sample_duration

        self.skips = capture['trigger_skips'] or 0
        self.skips_left = self.skips
        self.first_edge_at = None

        self.edges = 0
        self.illuminated = 0
        self.state = 'IDLE'
        self.physical_wait = None
        if plan['capture']['start'] == 'physical':
            self.physical_wait = 1

    def open_camera(self, camera):
        return SimulatedCamera(self, camera)

    def _timed_count(self, elapsed, offsets):
        due = 0
        for offset in offsets:
            periods = math.floor((elapsed - offset) * self.frequency)
            due += max(0, periods + 1 - self.warm_up)

        return min(self.total, due)

    def _update_timed_edges(self, now):
        elapsed = now - self.running_since
        self.edges = self._timed_count(elapsed, self.offsets)
        self.illuminated = self._timed_count(elapsed, self.light_offsets)

    def _external_input(self, now):
        if self.skips_left:
            self.skips_left -= 1
            return

        self.skips_left = self.skips
        if self.warm_up:
            self.warm_up -= 1
            return

        self.sample_base = self.edges
        self.first_edge_at = now

    def _update_external_edges(self, now):
        if self.first_edge_at is None:
            return

        due = sum(now >= self.first_edge_at + offset for offset in self.offsets)
        lit = sum(now >= self.first_edge_at + offset for offset in self.light_offsets)
        self.edges = self.sample_base + due
        self.illuminated = self.sample_base + lit

        if now >= self.first_edge_at + self.sample_duration:
            self.first_edge_at = None

    def status(self):
        if self.physical_wait is not None:
            if self.physical_wait > 0:
                self.physical_wait -= 1
                return 'IDLE'
            self.physical_wait = None
            self.state = 'ARMING'

        observed = self.state
        if observed == 'ARMING':
            self.running_since = self.clock()
            self.state = 'RUNNING'
        elif observed == 'RUNNING':
            now = self.clock()
            if self.frequency is None:
                if self.first_edge_at is None and self.edges < self.total:
                    self._external_input(now)
                self._update_external_edges(now)
                finished = self.first_edge_at is None
            else:
                self._update_timed_edges(now)
                finished = now - self.running_since >= self.sequence_end

            if self.edges == self.total and finished:
                self.state = 'DISARMING'
        elif observed == 'DISARMING':
            self.state = 'IDLE'
        elif observed == 'ABORT_REQUESTED':
            self.state = 'ABORTING'
        elif observed == 'ABORTING':
            self.state = 'ABORTED'

        return observed

    def start(self):
        self.state = 'ARMING'

    def current_edges(self):
        if self.state == 'RUNNING':
            now = self.clock()
            if self.frequency is None:
                self._update_external_edges(now)
            else:
                self._update_timed_edges(now)

        return self.edges

    def stop(self):
        self.current_edges()
        self.physical_wait = None
        self.state = 'ABORT_REQUESTED'

    def close(self):
        self.physical_wait = None
