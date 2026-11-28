"""
Write portable experiment run datasets from resolved CapturePlan objects.

DatasetWriter accepts camera images during acquisition. The controller
supplies lifecycle evidence at finish. read_run_report reads a committed
status. recover_run reconciles a stopped writer's published images and index.
"""

import csv
import hashlib
import io
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from concurrent.futures import Future
from copy import deepcopy
from datetime import UTC
from datetime import datetime
from pathlib import Path
from queue import Queue

import imageio.v3 as iio
import numpy as np
import yaml
from filelock import FileLock
from PIL import Image

from .project_folders import capture_destination
from .sequence import plan_sequence
from .store import OutputCollision
from .store import allocate_run_directory
from .store import atomic_output
from .store import contained_path
from .store import recover_output
from .validation import CAMERA_SLOTS


FRAME_FIELDS = (
    'camera',
    'serial',
    'path',
    'acquisition_order',
    'sample',
    'exposure',
    'pairing',
    'pairing_evidence',
    'pixel_format',
    'device_frame_id',
    'device_timestamp_ticks',
    'host_timestamp_ns',
)

_MAX_EVIDENCE_CHARS = 131_072
_RUN_COMMENT = '# OpenCapture run '

_FRAME_READ_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    RuntimeError,
    TypeError,
    SyntaxError,
    Image.DecompressionBombError,
    Image.DecompressionBombWarning,
)


class DatasetWriteError(OSError):
    """
    Report the first failed frame operation with its underlying cause.
    """


class _ForeignReceipt(ValueError):
    """
    Identify a TIFF carrying another run's receipt during reconciliation.
    """


def _now():
    return datetime.now(UTC).isoformat()


def _csv_line(values):
    line = io.StringIO(newline='')
    csv.writer(line).writerow(values)
    return line.getvalue().encode('utf-8')


def _write_yaml(path, document, directory_identity, *, replace=True, previous=None):
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    if path.name == 'experiment.yaml':
        text = f'{_RUN_COMMENT}{path.parent.name}\n{text}'

    encoded = text.encode('utf-8')
    digest = hashlib.sha256(encoded).hexdigest()

    prefix = '.write-'
    checkpoint = document.get('outcome') == 'in_progress' and bool(document.get('disputed_claims'))
    if path.name == 'experiment.yaml':
        prefix = f'.write-experiment-{digest}-'
    elif document.get('experiment') is None and document.get('outcome') == 'interrupted':
        prefix = '.write-allocation-'
    elif checkpoint:
        prefix = f'.write-disputes-{digest}-'

    with atomic_output(
        path,
        replace=replace,
        prefix=prefix,
        directory_identity=directory_identity,
        retain_on_error=checkpoint,
        previous=previous,
    ) as output:
        identity = os.fstat(output.fileno())
        output.write(encoded)

    return digest, identity


def _check_snapshot(folder, report, *, allow_damaged=False):
    """
    Verify the frozen bytes and check the report's run identity.

    Return False when TIFF receipts must establish run identity. During
    recovery, allow_damaged records an absent or damaged snapshot in
    the report's causes. A conflicting marker always raises OSError.
    """
    path = contained_path(folder, 'experiment.yaml')
    try:
        snapshot = path.open('rb')
    except FileNotFoundError:
        if not allow_damaged:
            raise
        message = 'The frozen experiment snapshot is missing.'
        if report.get('experiment') is not None and message not in report['causes']:
            report['causes'].append(message)
        return folder.name == report['run_id']

    with snapshot:
        identity = os.fstat(snapshot.fileno())
        marker = snapshot.readline(128)
        snapshot.seek(0)
        digest = hashlib.file_digest(snapshot, 'sha256').hexdigest()

    _check_file_version(path, identity)

    bound = folder.name == report['run_id']
    if marker.startswith(_RUN_COMMENT.encode('ascii')):
        if marker != f"{_RUN_COMMENT}{report['run_id']}\n".encode('utf-8'):
            raise OSError('The run report belongs to another experiment snapshot.')
        bound = True

    expected = report.get('experiment_sha256')
    if expected is not None and digest != expected:
        message = 'The frozen experiment snapshot changed.'
        if not allow_damaged:
            raise OSError(message)
        if message not in report['causes']:
            report['causes'].append(message)

    return bound


def _run_lock(folder):
    path = contained_path(folder, '.writer.lock')
    return FileLock(
        path,
        timeout=0,
        thread_local=False,
        preserve_lock_file=True,
    )


def _check_file_version(path, original):
    current = path.lstat()
    if (
        not os.path.samestat(original, current)
        or original.st_size != current.st_size
        or original.st_mtime_ns != current.st_mtime_ns
    ):
        raise OSError(f'{path.name} changed during verification.')


def _check_frame_paths(folder, versions):
    for relative, version in versions.items():
        path = contained_path(folder, relative)
        _check_file_version(path, version)


def read_run_report(folder):
    """
    Read the committed run.yaml without modifying the dataset.

    Pass a host-selected run directory. During guarded replacement,
    BlockingIOError means a reader must retry before acting on the
    outcome. A successful outcome requires a readable snapshot and
    indexed images. Use recover_run after an interrupted publication.
    """
    folder = Path(folder).resolve(strict=True)
    path = contained_path(folder, 'run.yaml')
    with path.open('rb') as source:
        version = os.fstat(source.fileno())
        contents = source.read()

    # The POSIX exchange journal exists before a proposal becomes
    # visible and remains until verification or rollback is complete.
    try:
        (folder / '.previous-run.yaml').lstat()
    except FileNotFoundError:
        pass
    else:
        raise BlockingIOError('Run report publication is pending.')

    report = yaml.safe_load(contents)
    if report['outcome'] == 'success':
        _check_success_index(folder, report)
    elif not _check_snapshot(folder, report, allow_damaged=True):
        raise DatasetWriteError('Use recover_run to identify this archived report.')

    _check_file_version(path, version)
    return report


