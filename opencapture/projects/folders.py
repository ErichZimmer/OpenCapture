import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path, PureWindowsPath

from filelock import FileLock

from ..validation import ProjectError


def app_data_root():
    try:
        return (Path.home() / '.opencapture').resolve()
    except RuntimeError as error:
        message = 'Cannot resolve the OpenCapture app-data directory.'
        raise ProjectError(message, 403) from error


def default_project_root(state_root):
    return state_root.parent / 'OpenCapture Projects'


def windows_extended_path(path):
    name = str(path)
    if name.startswith('\\\\?\\'):
        return name

    if name.startswith('\\\\'):
        name = 'UNC\\' + name[2:]
    return '\\\\?\\' + name


def outside_state(path, state_root):
    try:
        folder = Path(path).expanduser().resolve()
    except RuntimeError as error:
        raise ProjectError('Cannot resolve the selected path.', 403) from error

    _check_outside_state(folder, state_root)
    return folder


def _kernel_mount(path):
    descriptor = os.open(path, getattr(os, 'O_PATH', os.O_RDONLY))
    try:
        folder = Path(os.readlink(f'/proc/self/fd/{descriptor}'))
        with open(f'/proc/self/fdinfo/{descriptor}', 'rb') as info:
            for line in info:
                key, _, value = line.partition(b':')
                if key == b'mnt_id':
                    return folder, value.strip()
    finally:
        os.close(descriptor)

    raise OSError('The kernel did not report a mount ID.')


def _mount_path(field):
    name = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), field)
    return Path(os.fsdecode(name))


def _contains_directory(state_root, identities):
    # A share or bind mount can hide a managed directory's ancestors.
    pending = [state_root]
    visited = set()
    while pending:
        folder = pending.pop()
        metadata = folder.lstat()
        attributes = getattr(metadata, 'st_file_attributes', 0)
        reparse_point = attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if not stat.S_ISDIR(metadata.st_mode) or reparse_point:
            continue

        identity = (metadata.st_dev, metadata.st_ino)
        if identity in identities:
            return True
        if identity in visited:
            continue
        visited.add(identity)

        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))

    return False


def _matches_backing_prefix(backing, protected, directory, source, target):
    expected_parts = protected.parts
    prefix = backing.parts[: len(expected_parts)]
    if prefix == expected_parts:
        return True
    if len(prefix) < len(expected_parts):
        return False

    # A bind mount of the prefix or one of its parents exposes the
    # prefix's identity even when its original path is inaccessible.
    _, source_root, source_point = source
    source_depth = len(source_root.parts)
    if source_depth <= len(prefix):
        visible_prefix = source_point.joinpath(*prefix[source_depth:])
        try:
            return visible_prefix.samefile(directory)
        except PermissionError:
            # An ancestor can allow traversal while denying attribute access.
            pass

    # The mount hides its root's parents. Compare the kernel's spellings
    # there, allowing equivalent Unicode and case on insensitive volumes.
    _, root, point = target
    hidden = len(root.parts)
    for actual, expected in zip(prefix[:hidden], root.parts):
        actual = unicodedata.normalize('NFD', actual).casefold()
        expected = unicodedata.normalize('NFD', expected).casefold()
        if actual != expected:
            return False

    # Inside the mount, the filesystem can settle alternate spellings.
    # Compare at the first differing entry before looking below it.
    parent = point
    for actual, expected in zip(prefix[hidden:], expected_parts[hidden:]):
        child = parent / expected
        if actual != expected and not (parent / actual).samefile(child):
            return False
        parent = child

    return True


def _mounted_state_alias(folder, state_root, identities):
    if sys.platform == 'win32':
        paths = (windows_extended_path(path) for path in (folder, state_root))
        if not any(name.casefold().startswith('\\\\?\\unc\\') for name in paths):
            return False

        # The app-data walk skips reparse points, including volume mounts.
        state_volume = state_root.stat().st_dev
        if all(volume != state_volume for volume, _ in identities):
            return False

        return _contains_directory(state_root, identities)

    if sys.platform != 'linux':
        return False

    try:
        selected, selected_id = _kernel_mount(folder)
        state, state_id = _kernel_mount(state_root)

        mounts = {}
        with open('/proc/self/mountinfo', 'rb') as table:
            for line in table:
                mount_id, _, device, root, point, _ = line.split(b' ', 5)
                mounts[mount_id] = (
                    device,
                    _mount_path(root),
                    _mount_path(point),
                )

        selected_device, root, point = mounts[selected_id]
        backing = root / selected.relative_to(point)
        _, root, point = mounts[state_id]
        state_backing = root / state.relative_to(point)
    except (OSError, KeyError, ValueError):
        # Procfs may be unavailable or a mount may have moved.
        return _contains_directory(state_root, identities)

    # The backing paths are comparable only on the same major:minor device.
    for mount_id, (device, root, point) in mounts.items():
        if device != selected_device or mount_id == selected_id:
            continue

        if mount_id == state_id:
            protected, directory = state_backing, state
        elif point.is_relative_to(state):
            protected, directory = root, point
        else:
            continue

        try:
            if not _matches_backing_prefix(
                backing,
                protected,
                directory,
                mounts[selected_id],
                mounts[mount_id],
            ):
                continue

            suffix = backing.parts[len(protected.parts) :]
            counterpart = directory.joinpath(*suffix)
            if counterpart.samefile(folder):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue

    return False


