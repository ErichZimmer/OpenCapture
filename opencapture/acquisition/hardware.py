from ..adapters.registry import selected_camera


class HardwareDevices:
    def __init__(self, selector, transcript=None, *, adapter_class, registry=None):
        self.registry = registry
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

        self.cameras = {}
        for camera in plan['cameras']:
            identifier = camera['profile']['adapter']
            self.cameras[camera['alias']] = selected_camera(identifier, self.registry)()

        self.cancel_preparation = stop_requested
        self.roles = plan['sequence']['frame_roles']
        self.load_timing(plan['sequence'], stop_requested)

    def load_timing(self, sequence, stop_requested=None):
        self.stopped = False
        self.synchronizer.cancelled = stop_requested
        self.synchronizer.load(sequence['clock_params'], sequence['pulse_params'])

    def apply_idle(self, plan):
        try:
            self.load_timing(plan['sequence'])
        finally:
            self.close()

    def open_camera(self, assignment):
        adapter = self.cameras[assignment['alias']]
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
