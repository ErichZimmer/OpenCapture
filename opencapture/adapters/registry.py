import hashlib
import inspect
import os
import re
import sys
from functools import partial
from pathlib import Path
from threading import RLock
from types import ModuleType

from ..projects.folders import app_data_root
from ..user_state import MANIFEST, STARTER, UserState, read_regular_file, state_path
from ..validation import ADAPTER_ID, ProjectError
from .camera import CameraAdapter
from .synchronizer import SynchronizerAdapter

ADAPTER_EXPORTS = {
    'genicam': ('camera_adapter',),
    'opensync': ('synchronizer_adapter',),
}
SHIPPED_NAMES = {'genicam': 'GenICam', 'opensync': 'OpenSync'}
MODULE_LOCK = RLock()


def adapter_code(path, source):
    try:
        return compile(source, str(path), 'exec', dont_inherit=True)
    except (SyntaxError, ValueError) as error:
        message = f'Cannot compile adapter {path.name}: {error}'
        raise ProjectError(message, 409) from error


def adapter_module(identifier, path, source):
    versioned_source = os.fsencode(path) + b'\0' + source
    version = hashlib.sha256(versioned_source).hexdigest()
    name = f'_opencapture_{identifier}_{version}'
    with MODULE_LOCK:
        if name in sys.modules:
            return sys.modules[name]

        code = adapter_code(path, source)
        # Execute the supplied bytes without a second read or a bytecode cache.
        module = ModuleType(name)
        module.__file__ = str(path)
        sys.modules[name] = module

        try:
            exec(code, vars(module))

            for export in ADAPTER_EXPORTS.get(identifier, ()):
                if not callable(getattr(module, export, None)):
                    raise ValueError(f'missing callable {export}')

            camera_class(module)
            synchronizer_class(module)
        except Exception as error:
            sys.modules.pop(name, None)
            message = f'Cannot load adapter {path.name}: {error}'
            raise ProjectError(message, 409) from error

        return module


def _adapter_class(module, export, interface):
    adapter = getattr(module, export, None)
    if adapter is None:
        return None

    if not isinstance(adapter, type) or not issubclass(adapter, interface):
        raise ProjectError(f'Export a {interface.__name__} subclass as {export}.')
    if inspect.isabstract(adapter):
        missing = ', '.join(sorted(adapter.__abstractmethods__))
        kind = export.removesuffix('_adapter')
        raise ProjectError(f'The {kind} adapter must implement {missing}.')

    return adapter


def camera_class(module):
    return _adapter_class(module, 'camera_adapter', CameraAdapter)


def synchronizer_class(module):
    return _adapter_class(module, 'synchronizer_adapter', SynchronizerAdapter)


def selected_camera(identifier, registry=None):
    if registry is None:
        registry = AdapterRegistry.available(app_data_root())

    driver = registry.camera(identifier)
    factory = getattr(driver, 'from_state', None)
    return partial(factory, registry.state) if factory else driver


def selected_synchronizer(identifier, registry=None):
    if registry is None:
        registry = AdapterRegistry.available(app_data_root())

    return registry.synchronizer(identifier)


class AdapterRegistry:
    def __init__(self, state):
        self.state = state

    @classmethod
    def installed(cls, state_root):
        if (state_root / MANIFEST).exists():
            return cls(UserState(state_root, initialize=False))
        return None

    @classmethod
    def available(cls, state_root):
        return cls.installed(state_root) or cls(UserState(STARTER, initialize=False))

    def catalog(self):
        with self.state.lock:
            return self._catalog(self.state.manifest())

    def _catalog(self, manifest):
        details = manifest.get('adapterDetails', {})
        records = []

        for identifier, file in manifest['adapters'].items():
            name = details.get(identifier, {}).get('name')
            if name is None:
                name = SHIPPED_NAMES.get(identifier, identifier)

            records.append({
                'id': identifier,
                'name': name,
                'path': str(state_path(self.state.root, file)),
            })

        records.sort(key=lambda record: record['name'].casefold())
        return {
            'revision': manifest.get('adapterRevision', 1),
            'adapters': records,
        }

    def load(self, identifier):
        with self.state.lock:
            manifest = self.state.manifest()
            adapter_path = manifest['adapters'].get(identifier)
            if adapter_path is None:
                raise ProjectError(f'No OpenCapture adapter is indexed for {identifier}.', 409)

            path, source = self.state.read(manifest, adapter_path)

        return adapter_module(identifier, path, source)

    def camera(self, identifier):
        adapter = camera_class(self.load(identifier))
        if adapter is None:
            raise ProjectError(f'Adapter {identifier!r} does not implement CameraAdapter.')

        return adapter

    def synchronizer(self, identifier):
        adapter = synchronizer_class(self.load(identifier))
        if adapter is None:
            raise ProjectError(f'Adapter {identifier!r} does not implement SynchronizerAdapter.')

        return adapter

    def save(self, identifier, name, revision, source_path=None):
        if not ADAPTER_ID.fullmatch(identifier):
            raise ProjectError('Unknown adapter.', 404)
        if type(revision) is not int or revision < 1:
            raise ProjectError('A valid adapter library revision is required.')
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ProjectError('Enter an adapter name of up to 120 characters.')

        name = name.strip()
        contents = None
        if source_path is not None:
            path = Path(source_path)
            if not path.is_absolute() or path.suffix.lower() != '.py':
                raise ProjectError('Choose a Python adapter file (.py).')

            contents = read_regular_file(path)
            adapter_code(path, contents)

        with self.state.lock:
            manifest = self.state.manifest_for_update()
            catalog = self._catalog(manifest)
            if revision != catalog['revision']:
                message = 'Another save changed the adapter library. Reopen Manage Adapters.'
                raise ProjectError(message, 409)

            records = catalog['adapters']
            previous = next((item for item in records if item['id'] == identifier), None)
            duplicate = any(
                item['id'] != identifier and item['name'].casefold() == name.casefold()
                for item in records
            )
            if duplicate:
                raise ProjectError('An adapter with this name already exists.', 409)

            adapters = manifest['adapters']
            if contents is None:
                if previous is None:
                    raise ProjectError('Choose an adapter file with Browse.')
                if previous['name'] == name:
                    return catalog

                _, contents = self.state.read(manifest, adapters[identifier])

            stem = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
            stem = stem[:45].rstrip('-') or identifier
            destination = f'adapters/{stem}.py'

            details = {item['id']: {'name': item['name']} for item in records}
            details[identifier] = {'name': name}
            manifest['adapterDetails'] = details
            manifest['adapterRevision'] = revision + 1

            self.state.replace(manifest, adapters, identifier, destination, contents)
            return self._catalog(manifest)

    def install(self, identifier, source_path):
        if not ADAPTER_ID.fullmatch(identifier):
            raise ProjectError('Choose a valid adapter ID.')

        path = Path(source_path).expanduser().resolve()
        source = read_regular_file(path)
        adapter_module(identifier, path, source)

        with self.state.lock:
            manifest = self.state.manifest_for_update()
            adapters = manifest['adapters']
            destination = f'adapters/{identifier}.py'
            manifest['adapterRevision'] = manifest.get('adapterRevision', 1) + 1
            self.state.replace(manifest, adapters, identifier, destination, source)

            return adapters[identifier]
