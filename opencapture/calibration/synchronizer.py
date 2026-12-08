import time

from ..acquisition.controller import QUIESCENT
from ..acquisition.sequence import camera_only_plan, synchronizer_config
from ..adapters.registry import selected_synchronizer
from ..experiment import saved_synchronizer_selector
from ..validation import ProjectError
from .cameras import camera_wiring


class CalibrationSynchronizer:
    def __init__(self, wiring, catalog, registry=None, *, assignments=None):
        self.wiring = wiring
        fallback = wiring['pulseWidthUs']
        self.widths = {
            device: row['profile'].get('triggerTtlWidthUs', fallback)
            for device, row in (assignments or {}).items()
        }
        self.max_width = max(self.widths.values(), default=fallback)

        self.devices = {row['id']: row for row in catalog['devices']}
        self.profiles = {row['id']: row for row in catalog['profiles']}
        self.registry = registry
        self.capture = None
        self.connection = None

    def open(self, assignment):
        device = self.devices.get(assignment['deviceId'])
        if device is None:
            raise ProjectError('Assign a synchronizer to this project.')

        self.assignment = assignment
        identifier = self.profiles[assignment['profileId']]['adapter']
        adapter = selected_synchronizer(identifier, self.registry)
        selector = saved_synchronizer_selector(device, identifier)
        expected = self.wiring.get('syncIdentity')
        if expected is None:
            adapter.validate_selector(selector)

        self.capture = adapter()
        connection = self.capture.open(selector)
        connection.__enter__()
        self.connection = connection
        identity = getattr(self.capture, 'identity', selector)
        if expected is not None and identity != expected:
            raise RuntimeError('Synchronizer identity differs from host wiring.')
        if self.capture.status() not in QUIESCENT:
            raise RuntimeError('The synchronizer must be idle before calibration.')

        self.features = self.capture.capabilities(self.wiring)

    @property
    def supports_trigger(self):
        return self.features.software_trigger

    def rate_limits(self):
        maximum = 1_000_000 / (self.max_width + 1)
        if self.features.max_rate_hz is not None:
            maximum = min(maximum, self.features.max_rate_hz)

        return self.features.min_rate_hz or 0, maximum

    def prepare_camera_triggers(self, cameras, mode, rate):
        if 'software' not in self.features.start_modes:
            raise ProjectError('Calibration requires synchronizer software start.')

        assignments = self.assignment['outputs']
        functions = {'camera-' + camera['slot'][3:] for camera in cameras}
        routed = []

        for camera in cameras:
            channel = camera_wiring(self.wiring, camera)['output']
            if channel is None:
                slot = camera['slot']
                raise ProjectError(f'Assign a synchronizer output for {slot}.')
            routed_to = assignments[channel - 1] if channel <= len(assignments) else None
            if routed_to not in functions:
                raise ProjectError('A wired output has no participating camera.')

            width = self.widths.get(
                camera.get('deviceId'),
                self.wiring['pulseWidthUs'],
            )
            routed.append(
                {
                    'profile': {'triggerTtlWidthUs': width},
                    'opensync_output': channel,
                    'trigger_edge': 'rising',
                }
            )

        plan = camera_only_plan(
            routed,
            assignments,
            mode,
            rate,
            self.max_width,
            self.wiring.get('outputLevel', 'LVTTL'),
            self.profiles[self.assignment['profileId']],
        )
        signals = plan['opensync']
        if 'outputLevel' not in self.wiring and 'outputLevels' in self.assignment:
            signals['output_levels'] = self.assignment['outputLevels']

        profile = signals['profile']
        for kind, capability in (
            ('trigger', 'externalTrigger'),
            ('gate', 'externalGate'),
        ):
            key = f'{kind}Voltages'
            if key in self.assignment and profile[capability]:
                signals[f'{kind}_voltages'] = self.assignment[key]

        clock, pulses = synchronizer_config(plan)
        self.capture.load(clock, pulses)

    def start(self):
        self.capture.arm()
        self.capture.start()
        deadline = time.monotonic() + 3

        while time.monotonic() < deadline:
            status = self.capture.status()
            if status == 'RUNNING':
                self.next_status = time.monotonic() + 0.5
                return
            if status not in ('ARMING', 'IDLE'):
                raise RuntimeError(f'Calibration could not start. Device reported {status}.')

            time.sleep(0.015)

        raise RuntimeError('Synchronizer did not confirm sequence start.')

    def trigger(self):
        if not self.supports_trigger:
            raise RuntimeError('The synchronizer has no software trigger.')

        self.capture.trigger()

    def check_running(self):
        if time.monotonic() < self.next_status:
            return

        self.next_status = time.monotonic() + 0.5
        status = self.capture.status()
        if status != 'RUNNING':
            raise RuntimeError(f'Synchronizer calibration reported {status}.')

    def stop_and_verify(self):
        if self.capture is not None:
            status = self.capture.stop()
            if status is None:
                status = self.capture.status()
            if status not in QUIESCENT:
                message = f'Calibration stop was not confirmed: {status}.'
                raise RuntimeError(message)

    def close(self):
        if self.connection is not None:
            connection, self.connection = self.connection, None
            connection.__exit__(None, None, None)
        elif self.capture is not None:
            self.capture.close()

        self.capture = None
