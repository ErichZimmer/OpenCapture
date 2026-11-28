"""
Write portable experiment run datasets from resolved CapturePlan objects.

DatasetWriter accepts camera images during acquisition. The controller
supplies lifecycle evidence at finish. recover_run reconciles a stopped
writer's published TIFFs with its frame index after process interruption.
"""

import csv
import errno
import hashlib
import io
import json
import os
import stat
import tempfile
import threading
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from queue import Queue

import yaml
from filelock import FileLock
from PIL import Image

from .project_folders import capture_destination
from .sequence import plan_sequence
from .store import OutputCollision
from .store import atomic_output
from .store import contained_path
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


class DatasetWriteError(OSError):
    """
    Report the first failed frame operation with its underlying cause.
    """


def _now():
    return datetime.now(UTC).isoformat()


def _csv_line(values):
    line = io.StringIO(newline='')
    csv.writer(line).writerow(values)
    return line.getvalue().encode('utf-8')


def _write_yaml(path, document, directory_identity, *, replace=True):
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    encoded = text.encode('utf-8')
    prefix = '.write-'
    if path.name == 'experiment.yaml':
        digest = hashlib.sha256(encoded).hexdigest()
        prefix = f'.write-experiment-{digest}-'

    with atomic_output(
        path,
        replace=replace,
        prefix=prefix,
        directory_identity=directory_identity,
    ) as output:
        output.write(encoded)


def _run_lock(folder):
    path = contained_path(folder, '.writer.lock')
    return FileLock(
        path,
        timeout=0,
        thread_local=False,
        preserve_lock_file=True,
    )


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


def _pixel_modes(pixel_format):
    return ('L',) if pixel_format == 'Mono8' else ('I;16', 'I;16L', 'I;16B')


def _check_image_size(image):
    limit = Image.MAX_IMAGE_PIXELS
    if limit is not None and image.width * image.height > limit:
        raise ValueError('The image exceeds the configured Pillow pixel limit.')


def _check_observations(row):
    evidence = row['pairing_evidence']
    if evidence is not None:
        if not isinstance(evidence, str):
            raise ValueError('Pairing evidence must be text.')
        evidence.encode('utf-8')

    for key in ('host_timestamp_ns', 'device_frame_id', 'device_timestamp_ticks'):
        value = row[key]
        if value is None and key != 'host_timestamp_ns':
            continue
        if type(value) is not int or value < 0:
            raise ValueError(f'{key} must be a nonnegative integer.')