def _image_path(layout, camera, name):
    if layout == 'Single folder':
        return f'images/{camera}_{name}'
    return f'images/{camera}/{name}'


def _frame_path(layout, row):
    order = row['acquisition_order']
    sample = row['sample']
    if row['pairing'] == 'verified':
        role = row['exposure'].lower()
        name = f'pair_{sample:06d}_{role}.tif'
    elif row['pairing'] == 'unpaired':
        name = f'unpaired_{order:06d}.tif'
    else:
        number = order if sample is None else sample
        name = f'frame_{number:06d}.tif'

    return _image_path(layout, row['camera'], name)


def _collision_row(layout, row, attempt=0):
    if type(attempt) is not int or attempt < 0:
        raise ValueError('Invalid collision filename suffix.')

    suffix = f'_{attempt}' if attempt else ''
    order = row['acquisition_order']
    pairing = row['pairing']
    if pairing == 'verified':
        pairing = 'unpaired'
        filename = f'unpaired_{order:06d}{suffix}.tif'
    else:
        filename = f'received_{order:06d}{suffix}.tif'

    return {
        **row,
        'path': _image_path(layout, row['camera'], filename),
        'sample': None,
        'exposure': None,
        'pairing': pairing,
    }


def _frame_row(camera, order, sample, exposure, verified, report):
    if type(verified) is not bool:
        raise ValueError('Verified must be a boolean.')

    planned_sample = type(sample) is int and 1 <= sample <= report['samples']
    if report['mode'] == 'double_exposure_ab':
        if verified and planned_sample and exposure in ('A', 'B'):
            pairing = 'verified'
        else:
            pairing = 'unpaired'
            sample = None
            exposure = None
    else:
        if sample is not None and not planned_sample:
            raise ValueError('Sample must be a one-based number in the plan.')
        if verified or exposure is not None:
            raise ValueError('A/B evidence requires double exposure mode.')
        pairing = 'not_applicable'

    record = report['cameras'][camera]
    row = {
        'camera': camera,
        'serial': record['serial'],
        'acquisition_order': order,
        'sample': sample,
        'exposure': exposure,
        'pairing': pairing,
        'pixel_format': record['pixel_format'],
    }
    row['path'] = _frame_path(report['image_layout'], row)
    return row


def _record_dispute(report, original):
    report.setdefault('disputed_claims', {})[original['path']] = {
        'camera': original['camera'],
        'sample': original['sample'],
        'exposure': original['exposure'],
    }


def _check_pixels(pixels, pixel_format):
    if not isinstance(pixels, np.ndarray) or pixels.ndim != 2 or not pixels.size:
        raise ValueError('Supply a nonempty, two-dimensional NumPy array.')

    limit = Image.MAX_IMAGE_PIXELS
    if limit is not None and pixels.size > limit:
        raise ValueError('The image exceeds the configured Pillow pixel limit.')

    bits = int(pixel_format.removeprefix('Mono'))
    itemsize = 1 if bits == 8 else 2
    if pixels.dtype.kind != 'u' or pixels.dtype.itemsize != itemsize:
        raise ValueError('The array does not match the planned monochrome format.')
    if bits in (10, 12) and pixels.max() >= 2**bits:
        raise ValueError(f'A sample exceeds the {pixel_format} range.')


def _check_observations(row):
    evidence = row['pairing_evidence']
    if evidence is not None:
        if not isinstance(evidence, str):
            raise ValueError('Pairing evidence must be text.')
        limit = min(_MAX_EVIDENCE_CHARS, csv.field_size_limit())
        if len(evidence) > limit:
            raise ValueError('Pairing evidence exceeds the CSV field size limit.')
        evidence.encode('utf-8')

    for key in ('host_timestamp_ns', 'device_frame_id', 'device_timestamp_ticks'):
        value = row[key]
        if value is None and key != 'host_timestamp_ns':
            continue
        if type(value) is not int or value < 0:
            raise ValueError(f'{key} must be a nonnegative integer.')


def _initial_report(plan, run_id, layout, created_at):
    camera_plans = plan['cameras'] if plan is not None else ()
    cameras = {}
    for camera in camera_plans:
        alias = camera['alias']
        if alias not in CAMERA_SLOTS or alias in cameras:
            raise ValueError('Expected unique camera slots from the plan.')
        cameras[alias] = {
            'serial': camera['serial'],
            'pixel_format': camera['pixel_format'],
            'exposure_us': camera['exposure_us'],
            'expected': camera['expected_frames'],
            'received': 0,
            'saved': 0,
            'unpaired': 0,
            'event_support': None,
            'events': {},
        }

    timing = {}
    if plan is not None:
        timing = {
            key: value for key, value in plan['sequence'].items() if key.startswith('programmed_')
        }

    return {
        'schema_version': 4,
        'run_id': run_id,
        'image_layout': layout,
        'experiment': 'experiment.yaml' if plan is not None else None,
        'frames': 'frames.csv',
        'mode': plan['capture']['mode'] if plan is not None else None,
        'samples': plan['capture']['samples'] if plan is not None else None,
        'opensync_device': plan['opensync']['device'] if plan is not None else None,
        'programmed_timing': timing,
        'host': {'name': socket.gethostname(), 'platform': sys.platform} if created_at else None,
        'cameras': cameras,
        'path_collisions': {},
        'disputed_claims': {},
        'received_exact': False,
        'created_at': created_at,
        'started_at': None,
        'finished_at': None,
        'first_device_state': None,
        'last_device_state': None,
        'outcome': 'in_progress',
        'causes': [],
    }


