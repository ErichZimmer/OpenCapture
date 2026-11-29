import hashlib
import os
import sys
from pathlib import Path
from threading import RLock
from types import ModuleType

from .user_state import MANIFEST, UserState, read_regular_file
from .validation import ProjectError


ADAPTER_EXPORTS = {
    'genicam': ('scan', 'producer_paths', 'camera_adapter'),
    'opensync': ('scan', 'synchronizer_adapter'),
}
MODULE_LOCK = RLock()


def adapter_module(identifier, path, source):
    versioned_source = os.fsencode(path) + b'\0' + source
    version = hashlib.sha256(versioned_source).hexdigest()
    name = f'_opencapture_{identifier}_{version}'
    with MODULE_LOCK:
        if name in sys.modules:
            return sys.modules[name]

        try:
            code = compile(source, str(path), 'exec', dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            message = f'Cannot compile adapter {path.name}: {error}'
            raise ProjectError(message, 409) from error

        # Execute the supplied bytes without a second read or a bytecode cache.
        module = ModuleType(name)
        module.__file__ = str(path)
        sys.modules[name] = module

        try:
            exec(code, vars(module))

            for export in ADAPTER_EXPORTS[identifier]:
                if not callable(getattr(module, export, None)):
                    raise ValueError(f'missing callable {export}')
        except Exception as error:
            sys.modules.pop(name, None)
            message = f'Cannot load adapter {path.name}: {error}'
            raise ProjectError(message, 409) from error

        return module


class AdapterRegistry:
    def __init__(self, state):
        self.state = state

    @classmethod
    def installed(cls, state_root):
        if (state_root / MANIFEST).exists():
            return cls(UserState(state_root, initialize=False))
        return None

    def load(self, identifier):
        with self.state.lock:
            manifest = self.state.manifest()
            adapter_path = manifest['adapters'].get(identifier)
            if adapter_path is None or identifier not in ADAPTER_EXPORTS:
                raise ProjectError(f'No OpenCapture adapter is indexed for {identifier}.', 409)

            path, source = self.state.read(manifest, adapter_path)

        return adapter_module(identifier, path, source)

    def install(self, identifier, source_path):
        if identifier not in ADAPTER_EXPORTS:
            raise ProjectError('Choose the GenICam or OpenSync adapter.')

        path = Path(source_path).expanduser().resolve()
        source = read_regular_file(path)
        adapter_module(identifier, path, source)

        with self.state.lock:
            manifest = self.state.manifest_for_update()
            adapters = manifest['adapters']
            destination = f'adapters/{identifier}.py'
            self.state.replace(manifest, adapters, identifier, destination, source)

            return adapters[identifier]
