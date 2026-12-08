import csv
import re
import time

from serial import Serial

from ..validation import ProjectError
from .synchronizer import SynchronizerAdapter, SynchronizerCapabilities

SCPI_REPLY_TIMEOUT = 1.5
MAX_SCPI_REPLY_BYTES = 4096
QUIESCENT = ('IDLE', 'ABORTED')


class CommandRejected(RuntimeError):
    def __init__(self, command, reply, code):
        super().__init__(f'OpenSync rejected {command}: {reply}')
        self.code = code


class IncompleteReply(RuntimeError):
    pass


def exchange_scpi(port, command, transcript=None):
    request = command + ';:SYST:ERR?\r\n'
    record = {'command': command, 'request': request.rstrip(), 'raw': []}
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
        raise IncompleteReply(message)

    try:
        port.write(request.encode('ascii'))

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

        record['acknowledgement'] = error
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


def send_pulse_commands(port, commands, transcript=None, stop_requested=None):
    for command in commands:
        if stop_requested is not None and stop_requested.is_set():
            return

        try:
            exchange_scpi(port, command, transcript)
        except CommandRejected as error:
            level_command = re.fullmatch(
                r':PULS([1-8]):OUTP:LEV (?:LVT|LVTTL|TTL)', command,
            )
            if error.code != -113 or not level_command:
                raise

            if transcript is not None:
                channel = level_command[1]
                transcript[-1]['warning'] = (
                    f'Channel {channel} output level was not applied. '
                    'The device does not support the command.'
                )


def opensync_identity(reply):
    fields = next(csv.reader([reply]), [])
    model = [field.strip().casefold() for field in fields[:2]]
    if len(fields) != 4 or model != ['openpiv', 'opensync']:
        return None

    serial = fields[2].strip()
    if not serial:
        raise ValueError('No stable serial number was reported.')
    return serial, fields[3].strip()


def open_serial_port(name):
    return Serial(name, baudrate=19200, timeout=0.75, write_timeout=0.75)


def scan_opensync():
    from serial.tools.list_ports import comports

    devices = {}
    issues = []

    ambiguous = set()
    for info in comports():
        # The OpenSync PWA uses the Pico USB CDC vendor and product IDs.
        if (info.vid, info.pid) != (0x2E8A, 0x000A):
            continue
        try:
            with open_serial_port(info.device) as port:
                response = exchange_scpi(port, '*IDN?')

            identity = opensync_identity(response)
            if identity is None:
                continue

            serial, firmware = identity
            device_id = 'opensync:' + serial
            if device_id in devices or device_id in ambiguous:
                devices.pop(device_id, None)
                ambiguous.add(device_id)
                message = f'Multiple OpenSync ports reported serial {serial}.'
                raise ValueError(message)

            devices[device_id] = {
                'id': device_id,
                'name': 'OpenSync',
                'serial': serial,
                'port': info.device,
                'firmware': firmware,
                'identity': response,
                'connected': True,
            }
        except (OSError, ValueError, RuntimeError, csv.Error) as error:
            issues.append(f'{info.device}: {error}')

    return list(devices.values()), issues


def pulse_buffer(channel, edges):
    if len(edges) not in (2, 4):
        message = 'OpenSync requires one or two pulses per enabled output.'
        raise ProjectError(message)

    parts = []
    previous = 0
    for rising, falling in zip(edges[::2], edges[1::2]):
        overlap = rising < previous or (parts and rising == previous)
        if falling <= rising or overlap:
            message = f'Invalid edge times for OpenSync output {channel}.'
            raise ProjectError(message)

        if rising > previous:
            parts.extend(('OFF', f'{(rising - previous) * 1e6:.12g}US'))

        parts.extend(('ON', f'{(falling - rising) * 1e6:.12g}US'))
        previous = falling

    return ','.join(parts)


