"""
Store acquisition frames as TIFFs with a run-relative CSV index.

Create a RunDataset for a validated capture plan and call save_frame from
the capture controller in acquisition order. Use read_frame for readback
and recover_run to reconcile an allocated run after its writer exits.
"""

import csv
import json
import os
import re
import stat
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from weakref import finalize

import imageio.v3 as iio
import numpy as np
import yaml

from .project_folders import capture_destination, windows_extended_path
from .validation import CAMERA_SLOTS, ProjectError, settings_changes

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

    def _windows_finish_frame(stream, target, *, replace=False):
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
)


def _verify_private_run(descriptor):
    # Some mounts assign fixed permissions regardless of mkdir.
    opened = os.fstat(descriptor)
    if opened.st_uid != os.geteuid() or opened.st_mode & 0o022:
        message = 'Only the capture account may own and write the run directory.'
        raise ProjectError(message)


class _Directory:
    """
    Own a directory descriptor for operations relative to that directory.

    fileno() stays bound to the opened directory across path changes.
    close() releases the descriptor and is idempotent.
    """

    def __init__(self, descriptor):
        self._descriptor = descriptor
        self.close = finalize(self, os.close, descriptor)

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

    def create_directory(self, name, private=False):
        if os.name == 'nt':
            access = 0xA0  # FILE_TRAVERSE | FILE_READ_ATTRIBUTES
            if private:
                access |= 0x10000  # DELETE permits publishing the run.

            descriptor = _windows_open_at(
                self.fileno(),
                name,
                access,
                2,  # FILE_CREATE
                1,  # FILE_DIRECTORY_FILE
                _private_run_security() if private else None,
            )
        else:
            os.mkdir(name, mode=0o700, dir_fd=self.fileno())
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=self.fileno(),
            )

            if private:
                try:
                    _verify_private_run(descriptor)
                except BaseException:
                    os.close(descriptor)
                    raise

        return _Directory(descriptor)

    def open_directory(self, name):
        if os.name == 'nt':
            descriptor = _windows_open_at(self.fileno(), name, 0xA0, 1, 1)
        else:
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=self.fileno(),
            )

        return _Directory(descriptor)

    def names(self, path):
        if os.name != 'nt':
            return os.listdir(self.fileno())

        # Windows listdir takes a path. Open each listed file relative
        # to this handle, and reject a displaced directory.
        self.verify_path(path)
        names = os.listdir(path)
        self.verify_path(path)
        return names

    def open_input(self, name):
        if os.name == 'nt':
            descriptor = _windows_open_at(
                self.fileno(),
                name,
                _winapi.FILE_GENERIC_READ,
                1,
                0x40,
            )
        else:
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self.fileno(),
            )

        stream = open(descriptor, 'rb')
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            stream.close()
            raise ProjectError('Expected a regular dataset file.')

        return stream

    def discard_staged(self, path):
        # A rename may have completed just before an interruption.
        # Only the staging name is eligible for cleanup.
        try:
            if os.name == 'nt':
                descriptor = _windows_open_at(self.fileno(), path, 0x10000, 1, 0x40)
                with open(descriptor, 'wb') as stream:
                    _windows_finish_frame(stream, None)
            else:
                os.unlink(path, dir_fd=self.fileno())
        except FileNotFoundError:
            pass

    def open_output(self, path, mode, **options):
        if os.name == 'nt':
            access = _winapi.FILE_GENERIC_WRITE
            if mode.startswith('x'):
                access |= 0x10000  # DELETE permits renaming the staged file.
            disposition = 1 if mode == 'a' else 2  # FILE_OPEN or FILE_CREATE
            descriptor = _windows_open_at(
                self.fileno(),
                path,
                access,
                disposition,
                0x40,  # FILE_NON_DIRECTORY_FILE
            )
        else:
            flags = os.O_APPEND if mode == 'a' else os.O_CREAT | os.O_EXCL
            descriptor = os.open(
                path,
                flags | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=self.fileno(),
            )

        return open(descriptor, mode, **options)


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


