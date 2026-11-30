import json
import os
import struct
import sys
import threading
from concurrent.futures import wait
from contextlib import ExitStack, redirect_stdout
from functools import partial
from importlib import import_module
from pathlib import Path

from filelock import FileLock, Timeout

from .adapter_registry import AdapterRegistry, camera_class, synchronizer_class
from .cti import managed_producers
from .host import start_device_operation
from .opensync_adapter import scan_opensync as scan_opensync
from .project_folders import app_data_root
from .validation import ProjectError

DISCOVERY_TIMEOUT = 5.0
HOST_BUSY = (
    'The capture host is busy. '
    'Stop the camera utility before refreshing devices.'
)


def basler_producers(state=None):
    if state is None:
        registry = AdapterRegistry.installed(app_data_root())
        if registry is not None:
            state = registry.state

    managed = managed_producers(state)
    explicit = os.environ.get('OPENCAPTURE_GENTL_CTI')
    if explicit:
        paths = [Path(item).expanduser() for item in explicit.split(os.pathsep) if item]
        return list(dict.fromkeys(paths))
    if managed:
        return managed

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
                devices.setdefault(key, {
                    'id': key,
                    'name': f'{vendor} {model}'.strip(),
                    'model': model,
                    'vendor': vendor,
                    'serial': serial,
                    'port': info.display_name,
                    'connected': True,
                    'connection': connection,
                })
            except Exception as error:
                issues.append(f'{label}, camera {index}: {error}')
    finally:
        interface.close()


def _check_basler_runtime(cameras, issues):
    vendors = (camera['vendor'].casefold() for camera in cameras)
    if not any(vendor.split(' ', 1)[0] == 'basler' for vendor in vendors):
        return

    try:
        import_module('pypylon.pylon')
    except (ImportError, OSError, RuntimeError) as error:
        if isinstance(error, ModuleNotFoundError) and error.name == 'pypylon':
            message = (
                'Basler camera detected. Install pypylon in the '
                'OpenCapture Python environment to capture images.'
            )
        else:
            message = f'Basler camera detected. Cannot load pypylon. {error}'

        issues.append(message)


def scan_genicam(producers=None):
    from genicam.gentl import GenTLProducer

    devices = {}
    issues = []
    if producers is None:
        producers = basler_producers()
    if not producers:
        issues.append(
            'GenTL producers were not found. '
            'Use install-cti, install the pylon runtime, or set OPENCAPTURE_GENTL_CTI.'
        )

    for entry in producers:
        path = Path(entry)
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

    cameras = list(devices.values())
    _check_basler_runtime(cameras, issues)
    return cameras, issues


def scan_registered_devices(state_root, lock_path):
    adapters = AdapterRegistry.available(state_root)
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
        registry = self.adapters or AdapterRegistry.available(app_data_root())
        for entry in registry.catalog()['adapters']:
            identifier = entry['id']
            name = entry['name']
            try:
                module = registry.load(identifier)
                adapter = synchronizer_class(module)

                if adapter is not None:
                    self._collect(result, 'devices', name, adapter.scan, identifier)

                camera = camera_class(module)
                if camera is not None:
                    scan = camera.scan
                    producers = getattr(camera, 'producer_paths', None)
                    if producers is not None:
                        paths = list(producers(registry.state))
                        result['producers'].extend(str(path) for path in paths)
                        scan = partial(scan, paths)

                    self._collect(result, 'cameraDevices', name, scan, identifier)
            except Exception as error:
                result['issues'].append(f'{name}: {error}')

        by_id = {}
        ambiguous = set()
        for device in result['devices']:
            identifier = device['id']
            if identifier in by_id:
                ambiguous.add(identifier)
            by_id[identifier] = device

        for identifier in sorted(ambiguous):
            del by_id[identifier]
            result['issues'].append(f'Multiple synchronizers reported device ID {identifier!r}.')

        result['devices'] = list(by_id.values())

    @staticmethod
    def _collect(result, key, name, scan, adapter_id):
        try:
            records, issues = scan()
            for record in records:
                if not isinstance(record.get('id'), str) or not record['id'].strip():
                    kind = 'camera' if key == 'cameraDevices' else 'synchronizer'
                    raise ValueError(f'A {kind} must report a stable device ID.')

                result[key].append({**record, 'adapter': adapter_id})

            result['issues'].extend(f'{name}: {issue}' for issue in issues)
        except Exception as error:
            result['issues'].append(f'{name}: {error}')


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