def _check_outside_state(folder, state_root):
    if state_root is None:
        return

    message = 'Choose a project directory outside the OpenCapture app-data folder.'
    try:
        state = state_root.stat()
    except FileNotFoundError:
        # On first launch there is no directory identity to compare yet.
        if os.name == 'nt':
            folder = PureWindowsPath(windows_extended_path(folder))
            state_root = PureWindowsPath(windows_extended_path(state_root))
        if folder.is_relative_to(state_root):
            raise ProjectError(message, 403)
        return

    accessible_child = None
    nearest = None
    identities = set()
    for ancestor in (folder, *folder.parents):
        try:
            selected = ancestor.stat()
        except FileNotFoundError:
            continue
        except PermissionError:
            if accessible_child is None:
                raise

            # A traversable ancestor can deny attribute access. If it is
            # app-data, its accessible child has the same identity via
            # the app-data path too.
            child, child_stat = accessible_child
            relative = child.relative_to(ancestor)
            try:
                counterpart = (state_root / relative).stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            matches = os.path.samestat(child_stat, counterpart)
        else:
            matches = os.path.samestat(state, selected)
            accessible_child = ancestor, selected
            identities.add((selected.st_dev, selected.st_ino))
            if nearest is None:
                nearest = ancestor

        if matches:
            raise ProjectError(message, 403)

    if identities and _mounted_state_alias(nearest, state_root, identities):
        raise ProjectError(message, 403)


def folder_part(name):
    if (
        not isinstance(name, str)
        or not name.strip()
        or name.startswith('.')
        or name.endswith((' ', '.'))
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or PureWindowsPath(name).is_reserved()
        or len(name) > 120
    ):
        raise ProjectError('Choose a valid folder name.')
    return name


def safe_child(parent, name):
    folder_part(name)
    candidate = parent / name
    if candidate.is_symlink() or candidate.resolve() != candidate:
        raise ProjectError('The selected folder is outside the capture root.', 403)
    return candidate


def resolve_selection(root, path):
    try:
        resolved = path.resolve(strict=True)
    except RuntimeError as error:
        raise ProjectError('Cannot resolve a linked path.', 403) from error

    # Windows can enable case sensitivity per directory. Compare the
    # canonical root components exactly, including on those volumes.
    inside = resolved.parts[: len(root.parts)] == root.parts
    if not inside or resolved != path:
        raise ProjectError('The selected path is outside its authorized location.', 403)

    return resolved


def choose_parent(root, relative):
    if not isinstance(relative, str):
        raise ProjectError('Choose a capture-host parent folder.')
    path = root
    parts = relative.split('/') if relative else ()

    for part in parts:
        path = safe_child(path, part)
        if not path.is_dir() or (path / 'project.json').exists():
            raise ProjectError('Choose an existing folder outside a project.')

    return path


def host_directory(root, value):
    if not isinstance(value, str) or '\x00' in value:
        raise ProjectError('Enter an existing parent folder.')
    if os.name == 'nt' and len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]

    path = Path(value)
    if not path.is_absolute():
        return choose_parent(root, value.replace(os.sep, '/'))

    if os.name == 'nt' and str(path).startswith(('\\\\.\\', '\\\\?\\')):
        raise ProjectError('Choose a folder using a drive letter or a network share.')
    try:
        parent = path.resolve(strict=True)
        if not parent.is_dir():
            raise ProjectError('The parent folder must be an existing directory.')
    except (OSError, RuntimeError) as error:
        raise ProjectError(
            'The parent folder cannot be opened. Check the path and its permissions.'
        ) from error

    return parent


def _allows_run_directory(folder):
    if os.name != 'nt':
        return os.access(
            folder,
            os.W_OK | os.X_OK,
            effective_ids=os.access in os.supports_effective_ids,
        )

    import _winapi

    # Request FILE_ADD_SUBDIRECTORY on the existing directory. Windows
    # evaluates the caller's access token without creating a probe folder.
    add_subdirectory = 0x0004
    share_read_write_delete = 0x0007
    backup_semantics = 0x02000000
    try:
        handle = _winapi.CreateFile(
            str(folder),
            add_subdirectory,
            share_read_write_delete,
            0,
            _winapi.OPEN_EXISTING,
            backup_semantics,
            0,
        )
    except PermissionError:
        return False

    _winapi.CloseHandle(handle)
    return True


