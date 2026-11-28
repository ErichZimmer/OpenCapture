import ctypes
import errno
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager
from copy import deepcopy
from itertools import chain
from pathlib import Path

if os.name == 'nt':
    import _winapi
    import msvcrt
    from ctypes import wintypes

from filelock import Timeout

from .profiles import PROFILE_TYPES
from .project_folders import (
    browsable_project_path,
    host_directory,
    manifest_lock,
    outside_state,
    project_directories,
    project_parent,
    safe_child,
    storage_lock,
)
from .setup_catalog import (
    DEVICE_TYPES,
    device_ids,
    remember_assignment,
    with_saved_records,
    workspace_catalog,
)
from .validation import (
    ACQUISITION_DEFAULTS,
    SETTINGS,
    ProjectError,
    acquisition_settings,
    catalog_index,
    object_fields,
    settings_changes,
    validate_cameras,
    validate_synchronizer,
)


SAMPLES = Path(__file__).parent / 'samples'
ROOT = {'id': 'projects', 'name': 'Capture projects'}
DEFAULT_PROJECT = 'jet-experiment'
MAX_RECORD_BYTES = 1024 * 1024
STATE_TEMP_PREFIX = '.opencapture-temporary-'
CREATION_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def valid_folder_id(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}', value):
        return False

    return re.fullmatch(r'(?:aux|con|nul|prn|com[1-9]|lpt[1-9])', value) is None


def contained_path(parent, name):
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise ProjectError('The selected entry is outside the managed project folder.', 403)

    return path


def project_lock(root):
    return storage_lock(root / '.opencapture.lock')


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('Project numbers must be finite.')

    return value


def decode_record(contents, name, *, limit=MAX_RECORD_BYTES):
    if len(contents) > limit:
        message = f'{name} exceeds the project file size limit.'
        raise ProjectError(message, 409)

    try:
        text = contents.decode('utf-8-sig')
        return json.loads(
            text,
            parse_float=finite_number,
            parse_constant=finite_number,
        )
    except (UnicodeError, ValueError, RecursionError) as error:
        message = f'Cannot read {name} as JSON.'
        raise ProjectError(message, 409) from error


def read_record(path):
    try:
        with path.open('rb') as source:
            contents = source.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError as error:
        message = f'The project is missing {path.name}.'
        raise ProjectError(message, 409) from error

    return decode_record(contents, path.name)


def encode_record(value, name, *, limit=MAX_RECORD_BYTES):
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'

    try:
        encoded = text.encode('utf-8')
    except UnicodeError as error:
        message = f'{name} contains text that cannot be stored as UTF-8.'
        raise ProjectError(message) from error

    if len(encoded) > limit:
        limit_mib = limit / MAX_RECORD_BYTES
        message = f'Saving these changes would exceed the {limit_mib:g} MiB limit for {name}.'
        raise ProjectError(message)

    return encoded


def write_record(path, value, *, limit=MAX_RECORD_BYTES, staging_dir=None):
    encoded = encode_record(value, path.name, limit=limit)
    write_bytes(path, encoded, staging_dir=staging_dir)


def write_bytes(path, encoded, *, staging_dir=None):
    prefix = STATE_TEMP_PREFIX if staging_dir is not None else '.write-'

    if staging_dir is not None and staging_dir != path.parent:
        try:
            _write_bytes(path, encoded, staging_dir, prefix)
            return
        except OSError as error:
            if error.errno not in (errno.EXDEV, errno.EACCES, errno.EPERM):
                raise

    _write_bytes(path, encoded, path.parent, prefix)


def _write_bytes(path, encoded, staging_dir, prefix):
    with atomic_output(path, staging_dir=staging_dir, prefix=prefix) as target:
        target.write(encoded)


