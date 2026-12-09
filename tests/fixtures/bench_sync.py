from opencapture.adapters.synchronizer import (
    SynchronizerAdapter,
    SynchronizerCapabilities,
)


class BenchSync(SynchronizerAdapter):
    events = []
    rejected = False

    @classmethod
    def scan(cls):
        return [{
            'id': 'bench-unit-A',
            'name': 'Bench timer',
            'port': 'fixture',
            'serial': '123',
        }], []

    def connect(self, device_id):
        self.events.append(('connect', device_id))
        self.state = 'IDLE'

    def load(self, clock_params, pulse_params):
        self.events.append(('load', clock_params, pulse_params))
        reply = 'refused' if self.rejected else 'accepted'
        self.transcript.append({'command': 'write timing', 'raw': [reply]})
        if self.rejected:
            raise RuntimeError('Bench timer refused timing.')

    def capabilities(self, wiring=None):
        return SynchronizerCapabilities(software_trigger=True)

    def arm(self):
        self.events.append(('arm',))

    def start(self):
        self.events.append(('start',))
        self.state = 'RUNNING'

    def status(self):
        return self.state

    def trigger(self):
        self.events.append(('trigger',))

    def stop(self):
        self.events.append(('stop',))
        self.state = 'IDLE'
        return self.state

    def close(self):
        self.events.append(('close',))
        return self.state


synchronizer_adapter = BenchSync
