"""
Simulate one OpenSync sequence and a separate frame cursor for each camera.

Each status poll advances one deterministic device step. Camera reads
consume edges already emitted, including frames still queued after stop.
"""

import numpy as np

from .acquisition import Frame, StreamEvent


class SimulatedCamera:
    def __init__(self, sync, camera):
        self.sync = sync
        self.slot = camera['alias']
        self.serial = camera['serial']
        self.bits = int(camera['pixel_format'].removeprefix('Mono'))
        self.order = 0
        self.armed = False
        self.finishing = False

    def arm(self):
        self.armed = True

    def read(self):
        if not self.armed:
            raise RuntimeError(f'{self.slot} is not armed.')
        if self.order == self.sync.edges:
            return StreamEvent.DRAINED if self.finishing else None

        roles = self.sync.roles
        sample_index, role_index = divmod(self.order, len(roles))
        self.order += 1

        peak = (1 << self.bits) - 1
        sample = sample_index + 1
        pixels = np.array(
            [[int(self.slot[3:]), sample & peak], [self.order & peak, peak]],
            dtype=np.uint8 if self.bits == 8 else np.uint16,
        )
        return Frame(sample, roles[role_index], pixels)

    def finish(self):
        self.finishing = True

    def close(self):
        self.armed = False


class SimulatedDevices:
    def __init__(self, selector):
        self.selector = selector
        self.state = 'IDLE'
        self.edges = 0
        self.physical_wait = None

    def program(self, plan):
        self.roles = tuple(plan['sequence']['frame_roles'])
        self.total = plan['capture']['samples'] * len(self.roles)

        self.edges = 0
        self.state = 'IDLE'
        self.physical_wait = None
        if plan['capture']['start'] == 'physical':
            self.physical_wait = 1

    def open_camera(self, camera):
        return SimulatedCamera(self, camera)

    def status(self):
        if self.physical_wait is not None:
            if self.physical_wait > 0:
                self.physical_wait -= 1
                return 'IDLE'
            self.physical_wait = None
            self.state = 'ARMING'

        observed = self.state
        if observed == 'ARMING':
            self.state = 'RUNNING'
        elif observed == 'RUNNING':
            self.edges += 1
            if self.edges == self.total:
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

    def stop(self):
        self.physical_wait = None
        self.state = 'ABORT_REQUESTED'

    def close(self):
        self.physical_wait = None
