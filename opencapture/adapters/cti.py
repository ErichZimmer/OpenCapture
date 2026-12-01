from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from ..user_state import file_digest, regular_file, safe_file_name, state_path
from ..validation import ADAPTER_ID, ProjectError

CTI_FOLDER = 'adapters/cti'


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