def _initial_report(plan, run_id, layout, created_at):
    cameras = {}
    for camera in plan['cameras']:
        alias = camera['alias']
        if alias not in CAMERA_SLOTS or alias in cameras:
            raise ValueError('Expected unique camera slots from the plan.')
        cameras[alias] = {
            'serial': camera['serial'],
            'pixel_format': camera['pixel_format'],
            'expected': camera['expected_frames'],
            'received': 0,
            'saved': 0,
            'unpaired': 0,
            'event_support': None,
            'events': {},
        }

    return {
        'schema_version': 4,
        'run_id': run_id,
        'image_layout': layout,
        'experiment': 'experiment.yaml',
        'frames': 'frames.csv',
        'mode': plan['capture']['mode'],
        'samples': plan['capture']['samples'],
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
    image_layout. Submit Pillow images and call finish even after an error.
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
        selected = capture_destination(
            roots,
            destination['root'],
            destination['folder'],
        )
        if selected.parts != Path(destination.pop('path')).parts:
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
        self._checkpointed_disputes = 0
        self._index_failed = False

        self.folder = Path(tempfile.mkdtemp(prefix='run-', dir=selected))
        self._directory_identity = self.folder.stat()
        self._ownership = _run_lock(self.folder)
        self._ownership.acquire()
        try:
            self._report = _initial_report(
                snapshot,
                self.folder.name,
                image_layout,
                created_at=_now(),
            )
            _write_yaml(
                self.folder / 'experiment.yaml',
                snapshot,
                self._directory_identity,
                replace=False,
            )

            index_path = self.folder / 'frames.csv'
            with atomic_output(
                index_path,
                replace=False,
                directory_identity=self._directory_identity,
            ) as index:
                index.write(_csv_line(FRAME_FIELDS))
                self._index_identity = os.fstat(index.fileno())

            images = self.folder / 'images'
            images.mkdir()
            self._image_directories = {images: images.stat()}
            if image_layout == 'Per camera':
                for alias in self._report['cameras']:
                    directory = images / alias
                    directory.mkdir()
                    self._image_directories[directory] = directory.stat()

            _write_yaml(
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
        Take a private copy of a received Pillow image for asynchronous I/O.

        Camera is a plan alias. Counters and host Unix nanoseconds are
        nonnegative integers. A/B roles require explicit verification.
        Optional pairing_evidence records the acquisition evidence as text.
        A rejected frame, full queue or prior storage failure raises
        DatasetWriteError. Valid frames can drain after a frame-local error.
        """
        with self._lock:
            if self._state != 'open':
                raise RuntimeError('The dataset writer is closed.')

            counts = self._report['cameras'][camera]
            counts['received'] += 1

            try:
                order = counts['received']
                row = _frame_row(camera, order, sample, exposure, verified, self._report)
                duplicate = False
                if row['pairing'] == 'verified':
                    duplicate = row['path'] in self._claimed_roles
                    if duplicate:
                        _record_dispute(self._report, row)
                        self._checkpoint_disputes()
                    self._claimed_roles.add(row['path'])

                write_error = self._errors.get('write')
                if write_error is not None:
                    raise DatasetWriteError(str(write_error)) from write_error

                if host_timestamp_ns is None:
                    host_timestamp_ns = time.time_ns()
                row.update(
                    pairing_evidence=pairing_evidence,
                    device_frame_id=device_frame_id,
                    device_timestamp_ticks=device_timestamp_ticks,
                    host_timestamp_ns=host_timestamp_ns,
                )
                _check_observations(row)

                if image.mode not in _pixel_modes(counts['pixel_format']):
                    message = 'The image does not match the planned monochrome format.'
                    raise ValueError(message)
                _check_image_size(image)

                if self._queue.qsize() < self._capacity:
                    self._queue.put_nowait((row, image.copy(), duplicate))
                    return
            except DatasetWriteError:
                raise
            except Exception as error:
                self._errors.setdefault('frame', error)
                raise DatasetWriteError(str(error)) from error

            overflow = BufferError('The dataset writer queue is full.')
            self._errors.setdefault('overflow', overflow)
            raise DatasetWriteError(str(overflow)) from overflow

    def _drain(self):
        while (frame := self._queue.get()) is not None:
            row, image, duplicate = frame
            try:
                self._save(row, image, duplicate=duplicate)
            except Exception as error:
                # Reconcile even when storage lost the publication acknowledgement.
                self._index_failed = True
                with self._lock:
                    if isinstance(error, DatasetWriteError):
                        self._errors.setdefault('frame', error.__cause__)
                    else:
                        self._errors.setdefault('write', error)
            finally:
                image.close()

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
            try:
                image.save(
                    output,
                    format='TIFF',
                    compression='raw',
                    tiffinfo={270: json.dumps(description)},
                )
            except Exception as error:
                storage_errors = (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS)
                if isinstance(error, OSError) and error.errno in storage_errors:
                    raise
                raise DatasetWriteError(str(error)) from error

    def _checkpoint_disputes(self):
        # Called under the receipt lock or after draining has finished.
        disputes = self._report['disputed_claims']
        if len(disputes) == self._checkpointed_disputes:
            return

        path = contained_path(self.folder, 'run.yaml')
        try:
            checkpoint = yaml.safe_load(path.read_text(encoding='utf-8'))
            same_run = checkpoint['run_id'] == self._report['run_id']
            if not same_run or checkpoint['outcome'] != 'in_progress':
                raise ValueError('The active run report changed.')

            checkpoint['disputed_claims'] = disputes
            for alias, camera in self._report['cameras'].items():
                checkpoint['cameras'][alias]['received'] = camera['received']

            _write_yaml(path, checkpoint, self._directory_identity)
            self._checkpointed_disputes = len(disputes)
        except OSError as error:
            # Keep draining if the image volume can still publish TIFFs.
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
            self._checkpoint_disputes()
            report = self._report
            if self._index_failed:
                self._check_image_directories()
                self._index_identity = _rebuild_index(
                    self.folder,
                    report,
                    self._directory_identity,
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
            _write_yaml(self.folder / 'run.yaml', report, self._directory_identity)

            self.check()
            return report
        finally:
            self._ownership.release()


def _read_frame(path, folder, report, *, staged):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('Expected a regular TIFF file.')

    with Image.open(path, formats=('TIFF',)) as image:
        _check_image_size(image)
        if image.tag_v2.get(259) != 1:
            raise ValueError('Expected an uncompressed TIFF.')

        envelope = json.loads(image.tag_v2[270])
        if envelope['run_id'] != report['run_id']:
            raise ValueError('Frame belongs to a different run.')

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
        expected_bits = (8,) if pixel_format == 'Mono8' else (16,)
        if (
            image.mode not in _pixel_modes(pixel_format)
            or image.tag_v2.get(258) != expected_bits
            or image.tag_v2.get(262) != 1
        ):
            raise ValueError('The image differs from its planned format.')

        image.load()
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


def _scan_run_images(folder, report):
    cameras = report['cameras']
    if not cameras or not cameras.keys() <= set(CAMERA_SLOTS):
        raise ValueError('Unknown run camera aliases.')

    images = contained_path(folder, 'images')
    directories = [images]
    if report['image_layout'] == 'Per camera':
        directories = [contained_path(images, alias) for alias in cameras]
    elif report['image_layout'] != 'Single folder':
        raise ValueError('Unknown run image layout.')

    by_order = {}
    issues = []
    collisions = {}
    temporary_files = []
    for entry in folder.iterdir():
        if entry.name.startswith('.write-'):
            temporary_files.append(entry.name)

    for directory in directories:
        if report['schema_version'] < 3 and not directory.exists():
            continue

        for path in directory.iterdir():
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
                    camera = cameras[row['camera']]
                    camera['received'] = max(camera['received'], row['acquisition_order'])
                    dispute = _staged_dispute(path, row, occupied)
                    if dispute is not None:
                        _record_dispute(report, dispute)
                    continue

                line = _csv_line(row[key] for key in FRAME_FIELDS)
            except (
                OSError,
                ValueError,
                KeyError,
                RecursionError,
                TypeError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ) as error:
                issues.append(f'{relative}: {error}')
                continue

            if occupied is not None:
                collisions[relative] = occupied['path']
                _record_dispute(report, occupied)

            key = (row['camera'], row['acquisition_order'])
            by_order.setdefault(key, []).append((relative, row['pairing'], line))

    report['temporary_files'] = sorted(temporary_files)
    if report['schema_version'] >= 2:
        report['path_collisions'] = collisions

    return by_order, issues


def _rebuild_index(folder, report, directory_identity):
    by_order, issues = _scan_run_images(folder, report)
    cameras = report['cameras']
    for camera in cameras.values():
        camera.update(saved=0, unpaired=0)

    index_path = contained_path(folder, 'frames.csv')
    with atomic_output(index_path, directory_identity=directory_identity) as index:
        index.write(_csv_line(FRAME_FIELDS))
        for (alias, order), entries in sorted(by_order.items()):
            camera = cameras[alias]
            camera['received'] = max(camera['received'], order)
            if len(entries) > 1:
                conflict = f'Duplicate acquisition order {order} for {alias}.'
                for relative, _, _ in entries:
                    issues.append(f'{relative}: {conflict}')
                continue

            _, pairing, line = entries[0]
            index.write(line)
            camera['saved'] += 1
            camera['unpaired'] += int(pairing == 'unpaired')

        identity = os.fstat(index.fileno())

    report['index_issues'] = sorted(issues)
    return identity


def _staged_snapshot(folder):
    candidates = [
        entry
        for entry in folder.iterdir()
        if entry.name.startswith('.write-') and not entry.name.startswith('.write-restore-')
    ]
    if len(candidates) != 1:
        raise ValueError('Cannot identify a single staged experiment snapshot.')

    path = contained_path(folder, candidates[0].name)
    contents = path.read_bytes()
    identified = path.name.startswith('.write-experiment-')
    if identified:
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
        plan = yaml.safe_load(snapshot.read_text(encoding='utf-8'))
    except FileNotFoundError:
        plan, staged = _staged_snapshot(folder)

    layout = plan['destination'].get('image_layout')
    if layout not in (None, 'Per camera', 'Single folder'):
        raise ValueError('Unrecognized image layout for an unfinished allocation.')

    header = _csv_line(FRAME_FIELDS)
    index_path = contained_path(folder, 'frames.csv')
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
    aliases = {camera['alias'] for camera in plan['cameras']}
    if layout is None and entries:
        # Only per-camera allocation creates entries before the first report.
        layout = 'Per camera'

    expected = aliases if layout == 'Per camera' else set()
    if not entries <= expected:
        raise ValueError('Unrecognized image layout for an unfinished allocation.')
    for name in entries:
        if any(contained_path(images, name).iterdir()):
            raise ValueError('Missing run report for a populated image directory.')

    report = _initial_report(plan, folder.name, layout, created_at=None)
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
            directory_identity=directory_identity,
        ) as index:
            index.write(header)

    images.mkdir(exist_ok=True)
    for alias in expected - entries:
        (images / alias).mkdir()

    report['temporary_files'] = sorted(
        entry.name for entry in folder.iterdir() if entry.name.startswith('.write-')
    )
    report['index_issues'] = []
    report['causes'].append('No initial run report was published.')
    if layout is None:
        report['causes'].append('The image layout was absent from the interrupted snapshot.')
    return report


def recover_run(folder):
    """
    Reconcile a run directory selected by the capture host after restart.

    Return a previously finalized report unchanged. For an in-progress
    run, rebuild frames.csv from published TIFFs and record interruption.
    The received counts are lower bounds. Orphaned temporary files and
    unreadable images stay in place. A live writer holds an exclusive lock.
    """
    folder = Path(folder).resolve(strict=True)
    directory_identity = folder.stat()
    with _run_lock(folder):
        path = contained_path(folder, 'run.yaml')
        try:
            contents = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            report = _unfinished_allocation(folder, directory_identity)
            replace_report = False
        else:
            report = yaml.safe_load(contents)
            replace_report = True
            if report['schema_version'] not in (1, 2, 3, 4):
                raise ValueError('Unsupported dataset report schema.')
            if report['outcome'] in ('success', 'aborted', 'failed', 'interrupted'):
                return report
            if report['outcome'] != 'in_progress':
                raise ValueError('Unknown dataset outcome.')

            _rebuild_index(folder, report, directory_identity)

        report['outcome'] = 'interrupted'
        report['causes'].append('The writer stopped before publishing a final report.')
        report['finished_at'] = _now()
        _write_yaml(path, report, directory_identity, replace=replace_report)
        return report