def _allocate_run(roots, selection, snapshot):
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

        # A visible run must have a complete plan even if setup stops
        # before the index, image directories or initial report exist.
        staged = Path(f'.allocating-{uuid4().hex}')
        run = parent.create_directory(staged, private=True)
        try:
            with run.open_output('experiment.yaml', 'xb') as stream:
                stream.write(snapshot)

            while True:
                name = Path(f'run_{uuid4().hex}')
                try:
                    _rename_frame(parent.fileno(), run, staged, name)
                except FileExistsError:
                    continue
                return destination / name, run
        except BaseException:
            run.close()
            raise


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
def _staged_output(directory, relative, mode='xb', *, replace=False, **options):
    staged = relative.with_name(f'{uuid4().hex}.tmp')
    parent = directory.fileno()
    with directory.open_output(staged, mode, **options) as stream:
        try:
            yield stream
            stream.flush()

            if not replace:
                _rename_frame(parent, stream, staged, relative)
            elif os.name == 'nt':
                _windows_finish_frame(stream, relative, replace=True)
            else:
                os.replace(staged, relative, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException as error:
            try:
                directory.discard_staged(staged)
            except OSError as cleanup_error:
                error.add_note(f'Could not remove {staged}: {cleanup_error}')
            raise


def _publish_tiff(directory, relative, pixels, identity):
    with _staged_output(directory, relative) as stream:
        iio.imwrite(
            stream,
            pixels,
            plugin='pillow',
            extension='.tif',
            compression='raw',
            tiffinfo={270: json.dumps(identity)},  # TIFF ImageDescription
        )


def _write_report(run, report):
    with _staged_output(run, Path('run.yaml'), replace=True) as stream:
        yaml.safe_dump(report, stream, encoding='utf-8', sort_keys=False)


def _initial_report(snapshot, run_id, created_at):
    cameras = {}
    for camera in snapshot['cameras']:
        slot = camera['alias']
        if slot not in CAMERA_SLOTS or slot in cameras:
            raise ProjectError('Expected unique camera slots in the run plan.')
        cameras[slot] = {
            'serial': camera['serial'],
            'expected': camera['expected_frames'],
            'saved': 0,
        }

    return {
        'schema_version': 1,
        'run_id': run_id,
        'experiment': 'experiment.yaml',
        'frames': 'frames.csv',
        'image_layout': snapshot['destination']['image_layout'],
        'mode': snapshot['capture']['mode'],
        'samples': snapshot['capture']['samples'],
        'cameras': cameras,
        'created_at': created_at,
        'started_at': None,
        'finished_at': None,
        'outcome': 'in_progress',
    }


def _write_index_row(directory, row, mode='a'):
    with directory.open_output(
        'frames.csv',
        mode,
        encoding='utf-8',
        newline='',
    ) as index:
        csv.writer(index).writerow(row)


def _frame_name(roles, acquisition_order, sample, exposure_role):
    if type(acquisition_order) is not int or acquisition_order < 1:
        raise ValueError('Acquisition order must be a positive integer.')
    if sample is not None and (type(sample) is not int or sample < 1):
        raise ValueError('Sample must be a positive integer when known.')

    if exposure_role is None and 'A' in roles:
        return f'unpaired_{acquisition_order:06d}.tif'
    if exposure_role not in roles or sample is None:
        message = 'Supply a known sample and an exposure role from the plan.'
        raise ValueError(message)

    if exposure_role in ('A', 'B'):
        return f'pair_{sample:06d}_{exposure_role.lower()}.tif'
    return f'frame_{sample:06d}.tif'


def _frame_path(per_camera, slot, name):
    if per_camera:
        return Path('images', slot, name)
    return Path('images', f'{slot}_{name}')


def _read_frame_record(directory, relative, report, roles):
    with directory.open_input(relative.name) as stream:
        tags = iio.immeta(stream, plugin='pillow', extension='.tif', index=0)

    try:
        identity = json.loads(tags['ImageDescription'])
        row = identity['frame']
        slot = row['camera_slot']
        if identity['run_id'] != report['run_id'] or slot not in report['cameras']:
            raise ValueError('Frame belongs to a different run or camera.')

        name = _frame_name(
            roles,
            row['acquisition_order'],
            row['sample'],
            row['exposure_role'],
        )
        per_camera = report['image_layout'] == 'Per camera'
        expected = _frame_path(per_camera, slot, name)
        path = relative.as_posix()
        if path != row['path'] or path != expected.as_posix():
            raise ValueError('Frame identity does not match its path.')

        position = identity['position']
        if type(position) is not int or position < 1:
            raise ValueError('Invalid publication order.')
    except (KeyError, TypeError, ValueError) as error:
        raise ProjectError(f'Invalid frame identity in {relative}.') from error

    return position, row


def _image_directory(parent, name, setup):
    try:
        return parent.open_directory(name)
    except FileNotFoundError:
        if not setup:
            raise
    return parent.create_directory(name)


def _scan_frames(run, folder, report, roles, setup):
    records = {}
    temporary = []
    with ExitStack() as handles:
        images = _image_directory(run, 'images', setup)
        handles.callback(images.close)
        locations = {Path('.'): run, Path('images'): images}
        if report['image_layout'] == 'Per camera':
            for slot in report['cameras']:
                camera = _image_directory(images, slot, setup)
                handles.callback(camera.close)
                locations[Path('images', slot)] = camera

        for prefix, directory in locations.items():
            for name in directory.names(folder / prefix):
                relative = prefix / name
                if re.fullmatch(r'[0-9a-f]{32}\.tmp', name):
                    temporary.append(relative.as_posix())
                elif prefix.parts and name.endswith('.tif'):
                    position, row = _read_frame_record(
                        directory,
                        relative,
                        report,
                        roles,
                    )
                    if position in records:
                        raise ProjectError(f'Duplicate frame position in {relative}.')
                    records[position] = row

    return records, sorted(temporary)


def _rebuild_index(run, folder, report, roles, *, setup=False):
    records, temporary = _scan_frames(run, folder, report, roles, setup)
    saved = dict.fromkeys(report['cameras'], 0)
    with _staged_output(
        run,
        Path('frames.csv'),
        'x',
        replace=True,
        encoding='utf-8',
        newline='',
    ) as index:
        writer = csv.DictWriter(index, fieldnames=_INDEX_FIELDS)
        writer.writeheader()
        for position in sorted(records):
            row = records[position]
            writer.writerow(row)
            saved[row['camera_slot']] += 1

    for slot, count in saved.items():
        report['cameras'][slot]['saved'] = count
    report['temporary_files'] = temporary


def _read_report(run, initial):
    try:
        source = run.open_input('run.yaml')
    except FileNotFoundError:
        return None

    with source:
        report = yaml.safe_load(source)

    for key in ('schema_version', 'run_id', 'image_layout'):
        if report[key] != initial[key]:
            raise ProjectError('The report does not match the run.')
    if report['cameras'].keys() != initial['cameras'].keys():
        raise ProjectError('The report does not match the frozen cameras.')

    return report


def recover_run(folder):
    """
    Reconcile a managed run after the controller has released ownership.

    Supply the allocated run directory. Return its final report or rebuild
    the index from published TIFF identities and record interruption.
    Staging files are listed in the report and left available to inspect.
    Invalid metadata and I/O errors propagate without rewriting any TIFF.
    """
    folder = Path(folder).absolute()
    if not re.fullmatch(r'run_[0-9a-f]{32}', folder.name):
        raise ProjectError('Select an OpenCapture run directory.')

    with (
        closing(_open_destination(folder.parent)) as parent,
        closing(parent.open_directory(folder.name)) as run,
    ):
        run.verify_path(folder)
        if os.name == 'posix':
            _verify_private_run(run.fileno())

        with run.open_input('experiment.yaml') as stream:
            created = os.fstat(stream.fileno()).st_mtime
            snapshot = yaml.safe_load(stream)
        if snapshot['schema_version'] != 1:
            raise ProjectError('Unsupported experiment snapshot.')

        created_at = datetime.fromtimestamp(created, timezone.utc).isoformat()
        initial = _initial_report(snapshot, folder.name, created_at)
        settings_changes({'imageLayout': initial['image_layout']})
        report = _read_report(run, initial)
        setup = report is None
        if setup:
            report = initial
        elif report['outcome'] in ('success', 'failed', 'aborted', 'interrupted'):
            return report
        elif report['outcome'] != 'in_progress':
            raise ProjectError('Unknown run outcome.')

        roles = snapshot['sequence']['frame_roles']
        _rebuild_index(run, folder, report, roles, setup=setup)
        report['outcome'] = 'interrupted'
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        run.verify_path(folder)
        _write_report(run, report)
        return report


class RunDataset:
    """
    Own the snapshot, report, TIFFs and index for a new capture run.

    Pass a validated CapturePlan, its trusted roots mapping, and the
    project's image_layout ('Per camera' or 'Single folder'). The folder
    attribute gives the new run directory. Initialization raises
    ProjectError if the selected destination or layout is invalid, or
    OSError if the directory or its initial contents cannot be created.
    One controller calls save_frame synchronously for this run and
    calls finish() to publish the outcome. Closing without a final
    outcome leaves the run available for recovery.
    """

    def __init__(self, plan, roots, image_layout='Per camera'):
        settings = settings_changes({'imageLayout': image_layout})
        image_layout = settings['imageLayout']
        self._per_camera = image_layout == 'Per camera'

        snapshot = plan.as_dict()
        self._roles = snapshot['sequence']['frame_roles']
        self._formats = {}
        for camera in snapshot['cameras']:
            self._formats[camera['alias']] = camera['pixel_format']

        selection = snapshot['destination'].copy()
        del snapshot['destination']['path']
        snapshot['destination']['image_layout'] = image_layout
        frozen = yaml.safe_dump(snapshot, encoding='utf-8', sort_keys=False)
        self.folder, self._run = _allocate_run(roots, selection, frozen)
        try:
            self._report = _initial_report(
                snapshot,
                self.folder.name,
                datetime.now(timezone.utc).isoformat(),
            )
            self._index_incomplete = False
            self._position = 0

            with closing(self._run.create_directory('images')) as images:
                if self._per_camera:
                    for slot in self._formats:
                        images.create_directory(slot).close()

            _write_index_row(self._run, _INDEX_FIELDS, mode='x')
            self._run.verify_path(self.folder)
            _write_report(self._run, self._report)
        except BaseException:
            self.close()
            raise

    def close(self):
        """
        Release the directory handle when the controller finishes writing.

        Saved files remain readable. Later save_frame calls raise ValueError.
        """
        self._run.close()

    def save_frame(
        self,
        pixels,
        *,
        camera_slot,
        acquisition_order,
        sample,
        exposure_role,
    ):
        """
        Publish a grayscale frame and append its identity to frames.csv.

        Supply a two-dimensional NumPy array of unsigned samples matching
        the assigned camera_slot. acquisition_order and known sample
        numbers start at one for each camera. Use a plan exposure_role,
        or None for an unresolved A/B exposure. Its sample may be None.

        Returns the published TIFF path. Invalid pixels or identities
        raise ValueError. Filename collisions raise FileExistsError.
        A changed run directory raises ProjectError. Encoder, publication
        and index I/O errors propagate to the caller.
        """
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

        name = _frame_name(
            self._roles,
            acquisition_order,
            sample,
            exposure_role,
        )
        relative = _frame_path(self._per_camera, camera_slot, name)
        row = (
            relative.as_posix(),
            camera_slot,
            acquisition_order,
            sample,
            exposure_role,
        )
        self._run.verify_path(self.folder)
        self._position += 1
        identity = {
            'run_id': self.folder.name,
            'position': self._position,
            'frame': dict(zip(_INDEX_FIELDS, row)),
        }

        try:
            _publish_tiff(self._run, relative, pixels, identity)
            self._report['cameras'][camera_slot]['saved'] += 1
            _write_index_row(self._run, row)
        except BaseException:
            self._index_incomplete = True
            raise

        return self.folder / relative

    def finish(
        self,
        outcome,
        *,
        started_at=None,
        first_device_state=None,
        last_device_state=None,
        stop_source=None,
        cause=None,
    ):
        """
        Publish and return the controller's final report, then close the run.

        Pass success, aborted or failed and any observed start time (ISO
        8601), device states, stop source and cause. If an index append
        failed, reconcile the published frames before writing the report.
        Storage errors propagate and leave finalization available for retry.
        """
        if outcome not in ('success', 'aborted', 'failed'):
            raise ValueError('Choose success, aborted or failed.')
        self._run.verify_path(self.folder)

        report = dict(
            self._report,
            outcome=outcome,
            started_at=started_at,
            first_device_state=first_device_state,
            last_device_state=last_device_state,
            stop_source=stop_source,
            cause=cause,
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        if self._index_incomplete:
            _rebuild_index(self._run, self.folder, report, self._roles)

        _write_report(self._run, report)
        self.close()
        return report
