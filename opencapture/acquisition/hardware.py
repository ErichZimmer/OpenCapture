from ..adapters.registry import selected_camera
from ..validation import check_device_exposure


class HardwareDevices:
    def __init__(self, selector, transcript=None, *, adapter_class, registry=None):
        self.registry = registry
        self.idle_camera = None
        self.synchronizer = adapter_class(transcript=transcript)
        self.transcript = self.synchronizer.transcript
        self.connection = self.synchronizer.open(selector)
        self.connection.__enter__()
        self.diagnostics = {}
        self.stopped = False
        self.closed = False

    def program(self, plan):
        self.program_until_stopped(plan, None)

    def program_until_stopped(self, plan, stop_requested):
        capture = plan['capture']
        if capture['start'] not in self.synchronizer.capabilities().start_modes:
            message = 'The synchronizer does not support the selected start mode.'
            raise ValueError(message)

        self.camera_adapters = {}
        for camera in plan['cameras']:
            identifier = camera['profile']['adapter']
            driver = selected_camera(identifier, self.registry)
            self.camera_adapters[camera['alias']] = driver()

        self.cancel_preparation = stop_requested
        self.roles = plan['sequence']['frame_roles']
        self.load_timing(plan['sequence'], stop_requested)

    def load_timing(self, sequence, stop_requested=None):
        self.stopped = False
        self.synchronizer.cancelled = stop_requested
        self.synchronizer.load(sequence['clock_params'], sequence['pulse_params'])

    def apply_idle(self, plan):
        try:
            self.send(plan)
        finally:
            self.close()

    def send(self, plan, cancelled=None):
        for camera in plan['cameras']:
            if cancelled is not None and cancelled.is_set():
                return

            identifier = camera['profile']['adapter']
            driver = selected_camera(identifier, self.registry)
            self.idle_camera = driver()
            rejected = None
            try:
                with self.idle_camera.open(camera):
                    try:
                        self.idle_camera.configure_output(camera)
                        if camera.get('shutter_mode') != 'piv_fixed':
                            value = camera['exposure_us']
                            check_device_exposure(
                                camera['alias'],
                                value,
                                self.idle_camera.exposure_limits,
                            )
                            self.idle_camera.set_exposure(value)
                            if self.idle_camera.exposure_us != value:
                                slot = camera['alias']
                                raise ValueError(f'{slot} did not accept {value} µs.')
                    except Exception as error:
                        rejected = error
            except Exception as error:
                slot = camera['alias']
                message = f'{slot} camera session: {error}'
                if rejected is not None:
                    message = f'{rejected}. {message}'
                raise RuntimeError(message) from error

            # Only retry cleanup if the session failed to exit.
            self.idle_camera = None
            if rejected is not None:
                raise rejected

        if cancelled is None or not cancelled.is_set():
            self.load_timing(plan['sequence'], cancelled)

    def open_camera(self, assignment):
        adapter = self.camera_adapters[assignment['alias']]
        if assignment.get('shutter_mode') != 'piv_fixed':
            check_device_exposure(
                assignment['alias'],
                assignment['exposure_us'],
                adapter.exposure_limits,
            )

        stream = adapter.create_stream(assignment, self.roles, self.cancel_preparation)
        self.diagnostics[stream.slot] = getattr(stream, 'diagnostics', {})
        return stream

    def arm_sequence(self):
        self.stopped = False
        self.synchronizer.arm()

    def status(self):
        return self.synchronizer.status()

    def start(self):
        self.synchronizer.start()

    def stop(self):
        if self.closed:
            return self.synchronizer.closed_status

        if not self.stopped:
            self.stop_status = self.synchronizer.stop()
            self.stopped = True

        return self.stop_status

    def disarm_sequence(self):
        if not self.stopped:
            disarm = getattr(self.synchronizer, 'disarm_sequence', self.stop)
            return disarm()

    def close(self):
        try:
            return self._close_synchronizer()
        finally:
            if self.idle_camera is not None:
                self.idle_camera.close()
                self.idle_camera = None

    def _close_synchronizer(self):
        if self.closed:
            return self.synchronizer.closed_status

        if self.connection is None:
            # A failed context exit consumes the generator.
            self.synchronizer.closed_status = self.synchronizer.close()
        else:
            connection, self.connection = self.connection, None
            connection.__exit__(None, None, None)

        self.closed = True
        return self.synchronizer.closed_status