class OutputCollision(FileExistsError):
    """
    Identify the complete staged file retained after exclusive publication.
    """

    def __init__(self, path, staged, directory_identity):
        super().__init__(f'A file already occupies {path}.')
        self.staged = staged
        self._directory_identity = directory_identity

    def discard_staged(self):
        with _output_directory(self.staged.parent, self._directory_identity) as directory:
            name = self.staged if directory is None else self.staged.name
            os.unlink(name, dir_fd=directory)


@contextmanager
def _output_directory(path, identity):
    if identity is None:
        yield None
        return

    if os.name == 'nt':
        # Open the directory for attributes, sharing reads and writes only.
        # The handle prevents directory replacement during the Windows rename.
        handle = _winapi.CreateFile(
            str(path),
            0x80,  # FILE_READ_ATTRIBUTES
            3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            0,
            _winapi.OPEN_EXISTING,
            0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS permits a directory
            0,
        )
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except OSError:
            _winapi.CloseHandle(handle)
            raise
    else:
        search = getattr(os, 'O_SEARCH', getattr(os, 'O_PATH', os.O_RDONLY))
        descriptor = os.open(path, search | os.O_DIRECTORY | os.O_NOFOLLOW)

    try:
        if not identity.st_ino or not os.path.samestat(identity, os.fstat(descriptor)):
            raise OSError('The run directory changed before publication.')

        # Windows pins the pathname. POSIX operations use the open directory.
        yield None if os.name == 'nt' else descriptor
    finally:
        os.close(descriptor)


def allocate_run_directory(parent, parent_identity):
    """
    Create a unique run beneath the directory checked by the planner.
    """
    with _output_directory(parent, parent_identity) as directory:
        if directory is None:
            # The Windows directory handle pins the destination during creation.
            return Path(tempfile.mkdtemp(prefix='run-', dir=parent))

        while True:
            name = f'run-{uuid.uuid4().hex}'
            try:
                os.mkdir(name, mode=0o700, dir_fd=directory)
            except FileExistsError:
                continue

            return parent / name


def _check_output_version(path, directory, previous, name):
    expected_digest, identity = previous
    message = f'The active {name} changed before publication.'

    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0)
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    descriptor = os.open(path, flags, dir_fd=directory)
    with os.fdopen(descriptor, 'rb') as source:
        if not os.path.samestat(identity, os.fstat(source.fileno())):
            raise OSError(message)
        digest = hashlib.file_digest(source, 'sha256').hexdigest()

    current = os.stat(path, dir_fd=directory, follow_symlinks=False)
    if digest != expected_digest or not os.path.samestat(identity, current):
        raise OSError(message)


def _move_exclusively(source, destination, directory):
    if os.name == 'nt':
        os.rename(source, destination)
    else:
        os.link(
            source,
            destination,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
        os.unlink(source, dir_fd=directory)


def _output_digest(path, directory):
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0)
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    descriptor = os.open(path, flags, dir_fd=directory)
    with os.fdopen(descriptor, 'rb') as source:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError('Expected a regular metadata file.')
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _replace_windows(staged, destination, parked, previous):
    transactions = ctypes.WinDLL('KtmW32', use_last_error=True)
    create = transactions.CreateTransaction
    create.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPWSTR,
    ]
    create.restype = wintypes.HANDLE
    commit = transactions.CommitTransaction
    commit.argtypes = [wintypes.HANDLE]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    move = kernel.MoveFileTransactedW
    move.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]

    transaction = create(None, None, 0, 0, 0, 0, None)
    if transaction == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        if not move(str(destination), str(parked), None, None, 0, transaction):
            raise ctypes.WinError(ctypes.get_last_error())

        # Other readers still see the predecessor. The transaction owns
        # the directory entry, so it cannot change after this check.
        _check_output_version(destination, None, previous, destination.name)
        if not move(str(staged), str(destination), None, None, 0, transaction):
            raise ctypes.WinError(ctypes.get_last_error())
        if not commit(transaction):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        # Closing an uncommitted transaction rolls back both moves.
        _winapi.CloseHandle(transaction)


