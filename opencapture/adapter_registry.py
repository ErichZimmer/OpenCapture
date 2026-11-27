"""Resolve the GenICam and OpenSync entry points from verified local adapter files."""

import hashlib
import os
import sys
from pathlib import Path
from threading import RLock
from types import ModuleType

from .user_state import read_regular_file
from .validation import ProjectError


ADAPTER_EXPORTS = {
    "genicam": ("scan", "producer_paths", "camera_adapter"),
    "opensync": ("scan", "synchronizer_adapter"),
}
MODULE_LOCK = RLock()


def adapter_module(identifier, path, source):
    version = hashlib.sha256(os.fsencode(path) + b"\0" + source).hexdigest()
    name = f"_opencapture_{identifier}_{version}"
    with MODULE_LOCK:
        if name in sys.modules:
            return sys.modules[name]
        try:
            code = compile(source, str(path), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            raise ProjectError(f"Cannot compile adapter {path.name}: {error}", 409) from error

        # Execute the supplied bytes without a second read or a bytecode cache.
        module = ModuleType(name)
        module.__file__ = str(path)
        sys.modules[name] = module
        try:
            exec(code, vars(module))
            for export in ADAPTER_EXPORTS[identifier]:
                if not callable(getattr(module, export, None)):
                    raise ValueError(f"missing callable {export}")
        except Exception as error:
            sys.modules.pop(name, None)
            raise ProjectError(f"Cannot load adapter {path.name}: {error}", 409) from error
        return module


class AdapterRegistry:
    def __init__(self, state):
        self.state = state

    def load(self, identifier):
        with self.state.lock:
            manifest = self.state.manifest()
            file = manifest["adapters"].get(identifier)
            if file is None or identifier not in ADAPTER_EXPORTS:
                raise ProjectError(f"No OpenCapture adapter is indexed for {identifier}.", 409)
            path, source = self.state.read(manifest, file)

        return adapter_module(identifier, path, source)

    def install(self, identifier, source_path):
        if identifier not in ADAPTER_EXPORTS:
            raise ProjectError("Choose the GenICam or OpenSync adapter.")
        path = Path(source_path).expanduser().resolve()
        source = read_regular_file(path)
        adapter_module(identifier, path, source)
        with self.state.lock:
            manifest = self.state.manifest_for_update()
            self.state.replace(manifest, manifest["adapters"], identifier, f"adapters/{identifier}.py", source)
            return manifest["adapters"][identifier]