def pulse_settings(clock, pulses):
    channels = {f'channel_{number}' for number in range(1, 9)}
    extra_inputs = 'trigger_inputs' in clock or 'gate_inputs' in clock
    if pulses.keys() - channels or extra_inputs:
        message = 'OpenSync supports eight outputs, one trigger and one gate.'
        raise ProjectError(message)
    if clock['bcounter'] > 30_000_000:
        raise ProjectError('OpenSync supports up to 30,000,000 clock bursts.')
    if clock['state']:
        raise ProjectError('Load the OpenSync clock in its idle state.')

    gate_mode = clock['gate_mode']
    if gate_mode not in ('CHAN', 'DIS'):
        raise ProjectError('Select channel gating or disable the gate.')

    period = clock['period'] * 1_000_000
    settings = [
        (':PULS0:DIV', clock['divider']),
        (':PULS0:PER', f'{period:.12g}US'),
        (':PULS0:BCO', clock['bcounter']),
        (':PULS0:PCO', clock['pcounter']),
        (':PULS0:OCO', clock['ocounter']),
        (':PULS0:TRIG:MOD', clock['trigger_mode']),
        (':PULS0:TRIG:EDG', clock['trigger_edge']),
        (':PULS0:GAT:MOD', gate_mode),
    ]

    for number in range(1, 9):
        prefix = f':PULS{number}:'
        pulse = pulses.get(f'channel_{number}')
        if pulse is None:
            settings.append((prefix + 'STAT', 0))
            continue

        if gate_mode == 'CHAN':
            mode = pulse['gate_mode']
            if mode not in ('OUTP', 'DIS'):
                raise ProjectError('Select output inhibit or disable the channel gate.')

            settings.append((prefix + 'CGAT:MOD', mode))
            if mode == 'OUTP':
                settings.append((prefix + 'CGAT:LOG', pulse['gate_level']))

        settings.append((prefix + 'OUTP:LEV', pulse['output_level']))
        if pulse['state']:
            settings.extend(
                [
                    (prefix + 'SYNC', pulse['sync']),
                    (prefix + 'DIV', pulse['divider']),
                    (prefix + 'WCO', pulse['wcounter']),
                    (prefix + 'BCO', pulse['bcounter']),
                    (prefix + 'PCO', pulse['pcounter']),
                    (prefix + 'OCO', pulse['ocounter']),
                    (prefix + 'BUF', pulse_buffer(number, pulse['data'])),
                ]
            )

        settings.append((prefix + 'STAT', int(pulse['state'])))

    settings.append((':PULS0:STAT', 0))
    return settings