def _exchange_outputs(destination, parked, directory):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        exchange = getattr(libc, 'renameatx_np', None)
    else:
        exchange = getattr(libc, 'renameat2', None)
    if exchange is None:
        raise OSError(errno.ENOTSUP, 'Atomic metadata exchange is unavailable.')

    # RENAME_SWAP on Darwin and RENAME_EXCHANGE on Linux both use bit 1.
    if exchange(directory, os.fsencode(destination), directory, os.fsencode(parked), 2):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def _archive_output(parked, destination, directory):
    name = f'.retained-{destination.name}-{uuid.uuid4().hex}'
    archive = destination.with_name(name)
    _move_exclusively(parked, archive, directory)


def _replace_owned(staged, destination, directory, previous, retain_previous):
    _check_output_version(destination, directory, previous, destination.name)
    next_digest = _output_digest(staged, directory)

    slot = destination.with_name(f'.previous-{destination.name}')
    os.mkdir(slot, mode=0o700, dir_fd=directory)
    try:
        if os.name == 'nt':
            parked = slot / next_digest
            _replace_windows(staged, destination, parked, previous)
        else:
            parked = slot / f'{previous[0]}-{next_digest}'
            # Keep the staging name for an interrupted dispute checkpoint.
            os.link(staged, parked, src_dir_fd=directory, dst_dir_fd=directory)
            _exchange_outputs(destination, parked, directory)

            try:
                _check_output_version(parked, directory, previous, destination.name)
            except BaseException:
                _exchange_outputs(destination, parked, directory)
                _archive_output(parked, destination, directory)
                raise

            os.unlink(staged, dir_fd=directory)

        if retain_previous:
            _archive_output(parked, destination, directory)
        else:
            os.unlink(parked, dir_fd=directory)
    finally:
        try:
            os.rmdir(slot, dir_fd=directory)
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise


def recover_output(path, directory_identity):
    """
    Resolve an interrupted guarded replacement while holding the run lock.

    The exchange journal identifies the old and new bytes. Preserve its
    surviving version for inspection. Older journals can also require
    restoration of a predecessor to a vacant public name.
    """
    with _output_directory(path.parent, directory_identity) as directory:
        target = path if directory is None else Path(path.name)
        slot = target.with_name(f'.previous-{target.name}')
        if not os.path.lexists(path.parent / slot.name):
            return

        journal = contained_path(path.parent, slot.name)
        entries = list(journal.iterdir())
        if entries:
            pattern = r'(?:([0-9a-f]{64})-)?([0-9a-f]{64})'
            match = re.fullmatch(pattern, entries[0].name)
            if len(entries) != 1 or match is None:
                raise OSError(f'Unrecognized replacement journal for {path.name}.')

            before, after = match.groups()
            parked = slot / entries[0].name
            if before is not None:
                public = _output_digest(target, directory)
                private = _output_digest(parked, directory)
                if (public, private) not in ((before, after), (after, before)):
                    raise OSError(f'Another file occupies the interrupted {path.name}.')

                _archive_output(parked, target, directory)
            else:
                try:
                    _move_exclusively(parked, target, directory)
                except FileExistsError:
                    public = _output_digest(target, directory)
                    if public != after and public != _output_digest(parked, directory):
                        raise OSError(f'Another file occupies the interrupted {path.name}.')
                    _archive_output(parked, target, directory)

        os.rmdir(slot, dir_fd=directory)