class DatasetWriter:
    """
    Own one new run directory, a bounded frame queue and its writer thread.

    Supply a resolved plan, the host's trusted roots and the project's
    image_layout. Submit monochrome NumPy arrays and call finish even after an error.
    The run folder and initial report exist when construction returns.
    """

    def __init__(self, plan, roots, *, image_layout='Per camera', queue_size=8):
        if type(queue_size) is not int or queue_size < 1:
            raise ValueError('Queue size must be a positive integer.')
        if image_layout not in ('Per camera', 'Single folder'):
            raise ValueError('Unknown project image layout.')

        snapshot = plan.as_dict()
        if not snapshot['capture']['save_tiffs']:
            raise ValueError('TIFF saving is disabled in this plan.')

        destination = snapshot['destination']
        planned = Path(destination.pop('path'))
        parent_identity = planned.lstat()
        selected = capture_destination(
            roots,
            destination['root'],
            destination['folder'],
        )
        if selected.parts != planned.parts:
            raise ValueError('The validated capture destination changed.')

        # The project supplies the layout separately from the resolved plan.
        destination['image_layout'] = image_layout

        # The extra slot lets finish signal even a full image queue.
        self._capacity = queue_size
        self._queue = Queue(maxsize=queue_size + 1)
        self._lock = threading.Lock()
        self._state = 'open'
        self._errors = {}
        self._claimed_roles = set()
        self._checkpoint_lock = threading.Lock()
        self._checkpoints_closed = False
        self._checkpointed_receipts = None
        self._index_failed = False
        self._published = {}
        self._index_digest = hashlib.sha256(_csv_line(FRAME_FIELDS))

        self.folder = allocate_run_directory(selected, parent_identity)
        self._directory_identity = self.folder.stat()
        self._ownership = _run_lock(self.folder)
        self._ownership.acquire()
        try:
            # Recovery can acquire the lock between mkdir and our acquire.
            if any(entry.name != '.writer.lock' for entry in self.folder.iterdir()):
                raise FileExistsError('The allocated run directory is already in use.')

            self._report = _initial_report(
                snapshot,
                self.folder.name,
                image_layout,
                created_at=_now(),
            )
            snapshot_digest, _ = _write_yaml(
                self.folder / 'experiment.yaml',
                snapshot,
                self._directory_identity,
                replace=False,
            )
            self._report['experiment_sha256'] = snapshot_digest

            index_path = self.folder / 'frames.csv'
            header = _csv_line(FRAME_FIELDS)
            with atomic_output(
                index_path,
                replace=False,
                directory_identity=self._directory_identity,
            ) as index:
                index.write(header)
                self._index_identity = os.fstat(index.fileno())

            # Exercise the volume's guarded replacement before capture can arm.
            # If unsupported, the empty index and snapshot remain recoverable.
            with atomic_output(
                index_path,
                directory_identity=self._directory_identity,
                previous=(self._index_digest.hexdigest(), self._index_identity),
            ) as index:
                index.write(header)
                self._index_identity = os.fstat(index.fileno())

            images = self.folder / 'images'
            images.mkdir()
            self._image_directories = {images: images.stat()}
            if image_layout == 'Per camera':
                for alias in self._report['cameras']:
                    directory = images / alias
                    directory.mkdir()
                    self._image_directories[directory] = directory.stat()

            self._report_version = _write_yaml(
                self.folder / 'run.yaml',
                self._report,
                self._directory_identity,
                replace=False,
            )
            self._thread = threading.Thread(target=self._drain, name=self.folder.name)
            self._thread.start()
        except BaseException as error:
            self._ownership.release()
            if isinstance(error, OutputCollision):
                error.discard_staged()
            raise

    def check(self):
        """
        Raise DatasetWriteError for a rejected frame, storage fault or collision.
        """
        with self._lock:
            error = self._errors.get('write') or self._errors.get('frame')
            if error is None:
                error = self._errors.get('index') or next(iter(self._errors.values()), None)
            if error is not None:
                raise DatasetWriteError(str(error)) from error

    def submit(
        self,
        camera,
        image,
        *,
        sample=None,
        exposure=None,
        verified=False,
        pairing_evidence=None,
        device_frame_id=None,
        device_timestamp_ticks=None,
        host_timestamp_ns=None,
    ):
        """
        Queue a private copy of a two-dimensional unsigned camera array.

        Camera is a plan alias. Counters and host Unix nanoseconds are
        nonnegative integers. A/B roles require explicit verification.
        Optional pairing_evidence records the acquisition evidence as text.
        A rejected frame or full queue raises DatasetWriteError. Poll check()
        for asynchronous errors. Other cameras can continue to drain.
        """
        duplicate = False
        try:
            with self._lock:
                if self._state != 'open':
                    raise RuntimeError('The dataset writer is closed.')

                try:
                    cameras = self._report['cameras']
                    if camera not in cameras:
                        raise ValueError(f'Unknown dataset camera: {camera!r}.')
                    counts = cameras[camera]
                    counts['received'] += 1
                    order = counts['received']

                    row = _frame_row(camera, order, sample, exposure, verified, self._report)
                    if row['pairing'] == 'verified':
                        duplicate = row['path'] in self._claimed_roles
                        if duplicate:
                            _record_dispute(self._report, row)
                        self._claimed_roles.add(row['path'])

                    if host_timestamp_ns is None:
                        host_timestamp_ns = time.time_ns()
                    row.update(
                        pairing_evidence=pairing_evidence,
                        device_frame_id=device_frame_id,
                        device_timestamp_ticks=device_timestamp_ticks,
                        host_timestamp_ns=host_timestamp_ns,
                    )
                    _check_observations(row)

                    if self._queue.qsize() >= self._capacity:
                        raise BufferError('The dataset writer queue is full.')
                    pixels = Future()
                    self._queue.put_nowait((row, pixels, duplicate))
                except Exception as error:
                    kind = 'overflow' if isinstance(error, BufferError) else 'frame'
                    self._errors.setdefault(kind, error)
                    raise DatasetWriteError(str(error)) from error

            # Reserve receipt order and capacity before touching adapter RAM.
            # A mapped array can block on storage during validation or copying.
            try:
                _check_pixels(image, row['pixel_format'])
                owned = image.copy()
            except BaseException as error:
                with self._lock:
                    self._errors.setdefault('frame', error)
                pixels.set_result(None)
                if isinstance(error, Exception):
                    raise DatasetWriteError(str(error)) from error
                raise

            pixels.set_result(owned)
        finally:
            # Persist a repeated claim even if its metadata or pixels were rejected.
            if duplicate:
                self._checkpoint_disputes()

    def _drain(self):
        while (frame := self._queue.get()) is not None:
            row, pixels, duplicate = frame
            image = pixels.result()
            if image is None:
                continue

            try:
                self._save(row, image, duplicate=duplicate)
            except Exception as error:
                # Reconcile even when storage lost the publication acknowledgement.
                self._index_failed = True
                with self._lock:
                    self._errors.setdefault('write', error)

        # finish() waits on this thread, including any outstanding receipt checkpoint.
        self._checkpoint_disputes(final=True)

    def _publish(self, row, image, *, claim=None):
        self._check_directory()
        relative = Path(row['path'])
        parent = contained_path(self.folder, relative.parent)
        path = parent / relative.name
        description = {'run_id': self.folder.name, 'frame': row}
        if claim is not None:
            description['collision'] = claim

        with atomic_output(
            path,
            replace=False,
            prefix='.frame-',
            directory_identity=self._image_directories[parent],
        ) as output:
            identity = os.fstat(output.fileno())
            iio.imwrite(
                output,
                image,
                plugin='pillow',
                extension='.tif',
                format='TIFF',
                compression='raw',
                tiffinfo={270: json.dumps(description)},
            )

        self._published[row['path']] = identity

    def _checkpoint_disputes(self, *, final=False):
        # Only checkpoint writers serialize on storage. finish() can still time out.
        with self._checkpoint_lock:
            if self._checkpoints_closed:
                return
            self._checkpoints_closed = final

            with self._lock:
                if not self._report['disputed_claims']:
                    return

                disputes = self._report['disputed_claims'].copy()
                received = {
                    alias: camera['received'] for alias, camera in self._report['cameras'].items()
                }
                receipts = (len(disputes), received)
                if receipts == self._checkpointed_receipts:
                    return

            try:
                path = contained_path(self.folder, 'run.yaml')
                checkpoint = yaml.safe_load(path.read_text(encoding='utf-8'))
                same_run = checkpoint['run_id'] == self._report['run_id']
                if not same_run or checkpoint['outcome'] != 'in_progress':
                    raise ValueError('The active run report changed.')

                checkpoint['disputed_claims'] = disputes
                for alias, count in received.items():
                    checkpoint['cameras'][alias]['received'] = count

                self._report_version = _write_yaml(
                    path,
                    checkpoint,
                    self._directory_identity,
                    previous=self._report_version,
                )
                self._checkpointed_receipts = receipts
            except Exception as error:
                with self._lock:
                    self._errors.setdefault('checkpoint', error)

    def _save_collision(self, original, image, collision=None):
        layout = self._report['image_layout']
        occupied = original['path']
        with self._lock:
            if 'collision' not in self._errors:
                if collision is None:
                    error = FileExistsError(f'A frame already claimed {occupied}.')
                else:
                    error = FileExistsError(f'A file already occupies {occupied}.')
                    error.__cause__ = collision.__cause__
                self._errors['collision'] = error

            _record_dispute(self._report, original)

        self._checkpoint_disputes()

        claim = {'sample': original['sample'], 'exposure': original['exposure']}
        attempt = 0
        while True:
            row = _collision_row(layout, original, attempt)
            if os.path.lexists(self.folder / row['path']):
                attempt += 1
                continue

            try:
                self._publish(row, image, claim={**claim, 'attempt': attempt})
                break
            except OutputCollision as alternate:
                if collision is None:
                    # Keep a flushed copy until another filename publishes.
                    collision = alternate
                else:
                    alternate.discard_staged()
                attempt += 1

        self._report['path_collisions'][row['path']] = occupied
        if collision is not None:
            collision.discard_staged()
        return row

    def _save(self, row, image, *, duplicate):
        if duplicate:
            row = self._save_collision(row, image)
        else:
            try:
                self._publish(row, image)
            except OutputCollision as collision:
                row = self._save_collision(row, image, collision)

        counts = self._report['cameras'][row['camera']]
        counts['saved'] += 1
        counts['unpaired'] += int(row['pairing'] == 'unpaired')
        if self._index_failed:
            return

        try:
            self._append_index(row)
        except Exception as error:
            # The published TIFF carries the full row for reconstruction.
            self._index_failed = True
            with self._lock:
                self._errors.setdefault('index', error)

    def _append_index(self, row):
        line = _csv_line(row[key] for key in FRAME_FIELDS)
        path = contained_path(self.folder, 'frames.csv')
        with path.open('r+b') as index:
            if not os.path.samestat(self._index_identity, os.fstat(index.fileno())):
                raise OSError('The run frame index changed before append.')

            index.seek(0, os.SEEK_END)
            index.write(line)
            index.flush()
            os.fsync(index.fileno())

        self._index_digest.update(line)

    def _check_directory(self):
        if not os.path.samestat(self._directory_identity, self.folder.stat()):
            raise OSError('The run directory changed before publication.')

    def _check_index(self):
        current = (self.folder / 'frames.csv').lstat()
        if not os.path.samestat(self._index_identity, current):
            raise OSError('The run frame index changed before finalization.')

    def _check_image_directories(self):
        for directory, identity in self._image_directories.items():
            if not os.path.samestat(identity, directory.lstat()):
                raise OSError('The image directory changed before finalization.')

    def _verify_outputs(self, report):
        if self._index_failed:
            # Reconstruction will decode every available frame.
            return

        try:
            receipts = hashlib.sha256(_csv_line(FRAME_FIELDS))
            for relative, identity in self._published.items():
                path = contained_path(self.folder, relative)
                original = path.lstat()
                if not os.path.samestat(identity, original):
                    raise OSError(f'The published TIFF changed: {relative}.')

                row, _ = _read_frame(path, self.folder, report, staged=False)
                receipts.update(_csv_line(row[key] for key in FRAME_FIELDS))
                self._published[relative] = original

            with (self.folder / 'frames.csv').open('rb') as index:
                index_version = os.fstat(index.fileno())
                digest = hashlib.file_digest(index, 'sha256').digest()
            if digest != self._index_digest.digest() or digest != receipts.digest():
                raise OSError('The frame index differs from the published TIFF receipts.')

            # Earlier frames can move while later images are being decoded.
            _check_frame_paths(self.folder, self._published)
            return index_version
        except _FRAME_READ_ERRORS as error:
            self._errors.setdefault('index', error)
            self._index_failed = True

    def finish(
        self,
        outcome,
        *,
        started_at=None,
        first_device_state=None,
        last_device_state=None,
        cause=None,
        camera_events=None,
        timeout=30,
    ):
        """
        Drain accepted frames, freeze the controller evidence and publish run.yaml.

        Request success, failed or aborted. Per-camera event records may
        specify event_support (true, false or null) and events (counts by
        name). A positive overtrigger count invalidates success. Supply a
        cause for other acquisition faults. A storage failure raises after
        reporting when possible. A report write failure requires recovery.
        If draining exceeds timeout seconds, retry finish after the writer
        can progress. The first drain request retains its controller evidence
        and a timeout disqualifies success.
        """
        if outcome not in ('success', 'failed', 'aborted'):
            raise ValueError('Unknown final run outcome.')
        if type(timeout) not in (int, float) or not 0 <= timeout <= threading.TIMEOUT_MAX:
            raise ValueError('Supply a finite, nonnegative drain timeout in seconds.')

        evidence = {}
        for alias, record in (camera_events or {}).items():
            if alias not in self._report['cameras']:
                raise ValueError('Event camera is outside the plan.')
            support = record.get('event_support')
            events = dict(record.get('events', {}))
            if support is not None and type(support) is not bool:
                raise ValueError('Event support must be a boolean or null.')
            if any(type(count) is not int or count < 0 for count in events.values()):
                raise ValueError('Event counts must be nonnegative integers.')
            evidence[alias] = {'event_support': support, 'events': events}

        with self._lock:
            if self._state == 'closed':
                raise RuntimeError('The dataset writer is closed.')
            if self._state == 'open':
                self._requested_outcome = outcome
                self._report.update(
                    started_at=started_at,
                    first_device_state=first_device_state,
                    last_device_state=last_device_state,
                )
                if cause:
                    self._report['causes'].append(cause)
                for alias, record in evidence.items():
                    self._report['cameras'][alias].update(record)

                self._state = 'draining'
                self._queue.put_nowait(None)

        self._thread.join(timeout)
        with self._lock:
            if self._thread.is_alive():
                error = TimeoutError('Timed out draining the dataset writer.')
                self._errors.setdefault('timeout', error)
                raise error
            if self._state == 'closed':
                raise RuntimeError('The dataset writer is closed.')
            self._state = 'closed'

        try:
            self._check_directory()
            self._check_index()
            self._check_image_directories()

            report = self._report
            index_version = self._verify_outputs(report)
            try:
                _check_snapshot(self.folder, report)
            except (OSError, ValueError) as error:
                self._errors.setdefault('snapshot', error)

            if index_version is not None:
                try:
                    _check_file_version(self.folder / 'frames.csv', index_version)
                except OSError as error:
                    self._errors.setdefault('index', error)
                    self._index_failed = True

            if self._index_failed:
                self._index_identity = _rebuild_index(
                    self.folder,
                    report,
                    self._directory_identity,
                    index_identity=self._index_identity,
                )

            causes = report['causes']
            causes.extend(str(error) for error in self._errors.values())
            if report['disputed_claims'] and not causes:
                causes.append('The run contains disputed frame identities.')

            for alias, camera in report['cameras'].items():
                complete = camera['received'] == camera['saved'] == camera['expected']
                if not complete:
                    causes.append(f'{alias} frame counts differ from the plan.')
                if camera['unpaired']:
                    causes.append(f'{alias} has an unresolved A/B role.')
                if camera['events'].get('overtrigger', 0):
                    causes.append(f'{alias} reported overtrigger.')

            outcome = self._requested_outcome
            start_confirmed = report['started_at'] and report['last_device_state'] == 'IDLE'
            if outcome == 'success' and not start_confirmed:
                causes.append('Successful capture requires start evidence and terminal IDLE.')

            report.update(
                outcome='failed' if outcome == 'success' and causes else outcome,
                received_exact=True,
                finished_at=_now(),
            )
            self._check_image_directories()
            self._check_index()
            if report['outcome'] == 'success':
                _check_frame_paths(self.folder, self._published)
                _check_file_version(self.folder / 'frames.csv', index_version)

            _write_yaml(
                self.folder / 'run.yaml',
                report,
                self._directory_identity,
                previous=self._report_version,
            )

            self.check()
            return report
        finally:
            self._ownership.release()