def capture_destination(roots, root_id, relative):
    if not isinstance(root_id, str) or root_id not in roots:
        raise ProjectError('Choose an authorized capture root.')
    if not isinstance(relative, str):
        raise ProjectError('Choose a folder relative to the capture root.')

    state = app_data_root()
    root = outside_state(roots[root_id], state)
    folder = root
    parts = relative.split('/') if relative else ()
    for part in parts:
        folder = safe_child(folder, part)

    if not folder.is_dir() or not _allows_run_directory(folder):
        raise ProjectError('Choose an existing, writable capture folder.')

    destination = resolve_selection(root, folder)
    _check_outside_state(destination, state)
    return destination


def storage_lock(path):
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        pass
    else:
        attributes = getattr(metadata, 'st_file_attributes', 0)
        if not stat.S_ISREG(metadata.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProjectError('The storage lock must be a regular file.', 403)

    # The parent is canonical. Keep the Windows lock file in place across unlocks
    # so an instance starting concurrently never has to resolve a delete-pending name.
    return FileLock(path, timeout=5, preserve_lock_file=os.name == 'nt')


def manifest_lock(folder):
    # All capture roots that refer to this physical directory must share its manifest lock.
    # Keeping locks in the host's temporary directory also permits listing a read-only project.
    name = os.fsencode(os.path.normcase(str(folder)))
    digest = hashlib.sha256(name).hexdigest()
    filename = f'opencapture-project-{digest}.lock'
    path = Path(tempfile.gettempdir()) / filename

    return storage_lock(path)


def project_parent(root, value):
    parent = host_directory(root, value)

    for ancestor in (parent, *parent.parents):
        if ancestor == root:
            break

        manifest = ancestor / 'project.json'
        if not manifest.is_file():
            continue
        # The default-root navigator treats any project.json as the end of that branch.
        if ancestor.is_relative_to(root):
            raise ProjectError('Choose a parent folder outside an existing project.')

        with manifest_lock(ancestor):
            try:
                with manifest.open('rb') as source:
                    record = json.loads(source.read(1024 * 1024 + 1))
            except FileNotFoundError:
                continue
            except (UnicodeError, ValueError, RecursionError):
                continue

        if (
            isinstance(record, dict)
            and record.get('schemaVersion') == 1
            and 'sampleFrames' in record
            and 'id' in record
        ):
            raise ProjectError('Choose a parent folder outside an existing project.')

    return parent


def browse_directory(root, body):
    value = body.get('path', str(root))
    if value is None:
        if os.name == 'nt':
            from ctypes import windll
            from string import ascii_uppercase

            mask = windll.kernel32.GetLogicalDrives()
            folders = [
                letter + ':\\'
                for index, letter in enumerate(ascii_uppercase)
                if mask & (1 << index)
            ]
        else:
            folders = ['/']

        return {'path': None, 'parent': None, 'folders': folders}

    try:
        folder = host_directory(root, value)
    except ProjectError:
        if body.get('initial') is not True:
            raise
        folder = root

    folders = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        folders.append(entry.name)
                except OSError:
                    continue
    except OSError as error:
        raise ProjectError(
            'This folder could not be listed. Check its permissions.',
            403,
        ) from error

    return {
        'path': str(folder),
        'parent': str(folder.parent) if folder != folder.parent else None,
        'folders': sorted(folders, key=str.casefold),
    }


def child_folders(root, relative):
    parent = choose_parent(root, relative)
    children = []

    for child in parent.iterdir():
        try:
            safe = safe_child(parent, child.name)
            if safe.is_dir() and not (safe / 'project.json').exists():
                children.append(child.name)
        except (OSError, ProjectError):
            continue

    return {'path': relative, 'folders': sorted(children, key=str.casefold)}


def browsable_project_path(root, folder):
    if folder.is_relative_to(root):
        relative = folder.relative_to(root)
        try:
            for part in relative.parts:
                folder_part(part)
        except ProjectError:
            return None
        return relative.as_posix()
    return None


def project_directories(root):
    for parent, children, files in os.walk(root):
        folder = Path(parent)
        if folder != root and 'project.json' in files:
            children.clear()
            yield folder
            continue

        allowed = []
        for name in children:
            try:
                safe_child(folder, name)
                allowed.append(name)
            except (OSError, ProjectError):
                continue

        children[:] = allowed