@contextmanager
def atomic_output(
    path,
    *,
    replace=True,
    staging_dir=None,
    prefix='.write-',
    directory_identity=None,
    retain_on_error=False,
    previous=None,
    retain_previous=False,
):
    """
    Yield a binary file and publish its flushed contents on normal exit.

    By default the temporary file is a sibling of the destination.
    With replace=False, publication raises FileExistsError on collision.
    After the producer completes an exclusive write, a flush, close or
    publication error retains its temporary sibling. A supplied directory
    identity binds staging, publication and cleanup to that parent.
    Set retain_on_error to keep a completed replacement for recovery too.
    For a replacement, previous can supply the expected digest and file
    identity. A guarded replacement keeps the public name visible and
    verifies its predecessor. retain_previous archives the original bytes.
    recover_output reconciles an interrupted exchange.
    POSIX filesystems must support hard links for exclusive publication.
    """
    if directory_identity is not None and staging_dir not in (None, path.parent):
        raise ValueError('Directory-bound publication requires a temporary sibling.')

    with _output_directory(path.parent, directory_identity) as directory:
        if directory is None:
            target = tempfile.NamedTemporaryFile(
                'wb',
                dir=path.parent if staging_dir is None else staging_dir,
                prefix=prefix,
                delete=False,
            )
            staged = Path(target.name)
            destination = path
        else:
            staged = Path(f'{prefix}{uuid.uuid4().hex}')
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(staged, flags, 0o600, dir_fd=directory)
            target = os.fdopen(descriptor, 'wb')
            destination = Path(path.name)

        cleanup = True
        try:
            with target:
                yield target

                # Keep a completed exclusive write if flushing, syncing or
                # closing the handle fails. Only publication makes it saved.
                cleanup = replace and not retain_on_error
                target.flush()
                os.fsync(target.fileno())
                if not replace:
                    identity = os.fstat(target.fileno())

            if replace:
                if previous is not None:
                    _replace_owned(staged, destination, directory, previous, retain_previous)
                elif directory is None:
                    if directory_identity is not None:
                        contained_path(path.parent, path.name)
                    os.replace(staged, destination)
                else:
                    os.replace(
                        staged,
                        destination,
                        src_dir_fd=directory,
                        dst_dir_fd=directory,
                    )
                return

            try:
                if os.name == 'nt':
                    os.rename(staged, destination)
                else:
                    os.link(staged, destination, src_dir_fd=directory, dst_dir_fd=directory)
            except FileExistsError as error:
                occupant = os.stat(destination, dir_fd=directory, follow_symlinks=False)
                if not identity.st_ino or not occupant.st_ino:
                    message = 'Storage could not identify the occupied output.'
                    raise OSError(message) from error
                if not os.path.samestat(identity, occupant):
                    sibling = path.parent / staged.name if directory is not None else staged
                    raise OutputCollision(path, sibling, directory_identity) from error

            cleanup = True
        finally:
            if cleanup:
                try:
                    os.unlink(staged, dir_fd=directory)
                except FileNotFoundError:
                    pass