def _frame_receipt(tags, path, folder, report, *, staged):
    if tags.get('Compression') != 1 or tags.get('PhotometricInterpretation') != 1:
        raise ValueError('Expected an uncompressed grayscale TIFF.')
    limit = Image.MAX_IMAGE_PIXELS
    if limit is not None and tags['ImageWidth'] * tags['ImageLength'] > limit:
        raise ValueError('The image exceeds the configured Pillow pixel limit.')

    envelope = json.loads(tags['ImageDescription'])
    if envelope['run_id'] != report['run_id']:
        raise _ForeignReceipt('Frame belongs to a different run.')

    row = envelope['frame']
    if set(row) != set(FRAME_FIELDS):
        raise ValueError('Incomplete frame metadata.')
    order = row['acquisition_order']
    if type(order) is not int or order < 1:
        raise ValueError('Invalid frame order.')
    _check_observations(row)

    claim = envelope.get('collision', row)
    expected = _frame_row(
        row['camera'],
        order,
        claim['sample'],
        claim['exposure'],
        claim['exposure'] is not None,
        report,
    )

    occupied = None
    if 'collision' in envelope:
        identity = (claim['sample'], claim['exposure'])
        if identity != (expected['sample'], expected['exposure']):
            raise ValueError('Invalid identity for the occupied path.')

        occupied = expected
        expected = _collision_row(report['image_layout'], expected, claim.get('attempt', 0))

    if any(row[key] != value for key, value in expected.items()):
        raise ValueError('Inconsistent camera or frame identity.')

    relative = path.relative_to(folder)
    intended = Path(row['path'])
    different_name = not staged and relative.as_posix() != row['path']
    if relative.parent != intended.parent or different_name:
        raise ValueError('The frame path differs from its metadata.')

    pixel_format = row['pixel_format']
    expected_bits = 8 if pixel_format == 'Mono8' else 16
    if tags.get('BitsPerSample') != expected_bits:
        raise ValueError('The TIFF bit depth differs from the plan.')

    return row, occupied


