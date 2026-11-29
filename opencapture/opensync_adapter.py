import csv
import math
import re
import time
from dataclasses import dataclass

from .validation import ProjectError


SCPI_REPLY_TIMEOUT = 1.5
MAX_SCPI_REPLY_BYTES = 4096


class CommandRejected(RuntimeError):
    def __init__(self, command, reply, code):
        super().__init__(f'OpenSync rejected {command}: {reply}')
        self.code = code


def exchange_scpi(port, command, transcript=None):
    request = command + ';:SYST:ERR?\r\n'
    record = {'command': command, 'raw': []}
    if transcript is not None:
        transcript.append(record)

    remaining = MAX_SCPI_REPLY_BYTES

    def read_line():
        nonlocal remaining
        line = bytearray()
        try:
            while remaining and time.monotonic() < deadline:
                byte = port.read(1)
                if not byte:
                    break

                line.extend(byte)
                remaining -= len(byte)
                if byte == b'\n':
                    return line.decode('ascii').strip()
        finally:
            raw = line.decode('ascii', errors='backslashreplace')
            record['raw'].append(raw.rstrip('\r\n'))

        message = f'Incomplete OpenSync reply to {command}: {raw!r}'
        raise RuntimeError(message)

    try:
        port.write(request.encode('ascii'))
        if transcript is not None and command == ':DEV:START':
            record['write_completed_ns'] = time.perf_counter_ns()

        deadline = time.monotonic() + SCPI_REPLY_TIMEOUT
        response = read_line()
        reply, separator, error = response.rpartition(';')

        if not separator:
            error = response
            # Some transports send the query and error queue on separate lines.
            if command.endswith('?') and not re.match(r'^[+-]?\d+\s*,\s*"', response):
                reply = response
                error = read_line()

        fields = next(csv.reader([error]), [])
        if not fields or not fields[0].strip().lstrip('+-').isdigit():
            raise RuntimeError(f'Invalid OpenSync acknowledgement: {error!r}')

        code = int(fields[0])
        if code:
            raise CommandRejected(command, error, code)
        if command.endswith('?') and not reply.strip():
            raise RuntimeError(f'Missing query reply to {command}.')

        record['reply'] = reply.strip()
        return record['reply']
    except Exception as error:
        record['error'] = str(error)
        raise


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


@dataclass(frozen=True)
class FiniteWaveform:
    buffers: dict
    event_shift_us: float
    end_us: float


def finite_waveform(plan):
    sync = plan['opensync']
    laser = sync['laser_profile']
    events = plan['sequence']['events_per_sample']
    pulses = {}
    falling = {
        row['opensync_output'] for row in plan['cameras'] if row['trigger_edge'] == 'falling'
    }
    delay = plan['capture']['trigger_delay_us'] or 0

    for event in events:
        at = event['offset_us']
        for channel in event['camera_outputs']:
            start = at - 1 if channel in falling else at
            pulses.setdefault(channel, []).append((start, 1))

        light = event['illumination_output']
        if light is None:
            continue

        width = event['illumination_duration_us']
        pulses.setdefault(light, []).append((at, width))
        if laser['kind'] == 'flashlamp':
            number = int(sync['outputs'][light - 1][-1])
            oscillator = laser['oscillators'][number - 1]
            full = oscillator['fullPowerDelayUs']
            low = oscillator['lowPowerDelayUs']
            if full is None or low is None:
                raise ProjectError('Set the flashlamp power delays in the laser profile.')

            energy = plan['capture']['pulse_energy_percent'] / 100
            lead = low + (full - low) * energy
            lamp = sync['outputs'].index(f'flashlamp-{number}') + 1
            lamp_width = oscillator['flashlampWidthUs']
            pulses.setdefault(lamp, []).append((at - lead, 1 if lamp_width is None else lamp_width))

    first = min(at for output in pulses.values() for at, _ in output)
    if plan['capture']['timing'] == 'hardware':
        if first + delay < 0:
            message = f'The external trigger delay must allow {-first:g} µs of pulse lead.'
            raise ProjectError(message)
        shift = delay
    else:
        shift = -min(0, first)

    buffers = {}
    last_end = 0
    for channel, output in pulses.items():
        cursor = 0
        segments = []
        for at, width in sorted(output):
            gap = at + shift - cursor
            if gap < 0 or (gap == 0 and segments):
                raise ProjectError(f'OpenSync output {channel} has overlapping pulses.')
            if gap:
                segments.extend(('OFF', gap))
            segments.extend(('ON', width))
            cursor = at + shift + width

        segments.extend(('OFF', 0.044))
        if len(segments) > 12:
            raise ProjectError(f'OpenSync output {channel} exceeds six waveform segments.')
        buffers[channel] = segments
        last_end = max(cursor + 0.044, last_end)

    return FiniteWaveform(buffers, shift, last_end)


