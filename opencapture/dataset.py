"""
Store acquisition frames as TIFFs with a run-relative CSV index.

Create a RunDataset for a validated capture plan and call save_frame from
the capture controller in acquisition order. Use read_frame for readback.
"""

import csv
import json
import os
import stat
from contextlib import closing, contextmanager
from io import StringIO, TextIOWrapper
from multiprocessing import reduction
from pathlib import Path
from uuid import uuid4
from weakref import finalize

import imageio.v3 as iio
import numpy as np
import yaml
from PIL import Image

from .projects.folders import capture_destination, windows_extended_path
from .validation import ProjectError, settings_changes

if os.name == 'nt':
    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes

    from .experiment import _windows_handle_path

    class _UnicodeString(ctypes.Structure):
        _fields_ = (
            ('length', wintypes.USHORT),
            ('maximum_length', wintypes.USHORT),
            ('buffer', wintypes.LPWSTR),
        )

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = (
            ('length', wintypes.ULONG),
            ('root', wintypes.HANDLE),
            ('name', ctypes.POINTER(_UnicodeString)),
            ('attributes', wintypes.ULONG),
            ('security_descriptor', wintypes.LPVOID),
            ('security_qos', wintypes.LPVOID),
        )

    class _RenameInfo(ctypes.Structure):
        _fields_ = (
            ('replace', ctypes.c_ubyte),
            ('root', wintypes.HANDLE),
            ('length', wintypes.ULONG),
            ('name', wintypes.WCHAR * 1),
        )

    _ntdll = ctypes.WinDLL('ntdll')
    # IO_STATUS_BLOCK contains a pointer-sized status and byte count.
    _IoStatus = ctypes.c_size_t * 2

    def _take_windows_handle(handle):
        try:
            return msvcrt.open_osfhandle(handle, os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise

    def _check_ntstatus(status):
        if status < 0:
            raise ctypes.WinError(_ntdll.RtlNtStatusToDosError(status))

    def _private_run_security():
        # Match the protected owner, administrator and system ACL used by
        # Windows mkdir(mode=0o700) for a private temporary directory.
        sddl = 'D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)'
        security = wintypes.LPVOID()
        length = wintypes.ULONG()
        advapi = ctypes.WinDLL('advapi32', use_last_error=True)
        converted = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            1,
            ctypes.byref(security),
            ctypes.byref(length),
        )
        if not converted:
            raise ctypes.WinError(ctypes.get_last_error())

        try:
            return (ctypes.c_ubyte * length.value).from_buffer_copy(
                ctypes.string_at(security, length.value),
            )
        finally:
            ctypes.windll.kernel32.LocalFree(security)

    def _windows_open_at(
        parent,
        path,
        access,
        disposition,
        options,
        security=None,
    ):
        # NtCreateFile accepts a name relative to a directory handle.
        name = str(path)
        size = len(name.encode('utf-16-le'))
        buffer = ctypes.create_unicode_buffer(name)
        pointer = ctypes.cast(buffer, wintypes.LPWSTR)
        string = _UnicodeString(size, size, pointer)
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            msvcrt.get_osfhandle(parent),
            ctypes.pointer(string),
            0x1000,  # OBJ_DONT_REPARSE
            ctypes.cast(security, wintypes.LPVOID),
            None,
        )

        handle = wintypes.HANDLE()
        status = _ntdll.NtCreateFile(
            ctypes.byref(handle),
            access | 0x100000,  # SYNCHRONIZE
            ctypes.byref(attributes),
            ctypes.byref(_IoStatus()),
            None,
            0,
            7,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
            disposition,
            options | 0x20,  # FILE_SYNCHRONOUS_IO_NONALERT
            None,
            0,
        )
        _check_ntstatus(status)

        return _take_windows_handle(handle.value)

    def _windows_finish_frame(stream, target, replace=False):
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        if target is None:
            # FileDispositionInformation deletes the staging file on close.
            info = ctypes.c_ubyte(1)
            length = ctypes.sizeof(info)
            kind = 13
        else:
            name = target.name.encode('utf-16-le')
            length = _RenameInfo.name.offset + len(name)
            size = max(length, ctypes.sizeof(_RenameInfo))
            info = ctypes.create_string_buffer(size)
            rename = _RenameInfo.from_buffer(info)
            rename.replace = replace
            rename.length = len(name)
            info[_RenameInfo.name.offset : length] = name
            kind = 10  # FileRenameInformation

        status = _ntdll.NtSetInformationFile(
            handle,
            ctypes.byref(_IoStatus()),
            ctypes.byref(info),
            length,
            kind,
        )
        _check_ntstatus(status)