def _read_frame(path, folder, report, *, staged):
    identity = path.lstat()
    if not stat.S_ISREG(identity.st_mode):
        raise ValueError('Expected a regular TIFF file.')

    with path.open('rb') as source:
        if not os.path.samestat(identity, os.fstat(source.fileno())):
            raise OSError(f'The TIFF changed before verification: {path.name}.')

        # Pillow closes its metadata stream. Both reads share the open TIFF.
        with open(source.fileno(), 'rb', closefd=False) as metadata:
            tags = iio.immeta(metadata, plugin='pillow')
        row, occupied = _frame_receipt(tags, path, folder, report, staged=staged)

        source.seek(0)
        pixels = iio.imread(source, plugin='pillow')
        _check_pixels(pixels, row['pixel_format'])

    _check_file_version(path, identity)
    return row, occupied


def _staged_dispute(path, row, occupied):
    if occupied is not None:
        return occupied

    # On POSIX a crash can leave a hard link to the published TIFF.
    # Only a different file occupying the intended path challenges its role.
    intended = path.with_name(Path(row['path']).name)
    try:
        occupant = intended.lstat()
    except FileNotFoundError:
        return None

    staged = path.stat()
    if os.path.samestat(staged, occupant):
        return None
    if not stat.S_ISREG(occupant.st_mode) or staged.st_size != occupant.st_size:
        return row

    # A portable copy can split the two hard links. Compare the complete
    # TIFF, including its embedded run, receipt, and original samples.
    with path.open('rb') as source, intended.open('rb') as published:
        staged_digest = hashlib.file_digest(source, 'sha256').digest()
        published_digest = hashlib.file_digest(published, 'sha256').digest()

    return None if staged_digest == published_digest else row