class ProjectStore:
    def __init__(self, root, library, inventory=None, *, demo=False, state_root=None):
        self.state_root = state_root
        self.library = library
        self.inventory = inventory
        self.demo = demo

        self.root = outside_state(root, state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = project_lock(self.root)

        self.default_definitions = read_record(SAMPLES / 'opensync.json')
        if not demo:
            # Live projects keep their own assignment records and share only the default routing choices.
            for category in DEVICE_TYPES + PROFILE_TYPES:
                self.default_definitions[category] = []

        with self.lock:
            if not demo:
                return
            for identifier, name in (
                (DEFAULT_PROJECT, 'Jet experiment'),
                ('wake-experiment', 'Wake experiment'),
            ):
                folder = self.root / identifier
                if not folder.exists() and not folder.is_symlink():
                    self._create(identifier, {'name': name}, sample_frames=True)

    def _folder(self, identifier):
        if not valid_folder_id(identifier):
            raise ProjectError('Unknown project.', 404)

        matches = [
            entry for entry, record in self._locations(identifier) if record['id'] == identifier
        ]

        if len(matches) > 1:
            raise ProjectError('Two project folders have the same project ID.', 409)
        if matches:
            return matches[0]

        folder = contained_path(self.root, identifier)
        if self.demo and folder.is_dir():
            return folder

        raise ProjectError('Unknown project or unavailable project folder.', 404)

    def _saved_locations(self):
        index = contained_path(self.root, '.project-locations.json')
        locations = read_record(index) if index.exists() else {}

        message = 'Invalid saved project locations.'
        if not isinstance(locations, dict):
            raise ProjectError(message, 409)

        for key, path in locations.items():
            if (
                not valid_folder_id(key)
                or not isinstance(path, str)
                or '\x00' in path
                or not Path(path).is_absolute()
            ):
                raise ProjectError(message, 409)

        return locations

    @contextmanager
    def _locked_folder(self, identifier):
        folder = self._folder(identifier)
        with manifest_lock(folder):
            yield folder

    def _locations(self, identifier=None):
        local = ((None, folder) for folder in project_directories(self.root))
        linked = (
            (key, Path(path))
            for key, path in self._saved_locations().items()
            if identifier is None or key == identifier
        )
        seen = set()

        for expected, folder in chain(local, linked):
            try:
                folder = outside_state(folder, self.state_root)
                if folder in seen:
                    continue

                with manifest_lock(folder):
                    manifest = contained_path(folder, 'project.json')
                    record = read_record(manifest)

                if (
                    isinstance(record, dict)
                    and isinstance(record.get('id'), str)
                    and valid_folder_id(record['id'])
                    and (expected is None or expected == record['id'])
                ):
                    seen.add(folder)
                    yield folder, record
            except Timeout:
                raise
            except (OSError, ProjectError, RuntimeError) as error:
                if (
                    self.demo
                    and expected is None
                    and folder.parent == self.root
                    and valid_folder_id(folder.name)
                    and getattr(error, 'status', None) != 403
                ):
                    yield folder, {'id': folder.name, 'name': folder.name}

    def list_projects(self):
        projects = []
        live_ids = set()

        with self.lock:
            for folder, record in self._locations():
                entry = {'id': record['id'], 'name': record.get('name', folder.name)}
                relative = browsable_project_path(self.root, folder)
                if relative is None:
                    entry['projectPath'] = str(folder)
                elif not self.demo or relative != record['id']:
                    entry['folder'] = relative

                if record.get('setupVersion') == 2:
                    live_ids.add(record['id'])
                projects.append(entry)

        projects.sort(key=lambda entry: str(entry['name']).casefold())

        if self.demo:
            initial = DEFAULT_PROJECT
        else:
            initial = next((entry['id'] for entry in projects if entry['id'] in live_ids), None)

        return {
            'projects': projects,
            'defaultId': initial,
            'root': {**ROOT, 'path': str(self.root)},
            'demo': self.demo,
        }

    def _definitions(self, folder, project):
        legacy = contained_path(folder, 'opensync.json')
        if project.get('setupVersion') != 2 or legacy.exists():
            if legacy.exists() and not legacy.is_file():
                raise ProjectError("The project's opensync.json must be a regular file.", 409)
            return read_record(legacy)

        return deepcopy(self.default_definitions)

    def _project_data(self, identifier, folder):
        manifest = contained_path(folder, 'project.json')
        if not manifest.is_file():
            raise ProjectError('The project directory must contain a project.json file.', 409)

        project = read_record(manifest)
        message = 'Unsupported or inconsistent project.json.'
        if not isinstance(project, dict):
            raise ProjectError(message, 409)

        project_id = project.get('id')
        schema = project.get('schemaVersion')
        revision = project.get('revision')
        if (
            type(schema) is not int
            or schema != 1
            or not isinstance(project_id, str)
            or not valid_folder_id(project_id)
            or (identifier is not None and project_id != identifier)
            or type(revision) is not int
            or revision < 1
            or type(project.get('sampleFrames')) is not bool
        ):
            raise ProjectError(message, 409)

        definitions = self._definitions(folder, project)
        try:
            stored = with_saved_records(definitions, project)
            ids = catalog_index(stored)
            settings = {key: project[key] for key in SETTINGS}
            settings_changes(settings)

            if 'acquisition' in project:
                acquisition_settings(project['acquisition'])

            validate_synchronizer(project['synchronizer'], ids, allow_legacy_inputs=True)
            validate_cameras(project['cameras'], ids, reading=True)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            message = f'Invalid project.json: {error}'
            raise ProjectError(message, 409) from error

        return project, stored

    def _records(self, identifier, folder):
        try:
            project, stored = self._project_data(identifier, folder)
        except ProjectError as error:
            if identifier is not None:
                raise
            message = (
                'The selected directory does not appear to be an OpenCapture project.\n'
                f'{folder}\n{error}'
            )
            raise ProjectError(message, error.status) from error

        library = self.library.read()
        inventory = self.inventory.snapshot() if not self.demo else {'issues': []}
        catalog = workspace_catalog(stored, project, library, inventory, self.demo)
        workspace = {
            'project': project,
            'opensync': catalog,
            'profileRevision': library['revision'],
            'projectPath': str(folder),
            'demo': self.demo,
            'inventoryIssues': inventory['issues'],
        }

        return workspace, catalog_index(catalog)

    def load(self, identifier):
        with self.lock, self._locked_folder(identifier) as folder:
            workspace, _ = self._records(identifier, folder)

        return workspace

    def parent(self, value):
        folder = project_parent(self.root, value)

        return outside_state(folder, self.state_root)

    def open_directory(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ProjectError('Select an OpenCapture project directory.')

        requested = host_directory(self.root, value)
        folder = outside_state(requested, self.state_root)

        with self.lock:
            with manifest_lock(folder):
                workspace, _ = self._records(None, folder)

            identifier = workspace['project']['id']
            known = False
            for other, record in self._locations(identifier):
                if record['id'] != identifier:
                    continue
                if other != folder:
                    message = f'Another project directory already has this project ID: {other}'
                    raise ProjectError(message, 409)
                known = True

            locations = self._saved_locations()
            previous = locations.get(identifier)
            if not known or (previous and Path(previous) != folder):
                # A project explicitly reopened after a move may now be discoverable under the default root.
                if known:
                    del locations[identifier]
                else:
                    locations[identifier] = str(folder)
                index = contained_path(self.root, '.project-locations.json')
                write_record(index, locations)

        return workspace

    def data_path(self, identifier, relative):
        parts = relative.split('/')
        if parts[0] not in ('images', 'calibration'):
            raise ProjectError("Choose the project's images or calibration folder.")

        with self.lock:
            path = self._folder(identifier)
            for part in parts:
                path = safe_child(path, part)

            return path

    def files(self, identifier, relative):
        folder = self.data_path(identifier, relative)
        if not folder.exists() and relative in ('images', 'calibration'):
            return []
        if not folder.is_dir():
            raise ProjectError('Unknown project folder.', 404)

        entries = []
        for child in folder.iterdir():
            try:
                path = safe_child(folder, child.name)
            except ProjectError:
                continue

            if path.is_dir() or (path.is_file() and path.suffix.lower() in ('.tiff', '.tif')):
                entries.append({'name': child.name, 'directory': path.is_dir()})

        return sorted(entries, key=lambda entry: (not entry['directory'], entry['name'].casefold()))

    def calibration_folder(self, identifier):
        with self.lock:
            folder = contained_path(self._folder(identifier), 'calibration')
            folder.mkdir(exist_ok=True)

            return folder

    def _publish(self, stage, destination, identifier):
        if browsable_project_path(self.root, destination) is not None:
            stage.rename(destination)
            return

        # Persist the location before publishing the completed project.
        index = contained_path(self.root, '.project-locations.json')
        locations = self._saved_locations()
        write_record(index, {**locations, identifier: str(destination)})

        try:
            stage.rename(destination)
        except OSError:
            write_record(index, locations)
            raise

    def _create(self, identifier, settings, sample_frames=False, destination=None):
        project = read_record(SAMPLES / 'project.json')
        project.update(settings)
        project.update(
            id=identifier,
            revision=1,
            sampleFrames=sample_frames,
            acquisition=ACQUISITION_DEFAULTS.copy(),
        )

        if not sample_frames:
            project['setupVersion'] = 2
            project['cameras'] = []
            project['synchronizer'] = {
                'deviceId': None,
                'profileId': None,
                'laserProfileId': None,
                'outputs': [],
                'trigger': [],
                'gate': [],
                'registrations': [],
            }
            self.library.read()

        destination = destination or self.root / identifier

        with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.create-') as staging:
            stage = Path(staging)

            if not sample_frames:
                (stage / 'images').mkdir()
                (stage / 'calibration').mkdir()

            write_record(stage / 'project.json', project)

            if sample_frames:
                write_record(stage / 'opensync.json', self.default_definitions)

            self._publish(stage, destination, identifier)

        return self.load(identifier)

    def create(self, body):
        object_fields(body, (*SETTINGS, 'rootId', 'creationId', 'parent'), ('name',))
        if body.get('rootId', ROOT['id']) != ROOT['id']:
            raise ProjectError("Choose the capture host's project root.")

        changes = settings_changes({key: body[key] for key in SETTINGS if key in body})
        token = body['creationId'] if 'creationId' in body else str(uuid.uuid4())
        if not isinstance(token, str) or not CREATION_UUID.fullmatch(token):
            raise ProjectError('The project creation ID must be a canonical UUID.')

        identifier = 'p-' + token.replace('-', '')
        parent = self.parent(body.get('parent', ''))
        parent_key = (
            parent.relative_to(self.root).as_posix()
            if parent.is_relative_to(self.root)
            else os.path.normcase(str(parent))
        )
        intent = changes if parent == self.root else {**changes, 'parent': parent_key}
        encoded = json.dumps(intent, sort_keys=True, separators=(',', ':')).encode('utf-8')
        fingerprint = hashlib.sha256(encoded).hexdigest()

        with self.lock:
            exists = any(data['id'] == identifier for _, data in self._locations(identifier))
            if exists:
                workspace = self.load(identifier)
                if workspace['project'].get('creationFingerprint') != fingerprint:
                    name = workspace['project']['name']
                    message = (
                        f'This draft already created the project {name!r} with different settings. '
                        'Restore the original values and retry, or cancel and open it from '
                        'Projects → Load Project.'
                    )
                    raise ProjectError(message, 409)

                return workspace, False

            # Store the request fingerprint with the project so a retry can find it.
            destination = (
                self.root / identifier
                if self.demo and 'parent' not in body
                else safe_child(parent, changes['name'])
            )
            recorded = self._saved_locations().get(identifier)
            if recorded and Path(recorded) != destination:
                message = 'This draft already belongs to a project in another folder.'
                raise ProjectError(message, 409)
            if destination.exists():
                message = 'A folder with this project name already exists in the selected parent.'
                raise ProjectError(message, 409)

            settings = {**changes, 'creationFingerprint': fingerprint}
            workspace = self._create(identifier, settings, destination=destination)

            return workspace, True

    def update(self, identifier, section, body):
        if section not in ('settings', 'acquisition', 'synchronizer', 'cameras'):
            raise ProjectError('Unknown project operation.', 404)

        object_fields(body, ('revision', section, 'profileRevision'), ('revision', section))
        if type(body['revision']) is not int or body['revision'] < 1:
            raise ProjectError('A valid project revision is required.')

        # The selected directory can also be opened by an instance with a different capture root.
        with self.lock, self._locked_folder(identifier) as folder:
            workspace, ids = self._records(identifier, folder)
            project = workspace['project']
            if body['revision'] != project['revision']:
                message = (
                    'Another save changed this project. Reopen it to load the latest revision.'
                )
                raise ProjectError(message, 409)

            changes = body[section]
            if section == 'settings':
                settings = settings_changes(changes)
                requested_layout = settings.pop('imageLayout', None)
                if (
                    requested_layout is not None
                    and requested_layout != project['imageLayout'].strip()
                ):
                    raise ProjectError('Image layout can only be set when creating a project.')
                project.update(settings)
            elif section == 'acquisition':
                acquisition = acquisition_settings(changes)
                project['acquisition'] = {**acquisition, 'sendLive': False}
            else:
                self._update_assignment(identifier, folder, section, workspace, ids, body)

            project['revision'] += 1
            path = contained_path(folder, 'project.json')
            write_record(path, project)
            saved, _ = self._records(identifier, folder)

            return saved

    def _update_assignment(self, identifier, folder, section, workspace, ids, body):
        if 'profileRevision' in body:
            profile_revision = body['profileRevision']
            if (
                type(profile_revision) is not int
                or profile_revision != workspace['profileRevision']
            ):
                message = (
                    'The profile library changed. '
                    'Reopen the assignment to load the latest profiles.'
                )
                raise ProjectError(message, 409)

        project = workspace['project']
        changes = body[section]
        registration_only = False

        if section == 'synchronizer':
            changes, registration_only = self._synchronizer_changes(folder, project, changes, ids)
            category = 'devices'
            profile_kind = 'profiles'
            assigned = changes['registrations']
            previous = project['synchronizer']['registrations']
        else:
            validate_cameras(changes, ids)
            category = 'cameraDevices'
            profile_kind = 'cameraProfiles'
            assigned = changes
            previous = project['cameras']

        next_devices = device_ids({**project, section: changes})[category]
        current_devices = device_ids(project)[category]
        added = next_devices - current_devices

        if added and not self.demo:
            self.inventory.snapshot(refresh=True)
            fresh, fresh_ids = self._records(identifier, folder)
            if fresh['profileRevision'] != workspace['profileRevision']:
                message = 'The profile library changed during discovery. Reopen the assignment.'
                raise ProjectError(message, 409)

            if any(not fresh_ids[category].get(key, {}).get('connected') for key in added):
                message = 'Refresh and select a connected device before making a new assignment.'
                raise ProjectError(message, 409)

            workspace['opensync'][category] = fresh['opensync'][category]

        retained = {(row['deviceId'], row['profileId']) for row in previous}
        archived = {
            profile['id']
            for profile in workspace['opensync'][profile_kind]
            if profile.get('archived')
        }
        for row in assigned:
            assignment = (row['deviceId'], row['profileId'])
            if row['profileId'] in archived and assignment not in retained:
                raise ProjectError('Choose a current shared profile for a new assignment.')

        project[section] = changes
        if not self.demo or project.get('setupVersion') == 2 or workspace['profileRevision'] > 1:
            catalog = {**workspace['opensync'], 'profiles': list(ids['profiles'].values())}
            remember_assignment(
                project,
                section,
                catalog,
                registration_only=registration_only,
            )

    def _synchronizer_changes(self, folder, project, changes, ids):
        registration_only = isinstance(changes, dict) and changes.keys() == {
            'deviceId',
            'registrations',
        }

        if registration_only:
            current = project['synchronizer']
            requested = changes['deviceId']
            if requested is not None and requested != current['deviceId']:
                raise ProjectError('Select a synchronizer with a complete assignment.')

            changes = {**current, **changes}

            stored = self._definitions(folder, project)
            frozen = with_saved_records(stored, project)
            for profile in frozen['profiles']:
                if profile['id'] == changes['profileId']:
                    ids['profiles'][profile['id']] = profile

        validate_synchronizer(changes, ids, allow_legacy_inputs=registration_only)

        return changes, registration_only