_INDEX_FIELDS = (
    'path',
    'camera_slot',
    'acquisition_order',
    'sample',
    'exposure_role',
    'device_frame_id',
    'device_timestamp_ticks',
)


class _Directory:
    """
    Own a directory descriptor for operations relative to that directory.

    fileno() stays bound to the opened directory across path changes.
    close() releases the descriptor and is idempotent.
    """

    def __init__(self, descriptor):
        self._descriptor = descriptor
        self.close = finalize(self, os.close, descriptor)

    def __reduce__(self):
        # Give the spawned writer the same pinned directory as its owner.
        descriptor = self.fileno()
        if os.name == 'nt':
            access = 0x1000A0  # SYNCHRONIZE | TRAVERSE | READ_ATTRIBUTES
            duplicate = reduction.DupHandle(msvcrt.get_osfhandle(descriptor), access)
        else:
            duplicate = reduction.DupFd(descriptor)

        return _restore_directory, (duplicate,)

    def fileno(self):
        if not self.close.alive:
            raise ValueError('The dataset is closed.')
        return self._descriptor

    def verify_path(self, path):
        opened = os.fstat(self.fileno())
        message = 'The capture directory changed after validation.'
        try:
            selected = path.stat()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise ProjectError(message) from error

        if not opened.st_ino or not os.path.samestat(selected, opened):
            raise ProjectError(message)

        return opened.st_dev, opened.st_ino

    def verify_private(self):
        if os.name == 'posix':
            opened = os.fstat(self.fileno())
            if opened.st_uid != os.geteuid() or opened.st_mode & 0o022:
                message = 'Only the capture account may own and write the run directory.'
                raise ProjectError(message)

    def open_child_directory(self, name):
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=self.fileno(),
        )
        return _Directory(descriptor)

    def create_directory(self, name, private=False, on_created=None, on_mkdir=None):
        if os.name == 'nt':
            descriptor = _windows_open_at(
                self.fileno(),
                name,
                0xA0,  # FILE_TRAVERSE | FILE_READ_ATTRIBUTES
                2,  # FILE_CREATE
                1,  # FILE_DIRECTORY_FILE
                _private_run_security() if private else None,
            )
            directory = _Directory(descriptor)
        else:
            os.mkdir(name, mode=0o700, dir_fd=self.fileno())
            if on_mkdir is not None:
                on_mkdir(self)
            directory = self.open_child_directory(name)

        try:
            if on_created is not None:
                on_created(directory)
            if private:
                directory.verify_private()
        except BaseException:
            directory.close()
            raise

        return directory

    def remove_output(self, relative):
        if os.name == 'nt':
            descriptor = _windows_open_at(
                self.fileno(),
                relative,
                0x10000,  # DELETE
                1,  # FILE_OPEN
                0x40,  # FILE_NON_DIRECTORY_FILE
            )
            with open(descriptor, 'rb') as stream:
                _windows_finish_frame(stream, None)
        else:
            os.unlink(relative, dir_fd=self.fileno())

    def open_output(self, path, mode, **options):
        if os.name == 'nt':
            access = _winapi.FILE_GENERIC_READ if mode == 'rb' else _winapi.FILE_GENERIC_WRITE
            if mode == 'xb':
                access |= 0x10000  # DELETE permits renaming the staged TIFF.
            if mode == 'r+b':
                access |= _winapi.FILE_GENERIC_READ
            existing = mode in ('a', 'rb', 'r+b')
            disposition = 1 if existing else 2  # FILE_OPEN or FILE_CREATE
            descriptor = _windows_open_at(
                self.fileno(),
                path,
                access,
                disposition,
                0x40,  # FILE_NON_DIRECTORY_FILE
            )
        else:
            if mode == 'rb':
                flags = os.O_RDONLY
            elif mode == 'r+b':
                flags = os.O_RDWR
            elif mode == 'a':
                flags = os.O_WRONLY | os.O_APPEND
            else:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL

            descriptor = os.open(
                path,
                flags | os.O_NOFOLLOW,
                0o600,
                dir_fd=self.fileno(),
            )

        return open(descriptor, mode, **options)