def _recover_checkpoint(path, report):
    contents = path.read_bytes()
    digest = hashlib.sha256(contents).hexdigest()
    if not path.name.startswith(f'.write-disputes-{digest}-'):
        raise ValueError('Incomplete dispute checkpoint.')

    checkpoint = yaml.safe_load(contents)
    if checkpoint['run_id'] != report['run_id'] or checkpoint['outcome'] != 'in_progress':
        raise ValueError('The dispute checkpoint belongs to a different run.')

    for claimed_path, claim in checkpoint['disputed_claims'].items():
        row = _frame_row(
            claim['camera'],
            1,
            claim['sample'],
            claim['exposure'],
            claim['exposure'] is not None,
            report,
        )
        # Single images with an unknown sample use their receipt number in the path.
        if row['pairing'] == 'verified' and row['path'] != claimed_path:
            raise ValueError('Inconsistent disputed A/B path.')
        report.setdefault('disputed_claims', {})[claimed_path] = claim

    for alias, camera in report['cameras'].items():
        count = checkpoint['cameras'][alias]['received']
        if type(count) is not int or count < 0:
            raise ValueError('Invalid receipt count in dispute checkpoint.')
        camera['received'] = max(camera['received'], count)


def _scan_run_images(folder, report, *, bound_to_run):
    cameras = report['cameras']
    if not cameras or not cameras.keys() <= set(CAMERA_SLOTS):
        raise ValueError('Unknown run camera aliases.')

    images = folder / 'images'
    directories = [images]
    if report['image_layout'] == 'Per camera':
        directories = [images / alias for alias in cameras]
    elif report['image_layout'] != 'Single folder':
        raise ValueError('Unknown run image layout.')

    by_order = {}
    issues = []
    collisions = {}
    temporary_files = []
    staged_frames = {}
    staged_claims = {}
    for entry in folder.iterdir():
        if entry.name.startswith('.write-'):
            temporary_files.append(entry.name)
        if entry.name.startswith('.write-disputes-'):
            try:
                _recover_checkpoint(contained_path(folder, entry.name), report)
            except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
                issues.append(f'{entry.name}: {error}')

    for directory in directories:
        try:
            directory = contained_path(folder, directory.relative_to(folder))
            if report['schema_version'] < 3 and not directory.exists():
                continue
            entries = list(directory.iterdir())
        except (OSError, ValueError) as error:
            issues.append(f'{directory.relative_to(folder).as_posix()}: {error}')
            continue

        for path in entries:
            relative = path.relative_to(folder).as_posix()
            staged = path.name.startswith('.frame-')
            if staged:
                temporary_files.append(relative)
            elif path.suffix != '.tif':
                continue

            try:
                path = contained_path(directory, path.name)
                row, occupied = _read_frame(path, folder, report, staged=staged)
                if staged:
                    staged_frames[relative] = row
                    if row['pairing'] == 'verified':
                        prior = staged_claims.setdefault(row['path'], row['acquisition_order'])
                        if prior != row['acquisition_order']:
                            _record_dispute(report, row)

                    camera = cameras[row['camera']]
                    camera['received'] = max(camera['received'], row['acquisition_order'])
                    dispute = _staged_dispute(path, row, occupied)
                    if dispute is not None:
                        _record_dispute(report, dispute)
                    continue

                line = _csv_line(row[key] for key in FRAME_FIELDS)
            except _FRAME_READ_ERRORS as error:
                if not bound_to_run and isinstance(error, _ForeignReceipt):
                    message = 'Conflicting TIFF run identity in this renamed legacy run.'
                    raise DatasetWriteError(message) from error
                issues.append(f'{relative}: {error}')
                continue

            if occupied is not None:
                collisions[relative] = occupied['path']
                _record_dispute(report, occupied)

            key = (row['camera'], row['acquisition_order'])
            by_order.setdefault(key, []).append((relative, row['pairing'], line))

    report['temporary_files'] = sorted(temporary_files)
    report['staged_frames'] = staged_frames
    if report['schema_version'] >= 2:
        report['path_collisions'] = collisions

    return by_order, issues