class OpenSyncAdapter(SynchronizerAdapter):
    def __init__(self, transcript=None):
        super().__init__(transcript)
        # Only publish a verified handle as port, even during recovery.
        self._serial = None
        self.port = None
        self.identity = None
        self.owns_sequence = False
        self.armed = False
        self.loaded = False
        self.software_trigger = False
        self.cleanup_status = None

    @classmethod
    def scan(cls):
        return scan_opensync()

    @classmethod
    def validate_selector(cls, device_id):
        prefix, _, serial = (device_id or '').partition(':')
        if prefix != 'opensync' or not serial.strip():
            raise ProjectError(
                'Use the opensync:<serial> selector from opencapture devices or '
                'refresh Assign Synchronizers and save the identified OpenSync.'
            )

    def connect(self, device_id):
        if self.owns_sequence:
            raise RuntimeError('Confirm the previous OpenSync session stopped.')

        if self._serial is not None:
            raise RuntimeError('Close the previous OpenSync session first.')

        self.identity = None
        self.loaded = False
        self.software_trigger = False
        self.cleanup_status = None
        self.selector = device_id
        self._open_serial_port()

    def _open_serial_port(self):
        found, issues = self.scan()
        matches = []
        native = self.selector.startswith('opensync:')
        for device in found:
            serial = device.get('serial')
            canonical = f'opensync:{serial}' if serial else device['id']
            legacy = not native and self.selector in (device['id'], device['port'])
            same_identity = self.identity and device['identity'] == self.identity
            if canonical == self.selector or legacy or same_identity:
                matches.append(device)

        if len(matches) != 1:
            detail = ' '.join(issues)
            message = (
                f'OpenSync {self.selector!r} is unavailable or ambiguous. '
                'Refresh Assign Synchronizers and save the identified device.'
            )
            raise RuntimeError(f'{message} {detail}'.strip())

        device = matches[0]
        port = open_serial_port(device['port'])
        self._serial = port
        identity = exchange_scpi(port, '*IDN?', self.transcript)
        changed = self.identity is not None and identity != self.identity
        reported = opensync_identity(identity)
        if reported is None:
            message = 'The selected port did not identify as OpenSync.'
            raise RuntimeError(message)

        canonical = f'opensync:{reported[0]}'
        wrong_serial = native and self.selector != canonical
        if changed or wrong_serial or identity != device['identity']:
            raise RuntimeError('OpenSync identity changed after discovery.')

        self.firmware = exchange_scpi(
            port,
            ':SYST:FIRM:VERS?',
            self.transcript,
        )
        self.command_version = exchange_scpi(
            port,
            ':SYST:COMM:VERS?',
            self.transcript,
        )

        self.identity = identity
        self.selector = canonical
        self.port = port

    def capabilities(self, wiring=None):
        if wiring is not None:
            builds = wiring.get('softwareTriggerBuilds', [])
            self.software_trigger = [self.firmware, self.command_version] in builds

        return SynchronizerCapabilities(
            software_trigger=self.software_trigger,
            start_modes=('software', 'physical'),
        )

    def load(self, clock_params, pulse_params):
        self.loaded = False
        settings = pulse_settings(clock_params, pulse_params)
        status = exchange_scpi(self.port, ':DEV:STAT?', self.transcript)
        if status not in QUIESCENT:
            raise RuntimeError(f'OpenSync must be idle. It reported {status}.')

        commands = [f':PULS{channel}:RES' for channel in range(9)]
        commands.extend(f'{name} {value}' for name, value in settings)
        self.owns_sequence = True
        send_pulse_commands(self.port, commands, self.transcript, self.cancelled)
        self.loaded = self.cancelled is None or not self.cancelled.is_set()

    def arm(self):
        if not self.loaded:
            raise RuntimeError('Load the OpenSync timing before arming.')
        if self.status() not in QUIESCENT:
            raise RuntimeError('OpenSync left idle before the cameras were ready.')

        self.owns_sequence = True
        self.armed = True
        exchange_scpi(self.port, ':PULS0:STAT 1', self.transcript)

    def status(self):
        return exchange_scpi(self.port, ':DEV:STAT?')

    def start(self):
        if not self.armed:
            raise RuntimeError('Arm OpenSync before starting.')

        exchange_scpi(self.port, ':DEV:START', self.transcript)

    def trigger(self):
        if not self.software_trigger:
            raise RuntimeError('The OpenSync firmware has no qualified *TRG.')

        exchange_scpi(self.port, '*TRG', self.transcript)

    def _request_stop(self):
        if not self.owns_sequence:
            return

        try:
            exchange_scpi(self.port, ':DEV:STOP', self.transcript)
        except CommandRejected:
            # Firmware rejects STOP when an abort is already in progress.
            if self.status() not in (*QUIESCENT, 'ABORT_REQUESTED', 'ABORTING'):
                raise

    def disarm_sequence(self):
        if not self.owns_sequence:
            return

        status = exchange_scpi(self.port, ':DEV:STAT?', self.transcript)
        if status not in QUIESCENT:
            raise RuntimeError(f'OpenSync has not confirmed stop: {status}.')

        exchange_scpi(self.port, ':PULS0:STAT 0', self.transcript)
        self.owns_sequence = False
        self.armed = False
        self.cleanup_status = status
        return status

    def stop(self):
        if not self.owns_sequence:
            return self.cleanup_status

        for attempt in range(2):
            if self.port is None or not self.port.is_open:
                self._close_serial_port()
                try:
                    self._open_serial_port()
                except Exception:
                    self._close_serial_port()
                    raise

            try:
                self.cleanup_status = self._stop_connected_sequence()
            except (OSError, IncompleteReply):
                self._close_serial_port()
                if attempt:
                    raise
            else:
                return self.cleanup_status

    def _close_serial_port(self):
        self.port = None
        if self._serial is not None:
            self._serial.close()
            self._serial = None

    def _stop_connected_sequence(self):
        status = self.status()
        armed_idle = self.armed and status == 'IDLE'
        if armed_idle or status not in (*QUIESCENT, 'ABORT_REQUESTED', 'ABORTING'):
            self._request_stop()
            status = self.status()

        deadline = time.monotonic() + 4
        while status not in QUIESCENT:
            if time.monotonic() >= deadline:
                message = 'OpenSync did not confirm that acquisition stopped.'
                raise RuntimeError(message)

            time.sleep(0.025)
            status = self.status()

        return self.disarm_sequence()

    def close(self):
        try:
            if self.owns_sequence:
                if self.port is not None and self.port.is_open:
                    if self.armed and self.status() not in QUIESCENT:
                        return self._stop_connected_sequence()

                    return self.disarm_sequence()

                return self.stop()

            return self.cleanup_status
        finally:
            self._close_serial_port()