def _restore_directory(duplicate):
    descriptor = duplicate.detach()
    if os.name == 'nt':
        descriptor = _take_windows_handle(descriptor)

    return _Directory(descriptor)


def _open_destination(path):
    if os.name == 'nt':
        expected = windows_extended_path(path)
        handle = _winapi.CreateFile(
            expected,
            0x80,  # FILE_READ_ATTRIBUTES
            7,
            0,
            _winapi.OPEN_EXISTING,
            0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS
            0,
        )
        directory = _Directory(_take_windows_handle(handle))
        try:
            if _windows_handle_path(directory) != expected:
                message = 'The capture destination changed after validation.'
                raise ProjectError(message)
        except BaseException:
            directory.close()
            raise

        return directory

    search = getattr(os, 'O_SEARCH', getattr(os, 'O_PATH', os.O_RDONLY))
    flags = search | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except BaseException:
        os.close(descriptor)
        raise

    return _Directory(descriptor)


def _check_posix_run_parent(metadata, capture_uid):
    # mkdir and open are separate. The parent must protect the new name
    # until the controller has its run directory descriptor.
    trusted_owner = metadata.st_uid in (0, capture_uid)
    shared_write = metadata.st_mode & 0o022
    sticky = metadata.st_mode & stat.S_ISVTX
    if not trusted_owner or (shared_write and not sticky):
        message = (
            'Choose a capture destination owned by the capture account '
            'or root. A shared writable destination must have the '
            'sticky bit set.'
        )
        raise ProjectError(message)


def _allocate_run(roots, selection, name, on_created, on_mkdir):
    expected = Path(selection['path'])
    with closing(_open_destination(expected)) as parent:
        destination = capture_destination(
            roots,
            selection['root'],
            selection['folder'],
        )
        if destination.parts != expected.parts:
            message = 'The capture destination changed after validation.'
            raise ProjectError(message)
        parent.verify_path(destination)

        if os.name == 'posix':
            _check_posix_run_parent(os.fstat(parent.fileno()), os.geteuid())

        return parent.create_directory(
            name,
            private=True,
            on_created=on_created,
            on_mkdir=on_mkdir,
        )


def open_dataset_input(path):
    """
    Open a dataset file for reading while its directory entries may change.

    The caller closes the stream. On Windows, sharing delete access lets
    a download finish from its original handle after index confirmation.
    """
    with closing(_open_destination(path.parent)) as directory:
        return directory.open_output(path.name, 'rb')


def read_frame(path):
    """
    Read the original grayscale pixels from one saved frame.

    Pass the TIFF path returned by save_frame. Returns a two-dimensional
    unsigned NumPy array. File and decoder errors propagate to the caller.
    """
    return iio.imread(path, plugin='pillow', index=0)


