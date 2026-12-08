import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import RLock
from urllib.parse import quote

from ..user_state import file_digest, regular_file, safe_file_name, state_path
from ..validation import ADAPTER_ID, ProjectError

CTI_FOLDER = 'adapters/cti'
_PRODUCER_LOCK = RLock()
_ACTIVE_PRODUCERS = {}


@dataclass
class _ActiveProducer:
    harvester: object
    resources: ExitStack
    users: int = 0


def _load_producer(path):
    from genicam.gentl import GenTLProducer
    from harvesters.core import Harvester

    with ExitStack() as stack:
        if os.name == 'nt':
            stack.enter_context(os.add_dll_directory(str(path.parent)))
        producer = stack.enter_context(Harvester())
        producer.add_file(str(path), check_existence=True)
        producer.update()
        if not producer.has_revised_device_info_list:
            raise RuntimeError(f'Cannot enumerate devices on {path.name}.')
        if not producer.device_info_list:
            # Harvester also returns an empty list when the CTI fails to load.
            # An exclusive CTI must be released before the diagnostic open.
            producer.reset()
            probe = GenTLProducer.create_producer()
            probe.open(str(path))
            probe.close()

        return _ActiveProducer(producer, stack.pop_all())


@contextmanager
def open_producer(path):
    # Updating a Harvester destroys its live ImageAcquirers. Enumerate
    # once and keep its system and DLL search path until the last close.
    with _PRODUCER_LOCK:
        active = _ACTIVE_PRODUCERS.get(path)
        if active is None:
            active = _load_producer(path)
            _ACTIVE_PRODUCERS[path] = active
        active.users += 1

    try:
        yield active.harvester
    finally:
        with _PRODUCER_LOCK:
            active.users -= 1
            if active.users == 0:
                del _ACTIVE_PRODUCERS[path]
                active.resources.close()


def camera_route(path, info):
    parts = (
        path.parent.name, path.name, info.parent.id_, info.id_,
        info.vendor.strip(), info.serial_number.strip(),
    )
    if not all(parts):
        raise ValueError('The camera did not report a stable GenTL identity.')
    return 'gentl-cti:' + ':'.join(quote(part, safe='') for part in parts)


def producer_paths(state=None):
    if state is None:
        from ..projects.folders import app_data_root
        from .registry import AdapterRegistry

        registry = AdapterRegistry.installed(app_data_root())
        state = registry.state if registry else None

    return managed_producers(state)


def managed_producers(state):
    if state is None:
        return []

    with state.lock:
        files = state.manifest()['files']
        prefix = CTI_FOLDER + '/'
        managed = sorted(file for file in files if file.startswith(prefix))
        folder = state_path(state.root, CTI_FOLDER)
        if managed or folder.exists():
            state.verify()

        return [
            state_path(state.root, file)
            for file in managed
            if file.lower().endswith('.cti')
        ]


def install_cti(state, vendor, paths):
    if not ADAPTER_ID.fullmatch(vendor):
        raise ProjectError('Use a lowercase vendor folder name, such as basler.')

    sources = [Path(path).expanduser() for path in paths]
    if not any(path.suffix.lower() == '.cti' for path in sources):
        raise ProjectError('Choose at least one GenTL producer (.cti).')

    names = set()
    for path in sources:
        if not safe_file_name(path.name) or path.name.casefold() in names:
            message = f'Invalid or duplicate CTI bundle filename: {path.name}.'
            raise ProjectError(message)

        regular_file(path)
        names.add(path.name.casefold())

    folder = f'{CTI_FOLDER}/{vendor}'
    with TemporaryDirectory(dir=state.root.parent, prefix='opencapture-cti-') as stage:
        bundle = Path(stage) / vendor
        bundle.mkdir()
        digests = {}

        for path in sources:
            target = bundle / path.name
            copyfile(path, target)
            digests[f'{folder}/{path.name}'] = file_digest(target)

        with state.lock:
            manifest = state.manifest_for_update()
            state.verify()
            destination = state_path(state.root, folder)
            installed = {
                file: digest for file, digest in manifest['files'].items()
                if file.startswith(folder + '/')
            }
            if installed == digests:
                return destination
            if installed:
                message = f'A different CTI bundle is already installed for {vendor}.'
                raise ProjectError(message, 409)

            destination.parent.mkdir(exist_ok=True)
            if destination.is_dir():
                destination.rmdir()

            bundle.rename(destination)
            try:
                state.update_manifest(manifest, added=digests)
            except Exception:
                destination.rename(bundle)
                raise

            return destination
