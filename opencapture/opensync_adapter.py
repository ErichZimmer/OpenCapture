"""Camera-only OpenSync sequences for calibration over the upstream SCPI transport."""

import csv
import math
import time

from .validation import ProjectError


def exchange_scpi(port, command):
    request = command + ';:SYST:ERR?\r\n'
    port.write(request.encode('ascii'))

    response = port.readline().decode('ascii').strip()
    reply, separator, error = response.rpartition(';')

    if not separator:
        if command.endswith('?'):
            reply = response
            error = port.readline().decode('ascii').strip()
        else:
            error = response

    fields = next(csv.reader([error]), [])
    if not fields or fields[0].strip() not in ('0', '+0'):
        detail = error or 'timeout'
        message = f'OpenSync rejected {command} or did not acknowledge it: {detail}'
        raise RuntimeError(message)

    return reply.strip()


class OpenSyncAdapter:
    def __init__(self, wiring, catalog, serial_factory):
        self.wiring = wiring
        self.devices = {device['id']: device for device in catalog['devices']}
        self.serial_factory = serial_factory

        self.port = None
        self.identified = False
        self.quiescent = {'IDLE', 'ABORTED'}
        self.owns_sequence = False

    def command(self, command):
        return exchange_scpi(self.port, command)

    def open(self, assignment):
        device = self.devices.get(assignment['deviceId'])
        if not device:
            raise RuntimeError('Assign an OpenSync device to this project.')

        self.assignment = assignment
        self.port = self.serial_factory(
            device['port'],
            baudrate=19200,
            timeout=0.75,
            write_timeout=0.75,
        )

        identity = self.command('*IDN?')
        if 'opensync' not in identity.lower() or identity != self.wiring['syncIdentity']:
            message = 'The connected OpenSync identity differs from the capture-host wiring.'
            raise RuntimeError(message)

        self.identified = True
        if self.command(':DEV:STAT?') not in self.quiescent:
            raise RuntimeError('OpenSync must be idle before opening the calibration utility.')

        self.firmware = self.command(':SYST:FIRM:VERS?')
        self.command_version = self.command(':SYST:COMM:VERS?')

    def commands(self):
        # Current upstream firmware omits *TRG. Capability is tied to two connected
        # device readbacks and an explicitly qualified firmware build; never probe by firing.
        builds = self.wiring.get('softwareTriggerBuilds', [])
        connected_build = [self.firmware, self.command_version]

        return {'*TRG'} if connected_build in builds else set()

    def rate_limits(self):
        spacing = max(self.wiring['pulseWidthUs'], self.wiring['maxFrameSkewUs'])

        return 0.001, min(100.0, 500000.0 / spacing)

    def prepare_camera_triggers(self, cameras, mode, rate):
        if self.command(':DEV:STAT?') not in self.quiescent:
            raise RuntimeError('OpenSync did not confirm idle before calibration programming.')

        assignments = self.assignment['outputs']
        functions = {'camera-' + camera['slot'][3:] for camera in cameras}
        active_outputs = {self.wiring['cameras'][camera['serial']]['output'] for camera in cameras}

        for channel in active_outputs:
            if channel > len(assignments) or assignments[channel - 1] not in functions:
                message = 'A wired calibration output is not assigned to a participating camera.'
                raise ProjectError(message)

        if len(assignments) > 8:
            raise ProjectError('This OpenSync adapter supports eight physical outputs.')

        # Disable T0 first and clear every output, including any experiment lamp channels.
        self.owns_sequence = True
        self.command(':PULS0:STAT OFF')
        for channel in range(1, 9):
            self.command(f':PULS{channel}:STAT OFF')

        for channel in [0, *sorted(active_outputs)]:
            self.command(f':PULS{channel}:RES')

        width = self.wiring['pulseWidthUs']
        # Each accepted external event occupies a T0 period. Separate consecutive
        # output edges by more than the camera timestamp verification envelope.
        minimum_period = max(100.0, width + 10.0, 2 * self.wiring['maxFrameSkewUs'] + 1)
        period_us = 1_000_000 / rate if mode == 'timed' else minimum_period

        if width >= period_us:
            raise ProjectError('The camera trigger width must fit inside a timed period.')

        trigger_mode = 'TRIG' if mode == 'triggered' else 'DIS'
        self.command(':PULS0:DIV 250')
        self.command(f':PULS0:PER {period_us:.6f}US')
        self.command(':PULS0:BCO 0')
        self.command(':PULS0:PCO 1')
        self.command(':PULS0:OCO 0')
        self.command(':PULS0:GAT:MOD DIS')
        self.command(f':PULS0:TRIG:MOD {trigger_mode}')
        self.command(':PULS0:TRIG:EDG RIS')

        for channel in sorted(active_outputs):
            prefix = f':PULS{channel}:'
            self.command(prefix + 'SYNC T0')
            self.command(prefix + 'DIV 1')
            self.command(prefix + 'OUTP:LEV ' + self.wiring['outputLevel'])
            self.command(prefix + f'BUF ON,{width}US,OFF,1US')
            self.command(prefix + 'STAT ON')
        self.command(':PULS0:STAT ON')

        for channel in range(1, 9):
            status = self.command(f':PULS{channel}:STAT?')
            expected = '1' if channel in active_outputs else '0'
            if status != expected:
                message = f'OpenSync output {channel} failed calibration readback.'
                raise RuntimeError(message)

        programmed_period = float(self.command(':PULS0:PER?'))
        expected_period = period_us / 1_000_000
        if not math.isclose(programmed_period, expected_period, abs_tol=0.000001):
            raise RuntimeError('OpenSync period readback differs from the requested rate.')

    def start(self):
        self.command(':DEV:START')
        deadline = time.monotonic() + 3

        while time.monotonic() < deadline:
            status = self.command(':DEV:STAT?')
            if status == 'RUNNING':
                self.next_status = time.monotonic() + 0.5
                return
            if status not in ('ARMING', 'IDLE'):
                message = f'OpenSync could not start calibration: {status}'
                raise RuntimeError(message)
            time.sleep(0.015)

        raise RuntimeError('OpenSync did not confirm that the sequence started.')

    def trigger(self):
        if '*TRG' not in self.commands():
            raise RuntimeError('The connected OpenSync build has no qualified *TRG command.')

        self.command('*TRG')

    def check_running(self):
        if time.monotonic() >= self.next_status:
            self.next_status = time.monotonic() + 0.5
            status = self.command(':DEV:STAT?')
            if status != 'RUNNING':
                message = f'OpenSync acquisition reported {status}.'
                raise RuntimeError(message)

    def stop_and_verify(self):
        if not self.identified or not self.owns_sequence:
            return

        status = self.command(':DEV:STAT?')
        if status not in self.quiescent:
            try:
                self.command(':DEV:STOP')
            except RuntimeError:
                if self.command(':DEV:STAT?') not in self.quiescent:
                    raise

        deadline = time.monotonic() + 4
        while self.command(':DEV:STAT?') not in self.quiescent:
            if time.monotonic() >= deadline:
                raise RuntimeError('OpenSync did not confirm that acquisition stopped.')
            time.sleep(0.025)

        self.command(':PULS0:STAT OFF')
        if self.command(':PULS0:STAT?') != '0':
            raise RuntimeError('OpenSync did not confirm that its calibration clock was disabled.')

        self.owns_sequence = False

    def close(self):
        if self.port is not None:
            self.port.close()
            self.port = None
