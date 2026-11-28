"""
Write portable experiment run datasets from resolved CapturePlan objects.

DatasetWriter accepts camera images during acquisition. The controller
supplies lifecycle evidence at finish. recover_run reconciles a stopped
writer's published TIFFs with its frame index after process interruption.
"""

import csv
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
from .store import atomic_output
from .store import contained_path
from .store import write_bytes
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


def _write_yaml(path, document):
    encoded = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    write_bytes(path, encoded.encode('utf-8'))


def _run_lock(folder):
    path = contained_path(folder, '.writer.lock')
    return FileLock(
        path,
        timeout=0,
        thread_local=False,
        preserve_lock_file=os.name == 'nt',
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


def _collision_row(layout, row):
    order = row['acquisition_order']
    pairing = row['pairing']
    if pairing == 'verified':
        pairing = 'unpaired'
        filename = f'unpaired_{order:06d}.tif'
    else:
        filename = f'received_{order:06d}.tif'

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


def _pixel_modes(pixel_format):
    return ('L',) if pixel_format == 'Mono8' else ('I;16', 'I;16L', 'I;16B')


def _check_observations(row):
    evidence = row['pairing_evidence']
    if evidence is not None and not isinstance(evidence, str):
        raise ValueError('Pairing evidence must be text.')

    for key in ('host_timestamp_ns', 'device_frame_id', 'device_timestamp_ticks'):
        value = row[key]
        if value is None and key != 'host_timestamp_ns':
            continue
        if type(value) is not int or value < 0:
            raise ValueError(f'{key} must be a nonnegative integer.')


def _initial_report(plan, run_id, layout):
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
        'schema_version': 2,
        'run_id': run_id,
        'image_layout': layout,
        'experiment': 'experiment.yaml',
        'frames': 'frames.csv',
        'mode': plan['capture']['mode'],
        'samples': plan['capture']['samples'],
        'cameras': cameras,
        'path_collisions': {},
        'received_exact': False,
        'created_at': _now(),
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

        # The extra slot lets finish signal even a full image queue.
        self._capacity = queue_size
        self._queue = Queue(maxsize=queue_size + 1)
        self._lock = threading.Lock()
        self._state = 'open'
        self._error = None
        self._index_failed = False

        self.folder = Path(tempfile.mkdtemp(prefix='run-', dir=selected))
        self._ownership = _run_lock(self.folder)
        self._ownership.acquire()
        try:
            self._report = _initial_report(snapshot, self.folder.name, image_layout)
            _write_yaml(self.folder / 'run.yaml', self._report)
            _write_yaml(self.folder / 'experiment.yaml', snapshot)
            write_bytes(self.folder / 'frames.csv', _csv_line(FRAME_FIELDS))

            images = self.folder / 'images'
            images.mkdir()
            if image_layout == 'Per camera':
                for alias in self._report['cameras']:
                    (images / alias).mkdir()

            self._thread = threading.Thread(target=self._drain, name=self.folder.name)
            self._thread.start()
        except BaseException:
            self._ownership.release()
            raise

    def _check_error(self):
        if self._error is not None:
            raise DatasetWriteError(str(self._error)) from self._error

    def check(self):
        """
        Raise DatasetWriteError if the queue or background writer failed.
        """
        with self._lock:
            self._check_error()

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
        Queue exhaustion or a prior write failure raises DatasetWriteError.
        """
        with self._lock:
            if self._state != 'open':
                raise RuntimeError('The dataset writer is closed.')

            counts = self._report['cameras'][camera]
            counts['received'] += 1
            self._check_error()

            try:
                order = counts['received']
                row = _frame_row(camera, order, sample, exposure, verified, self._report)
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
                if self._queue.qsize() >= self._capacity:
                    raise BufferError('The dataset writer queue is full.')

                self._queue.put_nowait((row, image.copy()))
            except Exception as error:
                self._error = error
                self._check_error()

    def _drain(self):
        while (frame := self._queue.get()) is not None:
            row, image = frame
            try:
                self._save(row, image)
            except Exception as error:
                with self._lock:
                    if self._error is None:
                        self._error = error
            finally:
                image.close()

    def _publish(self, row, image, *, claim=None):
        path = contained_path(self.folder, row['path'])
        description = {'run_id': self.folder.name, 'frame': row}
        if claim is not None:
            description['collision'] = claim

        try:
            with atomic_output(path, replace=False, prefix='.frame-') as output:
                image.save(
                    output,
                    format='TIFF',
                    compression='raw',
                    tiffinfo={270: json.dumps(description)},
                )
        except OSError as error:
            # A share can report an I/O error after publishing the file.
            if not isinstance(error, FileExistsError) and path.exists():
                self._index_failed = True
            raise

    def _save(self, row, image):
        collision = None
        try:
            self._publish(row, image)
        except FileExistsError as error:
            collision = error
            occupied = row['path']
            claim = {'sample': row['sample'], 'exposure': row['exposure']}
            row = _collision_row(self._report['image_layout'], row)

            self._publish(row, image, claim=claim)
            self._report['path_collisions'][row['path']] = occupied

        counts = self._report['cameras'][row['camera']]
        counts['saved'] += 1
        counts['unpaired'] += int(row['pairing'] == 'unpaired')
        if self._index_failed:
            return

        try:
            line = _csv_line(row[key] for key in FRAME_FIELDS)
            with contained_path(self.folder, 'frames.csv').open('ab') as index:
                index.write(line)
                index.flush()
                os.fsync(index.fileno())
        except Exception:
            self._index_failed = True
            raise

        if collision is not None:
            message = f'A file already occupies {occupied}.'
            raise FileExistsError(message) from collision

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
        can progress. A timeout disqualifies success.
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
                self._state = 'draining'
                self._queue.put_nowait(None)

        self._thread.join(timeout)
        with self._lock:
            if self._thread.is_alive():
                error = TimeoutError('Timed out draining the dataset writer.')
                if self._error is None:
                    self._error = error
                raise error
            if self._state == 'closed':
                raise RuntimeError('The dataset writer is closed.')
            self._state = 'closed'

        try:
            report = self._report
            for alias, record in evidence.items():
                report['cameras'][alias].update(record)
            if self._index_failed:
                _rebuild_index(self.folder, report)

            causes = report['causes']
            if cause:
                causes.append(cause)
            if self._error is not None:
                causes.append(str(self._error))

            for alias, camera in report['cameras'].items():
                complete = camera['received'] == camera['saved'] == camera['expected']
                if not complete:
                    causes.append(f'{alias} frame counts differ from the plan.')
                if camera['unpaired']:
                    causes.append(f'{alias} has an unresolved A/B role.')
                if camera['events'].get('overtrigger', 0):
                    causes.append(f'{alias} reported overtrigger.')

            if outcome == 'success' and (not started_at or last_device_state != 'IDLE'):
                causes.append('Successful capture requires start evidence and terminal IDLE.')

            report.update(
                outcome='failed' if outcome == 'success' and causes else outcome,
                received_exact=True,
                started_at=started_at,
                first_device_state=first_device_state,
                last_device_state=last_device_state,
                finished_at=_now(),
            )
            _write_yaml(self.folder / 'run.yaml', report)

            self._check_error()
            return report
        finally:
            self._ownership.release()


def _published_row(path, folder, report):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('Expected a regular TIFF file.')

    with Image.open(path, formats=('TIFF',)) as image:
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

            occupied = expected['path']
            expected = _collision_row(report['image_layout'], expected)

        if any(row[key] != value for key, value in expected.items()):
            raise ValueError('Inconsistent camera or frame identity.')
        if row['path'] != path.relative_to(folder).as_posix():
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


def _rebuild_index(folder, report):
    cameras = report['cameras']
    if not cameras or not cameras.keys() <= set(CAMERA_SLOTS):
        raise ValueError('Unknown run camera aliases.')

    images = contained_path(folder, 'images')
    directories = [images]
    if report['image_layout'] == 'Per camera':
        directories = [contained_path(images, alias) for alias in cameras]
    elif report['image_layout'] != 'Single folder':
        raise ValueError('Unknown run image layout.')

    orders = {alias: set() for alias in cameras}
    for camera in cameras.values():
        camera.update(saved=0, unpaired=0)

    issues = []
    collisions = {}
    temporary_files = []
    for entry in folder.iterdir():
        if entry.name.startswith('.write-'):
            temporary_files.append(entry.name)

    with atomic_output(contained_path(folder, 'frames.csv')) as index:
        index.write(_csv_line(FRAME_FIELDS))
        for directory in directories:
            if not directory.exists():
                continue
            for path in directory.iterdir():
                relative = path.relative_to(folder).as_posix()
                if path.name.startswith('.frame-'):
                    temporary_files.append(relative)
                    continue
                if path.suffix != '.tif':
                    continue

                try:
                    path = contained_path(directory, path.name)
                    row, occupied = _published_row(path, folder, report)
                    alias = row['camera']
                    order = row['acquisition_order']
                    if order in orders[alias]:
                        raise ValueError('Duplicate acquisition order.')
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    Image.DecompressionBombError,
                ) as error:
                    if isinstance(error, OSError) and error.errno is not None:
                        raise
                    issues.append(f'{relative}: {error}')
                    continue

                index.write(_csv_line(row[key] for key in FRAME_FIELDS))
                if occupied is not None:
                    collisions[relative] = occupied

                orders[alias].add(order)
                camera = cameras[alias]
                camera['received'] = max(camera['received'], order)
                camera['saved'] += 1
                camera['unpaired'] += int(row['pairing'] == 'unpaired')

    report['index_issues'] = issues
    report['temporary_files'] = sorted(temporary_files)
    if report['schema_version'] >= 2:
        report['path_collisions'] = collisions


def recover_run(folder):
    """
    Reconcile a run directory selected by the capture host after restart.

    Return a previously finalized report unchanged. For an in-progress
    run, rebuild frames.csv from published TIFFs and record interruption.
    The received counts are lower bounds. Orphaned temporary files and
    unreadable images stay in place. A live writer holds an exclusive lock.
    """
    folder = Path(folder).resolve(strict=True)
    with _run_lock(folder):
        path = contained_path(folder, 'run.yaml')
        report = yaml.safe_load(path.read_text(encoding='utf-8'))
        if report['schema_version'] not in (1, 2):
            raise ValueError('Unsupported dataset report schema.')
        if report['outcome'] in ('success', 'aborted', 'failed', 'interrupted'):
            return report
        if report['outcome'] != 'in_progress':
            raise ValueError('Unknown dataset outcome.')

        _rebuild_index(folder, report)
        report['outcome'] = 'interrupted'
        report['causes'].append('The writer stopped before publishing a final report.')
        report['finished_at'] = _now()
        _write_yaml(path, report)
        return report