def _rename_frame(parent, stream, staged, target):
    if os.name == 'nt':
        # A bare target name is relative to the open staging file's parent.
        _windows_finish_frame(stream, target)
        return

    # POSIX rename can replace an entry. The controller is the sole
    # writer inside the run, including on volumes without hard links.
    try:
        os.stat(target, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(target)

    os.rename(staged, target, src_dir_fd=parent, dst_dir_fd=parent)


@contextmanager
def _staged_output(directory, relative, stage_name, replace=False):
    staged = relative.with_name(stage_name)
    parent = directory.fileno()
    with directory.open_output(staged, 'xb') as stream:
        try:
            yield stream
            stream.flush()

            if not replace:
                _rename_frame(parent, stream, staged, relative)
            elif os.name == 'nt':
                _windows_finish_frame(stream, relative, replace=True)
            else:
                os.replace(staged, relative, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            if os.name == 'nt':
                _windows_finish_frame(stream, None)
            else:
                os.unlink(staged, dir_fd=parent)
            raise


def _yaml_bytes(document):
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    return text.encode('utf-8')


def _publish_tiff(directory, relative, pixels, metadata, stage_name):
    with _staged_output(directory, relative, stage_name) as stream:
        iio.imwrite(
            stream,
            pixels,
            plugin='pillow',
            extension='.tif',
            compression='raw',
            tiffinfo={270: json.dumps(metadata)},
        )


def _index_append_offset(index):
    end = index.seek(0, os.SEEK_END)
    boundary = end
    while boundary:
        index.seek(boundary - 1)
        if index.read(1) == b'\n':
            if boundary < end:
                index.truncate(boundary)
            return boundary
        boundary -= 1

    raise OSError('The frame index has no complete header.')


def _write_index_row(directory, row, *, header=False):
    text = StringIO(newline='')
    csv.writer(text).writerow(row)
    record = text.getvalue().encode('utf-8')

    mode = 'xb' if header else 'r+b'
    with directory.open_output('frames.csv', mode, buffering=0) as index:
        # A failed append may also have lost its rollback. Use the on-disk
        # boundary so a replacement writer preserves committed rows.
        start = 0 if header else _index_append_offset(index)

        try:
            if index.write(record) != len(record):
                raise OSError('Incomplete frame index write.')
        except OSError as error:
            try:
                index.truncate(start)
            except OSError as rollback:
                message = f'{error}. Could not roll back the index: {rollback}'
                raise OSError(message) from error
            raise


def _frame_name(roles, acquisition_order, sample, exposure_role):
    if type(acquisition_order) is not int or acquisition_order < 1:
        raise ValueError('Acquisition order must be a positive integer.')
    if sample is not None and (type(sample) is not int or sample < 1):
        raise ValueError('Sample must be a positive integer when known.')

    if exposure_role is None:
        return f'unpaired_{acquisition_order:06d}.tif'
    if exposure_role not in roles or sample is None:
        message = 'Supply a known sample and an exposure role from the plan.'
        raise ValueError(message)

    if exposure_role in ('A', 'B'):
        return f'pair_{sample:06d}_{exposure_role.lower()}.tif'
    return f'frame_{sample:06d}.tif'


class RunDataset:
    """
    Own the TIFFs and frames.csv for one newly allocated run directory.

    Pass a validated CapturePlan, its trusted roots mapping, and the
    project's image_layout ('Per camera' or 'Single folder'). The folder
    attribute gives the new run directory. Initialization raises
    ProjectError if the selected destination or layout is invalid, or
    OSError if the directory or its initial contents cannot be created.
    One controller calls save_frame synchronously for this run and
    calls close() to release its handle when writing finishes.
    With initialize_images=False, call initialize_images() once after
    taking ownership of the allocated folder. An optional on_allocate
    callback receives the run handle before filesystem identity checks.
    On POSIX it first receives the protected parent and created name
    while the writer obtains a descriptor for the new directory.
    """

    def __init__(
        self,
        plan,
        roots,
        image_layout=None,
        *,
        initialize_images=True,
        on_allocate=None,
        allocation_id=None,
    ):
        snapshot = plan.as_dict()
        if image_layout is None:
            image_layout = snapshot.get('image_layout', 'Per camera')
        settings = settings_changes({'imageLayout': image_layout})
        self._per_camera = settings['imageLayout'] == 'Per camera'

        self._roles = snapshot['sequence']['frame_roles']
        self._formats = {}
        for camera in snapshot['cameras']:
            self._formats[camera['alias']] = camera['pixel_format']

        selection = snapshot['destination']
        self._stage_name = f'{uuid4().hex}.tmp'
        self.directory_id = None
        self._allocation_parent = None
        self._run = None

        def record_created_name(parent):
            # mkdir succeeded in this pinned, protected parent. Send its
            # descriptor before the first lookup of the new name can stall.
            self._allocation_parent = parent
            try:
                on_allocate(self)
            finally:
                self._allocation_parent = None

        def record_allocation(directory):
            self._run = directory
            if on_allocate is not None:
                on_allocate(self)

        while True:
            name = f'run_{(allocation_id or uuid4()).hex}'
            self.folder = Path(selection['path']) / name
            try:
                self._run = _allocate_run(
                    roots,
                    selection,
                    name,
                    record_allocation,
                    record_created_name if on_allocate is not None else None,
                )
            except FileExistsError:
                allocation_id = None
                continue
            break

        try:
            self.directory_id = self._run.verify_path(self.folder)
            if initialize_images:
                self.initialize_images()
        except BaseException:
            self.close()
            raise

    def verify_directory(self):
        if self._run is None and self._allocation_parent is not None:
            parent = self._allocation_parent
            parent.verify_path(self.folder.parent)
            _check_posix_run_parent(os.fstat(parent.fileno()), os.geteuid())
            directory = parent.open_child_directory(self.folder.name)
            try:
                directory.verify_private()
                identity = directory.verify_path(self.folder)
                if self.directory_id is None:
                    # A parent-only receipt precedes every dataset write.
                    with os.scandir(directory.fileno()) as entries:
                        if next(entries, None) is not None:
                            message = 'The newly allocated run directory is no longer empty.'
                            raise ProjectError(message)
                elif identity != self.directory_id:
                    raise ProjectError('The capture directory changed after validation.')
            except BaseException:
                directory.close()
                raise

            self._run = directory
            self.directory_id = identity
            return identity

        self._run.verify_private()
        return self._run.verify_path(self.folder)

    def initialize_images(self):
        with closing(self._run.create_directory('images')) as images:
            if self._per_camera:
                for slot in self._formats:
                    images.create_directory(slot).close()

        _write_index_row(self._run, _INDEX_FIELDS, header=True)
        self._run.verify_path(self.folder)

    def close(self):
        """
        Release the directory handle when the controller finishes writing.

        Saved files remain readable. Later save_frame calls raise ValueError.
        """
        if self._run is not None:
            self._run.close()
        if self._allocation_parent is not None:
            self._allocation_parent.close()
            self._allocation_parent = None

    def __getstate__(self):
        state = vars(self).copy()
        if self._run is None or not self._run.close.alive:
            # A late cleanup fault may require a report-only writer.
            state['_run'] = None
        return state

    @contextmanager
    def _metadata_directory(self, name):
        pinned = self._run is not None and self._run.close.alive
        if pinned or self._allocation_parent is not None:
            if self._run is None or self.directory_id is None:
                self.verify_directory()
            else:
                self._run.verify_path(self.folder)
            yield self._run
            return

        if name != 'run.yaml':
            raise ValueError('The dataset is closed.')

        # After host or dataset teardown, only revise the original run.
        with closing(_open_destination(self.folder)) as directory:
            opened = os.fstat(directory.fileno())
            identity = (opened.st_dev, opened.st_ino)
            if not opened.st_ino or identity != self.directory_id:
                raise ProjectError('The capture directory changed after validation.')
            yield directory

    def reclaim_staging(self):
        # The replacement writer has exclusive ownership of these names
        # after the previous process exits. Never enumerate user files.
        parents = [Path('.')]
        if self._per_camera:
            parents.extend(Path('images', slot) for slot in self._formats)
        else:
            parents.append(Path('images'))

        with self._metadata_directory('run.yaml') as directory:
            for parent in parents:
                try:
                    directory.remove_output(parent / self._stage_name)
                except FileNotFoundError:
                    continue

    def write_yaml(self, name, document):
        """
        Publish experiment.yaml once or atomically update run.yaml.

        Both names are relative to the open run directory. Serialization
        and publication errors propagate to the capture controller.
        """
        if name not in ('experiment.yaml', 'run.yaml'):
            raise ValueError('Unknown acquisition metadata file.')

        contents = _yaml_bytes(document)
        with self._metadata_directory(name) as directory:
            with _staged_output(
                directory,
                Path(name),
                self._stage_name,
                replace=name == 'run.yaml',
            ) as stream:
                stream.write(contents)

    def report_matches(self, report):
        """
        Check the pinned run.yaml against the intended publication.

        An absent or different report returns False. Read errors propagate
        so the controller can distinguish a mismatch from an unknown result.
        """
        expected = _yaml_bytes(report)
        with self._metadata_directory('run.yaml') as directory:
            try:
                with directory.open_output('run.yaml', 'rb') as stream:
                    return stream.read(len(expected) + 1) == expected
            except FileNotFoundError:
                return False

    def counts_after_writer_stop(self):
        """
        Read committed rows once all frame writes have stopped.

        A write can reach the index before the controller receives its
        acknowledgement. Trim an interrupted last row and leave published
        images in place. Return saved counts by slot and complete samples.
        """
        saved, completed, _ = self.reconcile_writes(())
        return saved, completed

    def reconcile_writes(self, outstanding, progress=None):
        """
        Recount the index and identify safe retries after writer exit.

        Restore missing rows from published TIFFs with matching identity.
        Only a frame with neither a row nor a file is safe to write again.
        """
        unindexed = {
            (item['camera_slot'], item['acquisition_order']): item for item in outstanding
        }
        saved = dict.fromkeys(self._formats, 0)
        expected = {(slot, role) for slot in saved for role in self._roles}
        partial_samples = {}
        completed = 0
        self.first_image = None

        def count_frame(path, slot, sample, role):
            nonlocal completed
            if self.first_image is None:
                self.first_image = self.folder / path
            saved[slot] += 1
            if progress is not None:
                progress()
            if not sample:
                return

            sample = int(sample)
            identities = partial_samples.setdefault(sample, set())
            identities.add((slot, role))
            if identities == expected:
                completed += 1
                del partial_samples[sample]

        with self._run.open_output('frames.csv', 'r+b') as index:
            index.readline()
            while True:
                start = index.tell()
                line = index.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    index.truncate(start)
                    break

                path, slot, order, sample, role, *_ = next(csv.reader([line.decode('utf-8')]))
                unindexed.pop((slot, int(order)), None)
                count_frame(path, slot, sample, role)

        unpublished = set()
        for key, identity in unindexed.items():
            relative = self._frame_path(
                identity['camera_slot'],
                identity['acquisition_order'],
                identity['sample'],
                identity['exposure_role'],
            )
            try:
                stream = self._run.open_output(relative, 'rb')
            except FileNotFoundError:
                unpublished.add(key)
                if progress is not None:
                    progress()
                continue

            with stream, Image.open(stream) as image:
                metadata = json.loads(image.tag_v2[270])

            slot = identity['camera_slot']
            expected_metadata = {
                **identity,
                'pixel_format': self._formats[slot],
                'path': relative.as_posix(),
            }
            if metadata != expected_metadata:
                message = f'TIFF identity differs from the pending write: {relative}'
                raise ValueError(message)

            _write_index_row(self._run, [metadata[field] for field in _INDEX_FIELDS])
            count_frame(relative, slot, identity['sample'], identity['exposure_role'])

        return saved, completed, unpublished

    def _frame_path(self, camera_slot, acquisition_order, sample, exposure_role):
        name = _frame_name(self._roles, acquisition_order, sample, exposure_role)
        if self._per_camera:
            return Path('images', camera_slot, name)
        return Path('images', f'{camera_slot}_{name}')

    def _confirmed_identity(self, slot, order):
        if slot not in self._formats or order < 1:
            raise ValueError('Invalid camera stream identity.')

        sample_index, role_index = divmod(order - 1, len(self._roles))
        sample = sample_index + 1
        role = self._roles[role_index]
        relative = self._frame_path(slot, order, sample, role)
        return {
            'path': relative.as_posix(),
            'sample': sample,
            'exposure_role': role,
        }

    def prepare_confirmed_frame(self, slot, order):
        # Keep the indexed original readable until the complete index can
        # switch to the confirmed names and matching TIFF descriptions.
        identity = self._confirmed_identity(slot, order)
        original = self._frame_path(slot, order, None, None)
        with self._run.open_output(original, 'rb') as stream:
            with Image.open(stream) as image:
                metadata = json.loads(image.tag_v2[270])
                pixels = np.array(image)

        metadata.update(identity)
        _publish_tiff(self._run, Path(identity['path']), pixels, metadata, self._stage_name)

    def complete_samples(self, through, progress=None):
        expected = {
            (slot, role) for slot in self._formats for role in self._roles
        }
        identities = {}
        with self._run.open_output('frames.csv', 'rb') as stream:
            with TextIOWrapper(stream, encoding='utf-8', newline='') as index:
                for row in csv.DictReader(index):
                    order = int(row['acquisition_order'])
                    offset, phase = divmod(order - 1, len(self._roles))
                    sample = offset + 1
                    if sample <= through:
                        identity = row['camera_slot'], self._roles[phase]
                        identities.setdefault(sample, set()).add(identity)

                    if progress is not None:
                        progress()

        return {
            sample for sample, members in identities.items() if members == expected
        }

    def publish_confirmed_index(self, samples=None, progress=None):
        relative = Path('frames.csv')
        first_image = None
        with _staged_output(self._run, relative, self._stage_name, replace=True) as staged:
            with self._run.open_output(relative, 'rb') as original:
                reader = csv.DictReader(TextIOWrapper(original, encoding='utf-8', newline=''))
                output = TextIOWrapper(staged, encoding='utf-8', newline='', write_through=True)
                try:
                    writer = csv.DictWriter(output, fieldnames=_INDEX_FIELDS)
                    writer.writeheader()
                    for row in reader:
                        order = int(row['acquisition_order'])
                        sample = (order - 1) // len(self._roles) + 1
                        if samples is None or sample in samples:
                            row.update(self._confirmed_identity(row['camera_slot'], order))
                        if first_image is None:
                            first_image = self.folder / row['path']
                        writer.writerow(row)
                        if progress is not None:
                            progress()
                finally:
                    output.detach()

        return first_image

    def discard_frame_copy(self, slot, order, *, confirmed):
        if confirmed:
            identity = self._confirmed_identity(slot, order)
            relative = Path(identity['path'])
        else:
            relative = self._frame_path(slot, order, None, None)

        try:
            self._run.remove_output(relative)
        except FileNotFoundError:
            # An interrupted preparation may never have published its copy.
            pass

    def validate_pixels(self, camera_slot, pixels):
        if camera_slot not in self._formats:
            raise ValueError('Choose an assigned camera slot.')
        if not isinstance(pixels, np.ndarray):
            raise ValueError('Supply pixels as a NumPy array.')
        if pixels.ndim != 2 or pixels.size == 0:
            raise ValueError('Supply a nonempty two-dimensional frame.')

        pixel_format = self._formats[camera_slot]
        sample_type = np.uint8 if pixel_format == 'Mono8' else np.uint16
        if pixels.dtype.type is not sample_type:
            message = f'{pixel_format} requires {sample_type.__name__} pixels.'
            raise ValueError(message)

    def save_frame(
        self,
        pixels,
        *,
        camera_slot,
        acquisition_order,
        sample,
        exposure_role,
        device_frame_id=None,
        device_timestamp_ticks=None,
    ):
        """
        Publish a grayscale frame and append its identity to frames.csv.

        Supply a two-dimensional NumPy array of unsigned samples matching
        the assigned camera_slot. acquisition_order and known sample
        numbers start at one for each camera. Use a plan exposure_role,
        or None for an unresolved exposure. Its sample may be None.

        Returns the published TIFF path. Invalid pixels or identities
        raise ValueError. Filename collisions raise FileExistsError.
        A changed run directory raises ProjectError. Encoder, publication
        and index I/O errors propagate to the caller.
        """
        self.validate_pixels(camera_slot, pixels)
        relative = self._frame_path(camera_slot, acquisition_order, sample, exposure_role)
        self._run.verify_path(self.folder)
        metadata = {
            'path': relative.as_posix(),
            'camera_slot': camera_slot,
            'acquisition_order': acquisition_order,
            'sample': sample,
            'exposure_role': exposure_role,
            'pixel_format': self._formats[camera_slot],
            'device_frame_id': device_frame_id,
            'device_timestamp_ticks': device_timestamp_ticks,
        }
        _publish_tiff(self._run, relative, pixels, metadata, self._stage_name)

        _write_index_row(self._run, [metadata[key] for key in _INDEX_FIELDS])

        return self.folder / relative
