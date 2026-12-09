import json
import os
import sys
import threading
from concurrent.futures import wait
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path

from filelock import FileLock, Timeout

from ..host import start_device_operation
from ..projects.folders import app_data_root
from ..validation import ProjectError, camera_identity
from .cti import camera_route, open_producer, producer_paths
from .registry import AdapterRegistry, camera_class, synchronizer_class

DISCOVERY_TIMEOUT = 5.0
HOST_BUSY = (
    'The capture host is busy. '
    'Stop the camera utility before refreshing devices.'
)


def scan_genicam(producers=None):
    devices = {}
    issues = []
    if producers is None:
        producers = producer_paths()
    if not producers:
        issues.append(
            'GenTL producers were not found. '
            'Use opencapture install-cti to register a vendor bundle.'
        )

    for entry in dict.fromkeys(producers):
        path = Path(entry)
        try:
            with open_producer(path.resolve()) as producer:
                for index, info in enumerate(producer.device_info_list, 1):
                    try:
                        key = camera_route(path, info)
                        vendor = info.vendor.strip()
                        model = info.model.strip()
                        transport = info.tl_type
                        connection = {'U3V': 'USB3', 'GEV': 'GigE'}.get(transport, transport)
                        devices[key] = {
                            'id': key,
                            'name': f'{vendor} {model}'.strip(),
                            'model': model,
                            'vendor': vendor,
                            'serial': info.serial_number.strip(),
                            'port': f'{path.name} · {info.parent.id_}',
                            'connected': True,
                            'connection': connection,
                        }
                    except Exception as error:
                        issues.append(f'{path.name}, camera {index}: {error}')
        except Exception as error:
            issues.append(f'{path.name}: {error}')

    cameras = list(devices.values())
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

        for key, kind in (('devices', 'synchronizers'), ('cameraDevices', 'cameras')):
            by_id = {}
            ambiguous = set()
            for device in result[key]:
                identifier = device['id']
                if identifier in by_id:
                    ambiguous.add(identifier)
                by_id[identifier] = device

            for identifier in sorted(ambiguous):
                del by_id[identifier]
                message = f'Multiple {kind} reported device ID {identifier!r}.'
                result['issues'].append(message)

            result[key] = list(by_id.values())

    @staticmethod
    def _collect(result, key, name, scan, adapter_id):
        try:
            records, issues = scan()
            for record in records:
                identifier = record.get('id')
                if not isinstance(identifier, str) or not identifier.strip():
                    kind = 'camera' if key == 'cameraDevices' else 'synchronizer'
                    raise ValueError(f'A {kind} must report a stable device ID.')

                if key == 'cameraDevices':
                    try:
                        camera_identity(record)
                    except ProjectError as error:
                        result['issues'].append(
                            f'{name}, camera {identifier!r}: {error}'
                        )
                        continue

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