def finite_settings(plan):
    capture = plan['capture']
    sync = plan['opensync']
    extra_inputs = sync['gate'][1:] + sync['trigger'][1:]
    if len(sync['outputs']) > 8 or any(mode != 'disabled' for mode in extra_inputs):
        raise ProjectError('OpenSync supports eight outputs, one trigger and one gate.')

    waveform = finite_waveform(plan)
    buffers = waveform.buffers
    last_end = waveform.end_us
    frequency = capture['repetition_frequency_hz']
    period = 1_000_000 / frequency if frequency else math.ceil(last_end + 1)
    if period < last_end:
        raise ProjectError('The complete OpenSync waveform must fit in the sample period.')

    warm_up = capture['warm_up_triggers'] or 0
    samples = capture['samples']
    skips = capture['trigger_skips'] or 0
    bursts = (samples + warm_up) * (1 + skips)
    initial_wait = warm_up * (1 + skips) + skips
    if bursts > 30_000_000:
        raise ProjectError('OpenSync supports at most 30,000,000 clock bursts.')

    divider = max(1, math.ceil(period / 10_000_000))
    settings = [
        (':PULS0:DIV', divider),
        (':PULS0:PER', f'{period:.12g}US'),
        (':PULS0:BCO', bursts),
        (':PULS0:PCO', 1),
        (':PULS0:OCO', 0),
    ]
    trigger = next(iter(sync['trigger']), 'disabled')
    gate = next(iter(sync['gate']), 'disabled')
    settings.append((':PULS0:TRIG:MOD', 'DIS' if trigger == 'disabled' else 'TRIG'))
    settings.append((':PULS0:TRIG:EDG', 'FALL' if trigger == 'falling' else 'RIS'))
    settings.append((':PULS0:GAT:MOD', 'DIS' if gate == 'disabled' else 'PULS'))
    settings.append((':PULS0:GAT:LOG', 'LOW' if gate == 'active-low' else 'HIGH'))

    for channel in range(1, 9):
        prefix = f':PULS{channel}:'
        if channel in buffers:
            parts = [
                f'{part:.12g}US' if i % 2 else part
                for i, part in enumerate(buffers[channel])
            ]
            settings.extend([
                (prefix + 'SYNC', 'T0'),
                (prefix + 'DIV', 1),
                (prefix + 'WCO', initial_wait),
                (prefix + 'BCO', samples),
                (prefix + 'PCO', 1),
                (prefix + 'OCO', skips),
                (prefix + 'CGAT:MOD', 'DIS'),
                (prefix + 'OUTP:LEV', 'LVT'),
                (prefix + 'BUF', ','.join(parts)),
            ])
        settings.append((prefix + 'STAT', int(channel in buffers)))

    settings.append((':PULS0:STAT', 0))
    return settings


def _setting_matches(command, requested, reply):
    if command.endswith(':PER'):
        seconds = float(requested.removesuffix('US')) / 1_000_000
        return math.isclose(float(reply), seconds, rel_tol=1e-10, abs_tol=1e-12)

    if command.endswith(':BUF'):
        expected = requested.split(',')
        expected += ['OFF', '0US'] * ((12 - len(expected)) // 2)
        actual = reply.upper().split(',')
        if len(actual) != len(expected):
            return False

        for i in range(0, len(actual), 2):
            if actual[i].strip() != expected[i]:
                return False
            seconds = float(expected[i + 1].removesuffix('US')) / 1_000_000
            if not math.isclose(float(actual[i + 1]), seconds, rel_tol=1e-10, abs_tol=1e-12):
                return False
        return True

    if isinstance(requested, int):
        return int(reply) == requested

    names = {
        'DIS': 'DISABLED',
        'TRIG': 'TRIGGERED',
        'RIS': 'RISING',
        'FALL': 'FALLING',
        'LVT': 'LVTTL',
        'PULS': 'PULSE',
    }
    return reply.upper() in (str(requested), names.get(requested))


def _write_and_verify(port, command, requested, transcript, stop_requested):
    exchange_scpi(port, f'{command} {requested}', transcript)
    if stop_requested is not None and stop_requested.is_set():
        return

    try:
        reply = exchange_scpi(port, command + '?', transcript)
    except CommandRejected as error:
        transcript[-1]['comparison'] = 'unsupported' if error.code == -113 else 'error'
        raise
    finally:
        transcript[-1]['requested'] = str(requested)
        if command.endswith(':PER'):
            transcript[-1]['reply_unit'] = 's'

    try:
        matches = _setting_matches(command, requested, reply)
    except ValueError:
        matches = False

    transcript[-1]['comparison'] = 'match' if matches else 'mismatch'
    if not matches:
        message = f'{command}? returned {reply!r} for requested {requested}.'
        raise RuntimeError(message)


def apply_finite_sequence(port, settings, transcript, stop_requested=None):
    for channel in range(9):
        if stop_requested is not None and stop_requested.is_set():
            return
        exchange_scpi(port, f':PULS{channel}:RES', transcript)

    for command, requested in settings:
        if stop_requested is not None and stop_requested.is_set():
            return
        _write_and_verify(port, command, requested, transcript, stop_requested)

    if stop_requested is not None and stop_requested.is_set():
        return
    status = exchange_scpi(port, ':DEV:STAT?', transcript)
    if status not in ('IDLE', 'ABORTED'):
        raise RuntimeError(f'OpenSync changed state during apply: {status}.')