def _rebuild_index(folder, report, directory_identity, *, index_identity=None):
    index_path = contained_path(folder, 'frames.csv')
    bound_to_run = True
    if index_identity is None:
        bound_to_run = _check_snapshot(folder, report, allow_damaged=True)
        recover_output(index_path, directory_identity)

    # An append can leave a partial row. Bind the repair to the bytes
    # present before scanning the images, including that partial row.
    try:
        with index_path.open('rb') as index:
            current = os.fstat(index.fileno())
            if index_identity is not None and not os.path.samestat(index_identity, current):
                raise OSError('The active frames.csv changed before reconstruction.')
            previous = hashlib.file_digest(index, 'sha256').hexdigest(), current
    except FileNotFoundError:
        if index_identity is not None:
            raise
        previous = None

    by_order, issues = _scan_run_images(folder, report, bound_to_run=bound_to_run)
    if not bound_to_run and not (by_order or report['staged_frames']):
        message = 'No TIFF receipt identifies the report in this renamed legacy run.'
        raise DatasetWriteError(message)

    cameras = report['cameras']
    for camera in cameras.values():
        camera.update(saved=0, unpaired=0)

    lines = [_csv_line(FRAME_FIELDS)]
    for (alias, order), entries in sorted(by_order.items()):
        camera = cameras[alias]
        camera['received'] = max(camera['received'], order)
        if len(entries) > 1:
            conflict = f'Duplicate acquisition order {order} for {alias}.'
            for relative, _, _ in entries:
                issues.append(f'{relative}: {conflict}')
            continue

        _, pairing, line = entries[0]
        lines.append(line)
        camera['saved'] += 1
        camera['unpaired'] += int(pairing == 'unpaired')

    report['index_issues'] = sorted(issues)
    if previous is not None:
        with index_path.open('rb') as index:
            identity = os.fstat(index.fileno())
            if not os.path.samestat(previous[1], identity):
                raise OSError('The active frames.csv changed before reconstruction.')

            matches = all(index.read(len(line)) == line for line in lines)
            if matches and not index.read(1):
                return identity

    with atomic_output(
        index_path,
        directory_identity=directory_identity,
        replace=previous is not None,
        previous=previous,
        retain_previous=True,
    ) as index:
        index.writelines(lines)
        identity = os.fstat(index.fileno())

    return identity


def _staged_snapshot(folder):
    names = {
        entry.name for entry in folder.iterdir() if not entry.name.startswith('.write-allocation-')
    }
    candidates = {
        name
        for name in names
        if name.startswith('.write-') and not name.startswith('.write-restore-')
    }
    allocated = re.fullmatch(r'run-(?:[0-9a-z_]{8}|[0-9a-f]{32})', folder.name)
    before_snapshot = allocated and names - candidates <= {'.writer.lock', 'frames.csv'}
    if before_snapshot and not candidates:
        return None, None

    if len(candidates) != 1:
        raise ValueError('Cannot identify a single staged experiment snapshot.')

    (name,) = candidates
    path = contained_path(folder, name)
    contents = path.read_bytes()
    identified = name.startswith('.write-experiment-')
    if identified:
        staging_name = re.fullmatch(r'\.write-experiment-[0-9a-f]{64}-[a-z0-9_]+', name)
        if before_snapshot and not contents and staging_name:
            return None, None

        digest = hashlib.sha256(contents).hexdigest()
        if not path.name.startswith(f'.write-experiment-{digest}-'):
            raise ValueError('The staged experiment snapshot is incomplete.')

    plan = yaml.safe_load(contents.decode('utf-8'))
    if not identified:
        # Older writers used a generic sibling. Their sorted snapshot ends
        # with the complete sequence derived from the preceding plan fields.
        if not isinstance(plan, dict) or next(reversed(plan), None) != 'sequence':
            raise ValueError('Unrecognized staged experiment snapshot.')

        cameras = [camera.copy() for camera in plan['cameras']]
        sequence = plan_sequence(plan['capture'], cameras, plan['opensync'])
        if plan['sequence'] != sequence or plan['cameras'] != cameras:
            raise ValueError('The staged experiment sequence is incomplete.')

    return plan, contents


