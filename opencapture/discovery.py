import csv
import json
import os
import struct
import sys
import threading
from concurrent.futures import wait
from contextlib import ExitStack, redirect_stdout
from pathlib import Path

from filelock import FileLock, Timeout

from .adapter_registry import AdapterRegistry
from .host import start_device_operation
from .opensync_adapter import exchange_scpi
from .validation import ProjectError

DISCOVERY_TIMEOUT = 5.0
HOST_BUSY = (
    'The capture host is busy. '
    'Stop the camera utility before refreshing devices.'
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


def scan_opensync():
    from serial import Serial
    from serial.tools.list_ports import comports

    devices = {}
    issues = []

    ambiguous = set()
    for info in comports():
        # This is the same Raspberry Pi CDC filter used by the upstream Web Serial PWA.
        if (info.vid, info.pid) != (0x2E8A, 0x000A):
            continue
        try:
            with Serial(info.device, baudrate=19200, timeout=0.75, write_timeout=0.75) as port:
                response = exchange_scpi(port, '*IDN?')

            identity = opensync_identity(response)
            if identity is None:
                continue

            serial, firmware = identity
            device_id = 'opensync:' + serial
            if device_id in devices or device_id in ambiguous:
                devices.pop(device_id, None)
                ambiguous.add(device_id)
                raise ValueError(f'Multiple OpenSync ports reported serial {serial}.')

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


def basler_producers():
    explicit = os.environ.get('OPENCAPTURE_GENTL_CTI')
    if explicit:
        paths = [Path(item).expanduser() for item in explicit.split(os.pathsep) if item]
        return list(dict.fromkeys(paths))

    bits = struct.calcsize('P') * 8
    producer_path = os.environ.get(f'GENICAM_GENTL{bits}_PATH', '')
    locations = [Path(item) for item in producer_path.split(os.pathsep) if item]
    if os.name == 'nt':
        program_files = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
        runtime = program_files / 'Basler' / 'pylon' / 'Runtime'
        architecture = 'x64' if bits == 64 else 'Win32'
        locations.append(runtime / architecture)
    else:
        locations.extend([Path('/opt/pylon/lib/gentlproducer/gtl'), Path('/opt/pylon/lib')])

    files = []
    for directory in locations:
        for name in ('ProducerU3V.cti', 'ProducerGEV.cti'):
            path = directory / name
            if path.is_file() and path not in files:
                files.append(path)

    return files


def enumerate_interface(info, devices, issues, label):
    interface = info.create_interface()
    interface.open()

    try:
        interface.update_device_info_list(500)
        for index, device in enumerate(interface.device_info_list, 1):
            try:
                serial = device.serial_number.strip()
                if not serial:
                    raise ValueError('No stable serial number was reported.')

                vendor = device.vendor.strip()
                model = device.model.strip()
                transport = device.tl_type
                connection = {'U3V': 'USB3', 'GEV': 'GigE'}.get(transport, transport)
                key = f'gentl:{vendor}:{serial}'
                devices[key] = {
                    'id': key,
                    'name': f'{vendor} {model}'.strip(),
                    'model': model,
                    'vendor': vendor,
                    'serial': serial,
                    'port': info.display_name,
                    'connected': True,
                    'connection': connection,
                }
            except Exception as error:
                issues.append(f'{label}, camera {index}: {error}')
    finally:
        interface.close()


def scan_genicam():
    from genicam.gentl import GenTLProducer

    devices = {}
    issues = []
    producers = basler_producers()
    if not producers:
        issues.append(
            'Basler GenTL producers were not found. '
            'Install the pylon runtime or set OPENCAPTURE_GENTL_CTI.'
        )

    for path in producers:
        try:
            with ExitStack() as stack:
                if os.name == 'nt':
                    stack.enter_context(os.add_dll_directory(str(path.resolve().parent)))

                producer = GenTLProducer.create_producer()
                producer.open(str(path.resolve(strict=True)))
                stack.callback(producer.close)

                system = producer.create_system()
                system.open()
                stack.callback(system.close)
                system.update_interface_info_list(500)

                for index, info in enumerate(system.interface_info_list, 1):
                    label = f'{path.name}, interface {index}'
                    try:
                        enumerate_interface(info, devices, issues, label)
                    except Exception as error:
                        issues.append(f'{label}: {error}')
        except Exception as error:
            issues.append(f'{path.name}: {error}')

    return list(devices.values()), issues


def scan_registered_devices(state_root, lock_path):
    adapters = AdapterRegistry.installed(state_root)
    return DeviceInventory(lock_path, adapters).refresh()


class DeviceInventory:
    def __init__(self, lock_path, adapters=None):
        self.adapters = adapters
        self.lock = threading.Lock()
        self.host = FileLock(lock_path, timeout=0, preserve_lock_file=os.name == 'nt')
        self.latest = None
        self.pending = None

    def snapshot(self, refresh=False):
        with self.lock:
            if self.latest is not None and not refresh:
                return self.latest

            if self.pending is None:
                self.pending = start_device_operation(self.refresh, 'device-discovery')
            pending = self.pending

        done, _ = wait([pending], timeout=DISCOVERY_TIMEOUT)
        if done:
            # A timed-out scan stays available for the next Refresh.
            with self.lock:
                if self.pending is pending:
                    self.pending = None

            try:
                return pending.result()
            except Timeout:
                message = HOST_BUSY
                status = 409
        else:
            message = 'Device discovery is still pending. Refresh after the scan finishes.'
            status = 503

        if refresh:
            raise ProjectError(message, status)

        return {
            'devices': [],
            'cameraDevices': [],
            'issues': [message],
            'producers': [],
        }

    def refresh(self):
        result = {
            'devices': [],
            'cameraDevices': [],
            'issues': [],
            'producers': [],
        }
        with self.host:
            self._scan(result)

        with self.lock:
            self.latest = result

        return result

    def _scan(self, result):
        # Discovery must never open a camera or start a trigger sequence.
        sources = (
            ('devices', 'OpenSync', 'opensync', scan_opensync),
            ('cameraDevices', 'GenICam', 'genicam', scan_genicam),
        )

        for key, label, identifier, fallback in sources:
            try:
                adapter = self.adapters.load(identifier) if self.adapters is not None else None
                if identifier == 'genicam':
                    producer_paths = adapter.producer_paths if adapter else basler_producers
                    try:
                        result['producers'] = [str(path) for path in producer_paths()]
                    except Exception as error:
                        result['issues'].append(f'{label} producer paths: {error}')

                scan = adapter.scan if adapter else fallback
                records, issues = scan()
                result[key] = records
                result['issues'].extend(f'{label}: {issue}' for issue in issues)
            except Exception as error:
                result['issues'].append(f'{label}: {error}')


if __name__ == '__main__':
    state_root, lock_path, caller_directory = map(Path, sys.argv[1:])
    try:
        os.chdir(caller_directory)
        with redirect_stdout(sys.stderr):
            inventory = scan_registered_devices(state_root, lock_path)
    except Timeout:
        sys.exit(HOST_BUSY)
    except (OSError, ProjectError) as error:
        sys.exit(str(error))

    print(json.dumps(inventory, indent=2))