def _unfinished_allocation(folder, directory_identity):
    snapshot = contained_path(folder, 'experiment.yaml')
    staged = None
    try:
        contents = snapshot.read_bytes()
    except FileNotFoundError:
        plan, staged = _staged_snapshot(folder)
        contents = staged
    else:
        plan = yaml.safe_load(contents)

    layout = plan['destination'].get('image_layout') if plan is not None else None
    if layout not in (None, 'Per camera', 'Single folder'):
        raise ValueError('Unrecognized image layout for an unfinished allocation.')

    header = _csv_line(FRAME_FIELDS)
    index_path = contained_path(folder, 'frames.csv')
    recover_output(index_path, directory_identity)
    try:
        with index_path.open('rb') as index:
            if index.read(len(header) + 1) != header:
                raise ValueError('Missing run report for a nonempty or damaged frame index.')
    except FileNotFoundError:
        index_missing = True
    else:
        index_missing = False

    images = contained_path(folder, 'images')
    entries = {entry.name for entry in images.iterdir()} if images.exists() else set()
    if layout is None and entries:
        # Only per-camera allocation creates entries before the first report.
        layout = 'Per camera'

    expected = {camera['alias'] for camera in plan['cameras']} if layout == 'Per camera' else set()
    if not entries <= expected:
        raise ValueError('Unrecognized image layout for an unfinished allocation.')
    for name in entries:
        if any(contained_path(images, name).iterdir()):
            raise ValueError('Missing run report for a populated image directory.')

    run_id = folder.name
    marker = contents.partition(b'\n')[0] if contents is not None else b''
    if marker.startswith(_RUN_COMMENT.encode('ascii')):
        run_id = marker.decode('utf-8').removeprefix(_RUN_COMMENT)
    report = _initial_report(plan, run_id, layout, created_at=None)
    if contents is not None:
        report['experiment_sha256'] = hashlib.sha256(contents).hexdigest()

    if staged is not None:
        with atomic_output(
            snapshot,
            replace=False,
            prefix='.write-restore-',
            directory_identity=directory_identity,
        ) as output:
            output.write(staged)

    if index_missing:
        with atomic_output(
            index_path,
            replace=False,
            prefix='.write-allocation-',
            directory_identity=directory_identity,
        ) as index:
            index.write(header)

    if plan is not None:
        images.mkdir(exist_ok=True)
        for alias in expected - entries:
            (images / alias).mkdir()

    report['temporary_files'] = sorted(
        entry.name for entry in folder.iterdir() if entry.name.startswith('.write-')
    )
    report['index_issues'] = []
    report['causes'].append('No initial run report was published.')
    if plan is None:
        report['causes'].append('Allocation stopped before the experiment snapshot was staged.')
    elif layout is None:
        report['causes'].append('The image layout was absent from the interrupted snapshot.')
    return report


def _check_success_index(folder, report):
    # A final report travels with the dataset, so verify portable identities here.
    orders = {alias: set() for alias in report['cameras']}
    images = {}
    path = contained_path(folder, 'frames.csv')
    with path.open(encoding='utf-8', newline='') as index:
        index_identity = os.fstat(index.fileno())
        records = csv.DictReader(index)
        if records.fieldnames != list(FRAME_FIELDS):
            raise ValueError('The frame index header changed.')

        for record in records:
            alias = record['camera']
            order = int(record['acquisition_order'])
            sample = int(record['sample']) if record['sample'] else None
            exposure = record['exposure'] or None
            expected = _frame_row(alias, order, sample, exposure, bool(exposure), report)
            if expected['path'] != record['path'] or order in orders[alias]:
                raise ValueError('The frame index contains an inconsistent receipt.')

            image = contained_path(folder, expected['path'])
            images[expected['path']] = image.lstat()
            row, _ = _read_frame(image, folder, report, staged=False)
            if _csv_line(row[key] for key in FRAME_FIELDS) != _csv_line(record.values()):
                raise ValueError(f'The index differs from the TIFF metadata for {image.name}.')
            orders[alias].add(order)

    _check_snapshot(folder, report)
    _check_frame_paths(folder, images)
    _check_file_version(path, index_identity)

    for alias, receipts in orders.items():
        if len(receipts) != report['cameras'][alias]['saved']:
            raise ValueError(f'The index is missing receipts for {alias}.')


def recover_run(folder):
    """
    Reconcile a run directory selected by the capture host after restart.

    Verify the snapshot and index before returning an archived success.
    Rescan previously reconciled images so restored TIFFs rejoin the index.
    For an in-progress run, rebuild frames.csv and record interruption.
    The received counts are lower bounds. Orphaned temporary files and
    unreadable images stay in place. A live writer holds an exclusive lock.
    """
    folder = Path(folder).resolve(strict=True)
    directory_identity = folder.stat()
    with _run_lock(folder):
        path = contained_path(folder, 'run.yaml')
        recover_output(path, directory_identity)
        try:
            with path.open('rb') as source:
                contents = source.read()
                previous = hashlib.sha256(contents).hexdigest(), os.fstat(source.fileno())
        except FileNotFoundError:
            report = _unfinished_allocation(folder, directory_identity)
            previous = None
        else:
            report = yaml.safe_load(contents)
            if report['schema_version'] not in (1, 2, 3, 4):
                raise ValueError('Unsupported dataset report schema.')
            if report['outcome'] == 'success':
                try:
                    _check_success_index(folder, report)
                except (*_FRAME_READ_ERRORS, csv.Error) as error:
                    message = f'Cannot confirm the completed dataset: {error}'
                    raise DatasetWriteError(message) from error
                return report
            if report['outcome'] in ('aborted', 'failed', 'interrupted'):
                prior_report = deepcopy(report)
                scanned = 'staged_frames' in report
                if scanned or report.get('index_issues'):
                    _rebuild_index(folder, report, directory_identity)
                elif not _check_snapshot(folder, report, allow_damaged=True):
                    # A renamed legacy run needs an independent receipt.
                    evidence = deepcopy(report)
                    rows, _ = _scan_run_images(folder, evidence, bound_to_run=False)
                    if not (rows or evidence['staged_frames']):
                        raise DatasetWriteError('No TIFF receipt identifies this legacy report.')

                if report != prior_report:
                    _write_yaml(path, report, directory_identity, previous=previous)
                return report
            if report['outcome'] != 'in_progress':
                raise ValueError('Unknown dataset outcome.')

            _rebuild_index(folder, report, directory_identity)

        report['outcome'] = 'interrupted'
        report['causes'].append('The writer stopped before publishing a final report.')
        report['finished_at'] = _now()
        _write_yaml(
            path,
            report,
            directory_identity,
            replace=previous is not None,
            previous=previous,
        )
        return report
