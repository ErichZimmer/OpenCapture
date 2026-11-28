import copy
import csv
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

if os.name == 'nt':
    import _winapi
    import msvcrt

import imageio.v3 as iio
import numpy as np
import yaml
from filelock import FileLock
from filelock import Timeout
from PIL import Image

from opencapture import dataset
from opencapture import store
from opencapture.dataset import DatasetWriteError
from opencapture.dataset import DatasetWriter
from opencapture.dataset import recover_run
from opencapture.experiment import load_experiment

if __name__ != '__main__':
    # Only the parent test case builds plans from the Flask test fixture.
    from tests.test_experiment import experiment_document


START = '2026-01-01T00:00:00+00:00'


def _finish(writer, **evidence):
    return writer.finish(
        'success',
        started_at=START,
        first_device_state='RUNNING',
        last_device_state='IDLE',
        **evidence,
    )


def _rows(folder):
    with (folder / 'frames.csv').open(encoding='utf-8', newline='') as index:
        return list(csv.DictReader(index))


def _edit_frame_metadata(path, changes):
    pixels = iio.imread(path, plugin='pillow')
    tags = iio.immeta(path, plugin='pillow')
    description = json.loads(tags['ImageDescription'])
    description['frame'].update(changes)

    iio.imwrite(
        path,
        pixels,
        plugin='pillow',
        compression='raw',
        tiffinfo={270: json.dumps(description)},
    )


def _crash_capture(root, point, layout):
    roots = {'projects': root}
    original_replace = store._replace_owned
    publish = 'rename' if os.name == 'nt' else 'link'
    original_publish = getattr(os, publish)

    def publish_initial(staged, path, **kwargs):
        initial = path.name == 'run.yaml'
        if initial and point == 'before_initial_report':
            os._exit(78)
        if path.name == 'experiment.yaml' and point == 'before_snapshot':
            os._exit(78)

        original_publish(staged, path, **kwargs)
        if path.name == 'experiment.yaml' and point == 'after_snapshot':
            os._exit(78)
        if initial and point == 'after_initial_report':
            os._exit(78)

    atomic_output = dataset.atomic_output

    @contextmanager
    def stage_initial(path, **options):
        with atomic_output(path, **options) as output:
            if path.name == 'experiment.yaml' and point == 'before_snapshot_write':
                os._exit(78)
            yield output

    mkdir = Path.mkdir

    def create_directory(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path.name == 'images' and point == 'after_images':
            os._exit(78)
        if path.parent.name == 'images' and point == 'after_first_camera':
            os._exit(78)

    with (
        patch.object(Path, 'home', return_value=root),
        patch.object(Path, 'mkdir', create_directory),
        patch.object(os, publish, publish_initial),
        patch.object(dataset, 'atomic_output', stage_initial),
    ):
        plan = load_experiment(root / 'plan.yaml', roots)
        writer = DatasetWriter(plan, roots, image_layout=layout)

    if point in ('rejected_duplicate', 'during_dispute_checkpoint'):
        indexed = threading.Event()
        save = writer._save

        def save_then_signal(row, image, **options):
            save(row, image, **options)
            if row['exposure'] == 'B':
                indexed.set()

        with patch.object(writer, '_save', save_then_signal):
            image = np.full((1, 1), 53, dtype=np.uint8)
            for role in ('A', 'B'):
                writer.submit('cam7', image, sample=1, exposure=role, verified=True)
            if not indexed.wait(10):
                raise TimeoutError('The verified pair did not reach the index.')

            check = store._check_output_version
            checks = 0

            def interrupt_checkpoint(*args):
                nonlocal checks
                check(*args)
                checks += 1
                if point == 'during_dispute_checkpoint' and checks == 2:
                    os._exit(78)

            with patch.object(store, '_check_output_version', interrupt_checkpoint):
                for _ in range(2):
                    try:
                        writer.submit(
                            'cam7',
                            image,
                            sample=1,
                            exposure='A',
                            verified=True,
                            host_timestamp_ns=-1,
                        )
                    except DatasetWriteError:
                        continue
                    raise AssertionError('The invalid receipt was accepted.')
                os._exit(78)

    def publish_frame(staged, path, **kwargs):
        if path.suffix == '.tif' and point == 'before_frame':
            os._exit(78)
        original_publish(staged, path, **kwargs)
        if path.suffix == '.tif' and point == 'after_frame':
            os._exit(78)
        if point == 'partial_index':
            with (writer.folder / 'frames.csv').open('ab') as index:
                index.write(b'cam7,4019')
            os._exit(78)

    def replace_report(*args):
        if point == 'before_report':
            os._exit(78)
        original_replace(*args)

    unlink = os.unlink

    def clean_predecessor(path, **options):
        if point == 'after_report' and Path(path).parent.name == '.previous-run.yaml':
            os._exit(78)
        return unlink(path, **options)

    save = iio.imwrite

    def encode_frame(staged, image, **options):
        if point == 'during_encoding':
            staged.write(b'incomplete TIFF')
            staged.flush()
            os._exit(78)
        save(staged, image, **options)

    with (
        patch.object(iio, 'imwrite', encode_frame),
        patch.object(os, publish, publish_frame),
        patch.object(os, 'unlink', clean_predecessor),
        patch.object(store, '_replace_owned', replace_report),
    ):
        writer.submit(
            'cam7',
            np.full((1, 1), 173, dtype=np.uint8),
            device_frame_id=0,
            device_timestamp_ticks=1234,
            host_timestamp_ns=5678,
        )
        _finish(writer)


class DatasetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.roots = {'projects': self.root}
        self.enterContext(patch.object(Path, 'home', return_value=self.root))

        self.document = experiment_document()
        self.document['capture'].update(mode='single_exposure', samples=1)

    def add_second_camera(self):
        camera = copy.deepcopy(self.document['cameras'][0])
        camera.update(alias='cam0', serial='second')
        self.document['cameras'].append(camera)
        self.document['opensync']['outputs'][3] = 'camera-0'

    def plan(self):
        path = self.root / 'plan.yaml'
        path.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(path, self.roots)

    def writer(self, **options):
        writer = DatasetWriter(self.plan(), self.roots, **options)

        def drain_if_open():
            if writer._thread.is_alive():
                try:
                    writer.finish('aborted')
                except DatasetWriteError:
                    pass

        self.addCleanup(drain_if_open)
        return writer

    def test_tiff_depths_samples_and_frozen_configuration(self):
        cases = (
            ('Mono8', 'u1', [0, 128, 255], 8),
            ('Mono10', '<u2', [1, 512, 1023], 16),
            ('Mono12', '>u2', [0, 2049, 4095], 16),
            ('Mono16', '<u2', [0, 32769, 65535], 16),
            ('Mono16', '>u2', [0, 32769, 65535], 16),
        )
        for pixel_format, dtype, values, bits in cases:
            with self.subTest(pixel_format=pixel_format):
                self.document['cameras'][0]['pixel_format'] = pixel_format
                writer = self.writer()
                image = np.array([values], dtype=dtype)
                writer.submit('cam7', image)
                image.fill(0)

                report = _finish(writer)
                self.assertEqual(report['outcome'], 'success')
                (row,) = _rows(writer.folder)
                self.assertEqual(row['path'], 'images/cam7/frame_000001.tif')
                path = writer.folder / row['path']
                tags = iio.immeta(path, plugin='pillow')
                self.assertEqual(tags['BitsPerSample'], bits)
                self.assertEqual(tags['Compression'], 1)
                self.assertEqual(tags['PhotometricInterpretation'], 1)
                np.testing.assert_array_equal(iio.imread(path, plugin='pillow'), [values])

                config = writer.folder / report['experiment']
                frozen = yaml.safe_load(config.read_text('utf-8'))
                plan = self.plan().as_dict()
                del plan['destination']['path']
                plan['destination']['image_layout'] = 'Per camera'
                self.assertEqual(frozen, plan)

    def test_adapter_reuses_noncontiguous_array_before_encoding(self):
        self.document['cameras'][0]['pixel_format'] = 'Mono16'
        writer = self.writer()
        acquisition = np.arange(24, dtype='>u2').reshape(4, 6)
        view = acquisition[::2, ::2]
        expected = view.copy()

        encode = iio.imwrite
        release = threading.Event()

        def encode_after_reuse(output, pixels, **options):
            if not release.wait(10):
                raise TimeoutError('The acquisition buffer was not released.')
            self.assertEqual(pixels.dtype, view.dtype)
            self.assertFalse(np.shares_memory(pixels, acquisition))
            return encode(output, pixels, **options)

        with patch.object(iio, 'imwrite', encode_after_reuse):
            try:
                writer.submit('cam7', view)
                acquisition.fill(65535)
            finally:
                release.set()
            report = _finish(writer)

        self.assertEqual(report['outcome'], 'success')
        (row,) = _rows(writer.folder)
        decoded = iio.imread(writer.folder / row['path'], plugin='pillow')
        np.testing.assert_array_equal(decoded, expected)

    def test_rejects_invalid_camera_arrays(self):
        self.document['cameras'][0]['pixel_format'] = 'Mono10'
        writer = self.writer()
        invalid = (
            np.zeros((1, 1, 3), dtype=np.uint16),
            np.zeros((0, 1), dtype=np.uint16),
            np.array([[0]], dtype=np.uint8),
            np.array([[-1]], dtype=np.int16),
            np.array([[0.5]]),
            np.array([[1024]], dtype='>u2'),
        )
        for pixels in invalid:
            with self.subTest(dtype=pixels.dtype, shape=pixels.shape):
                with self.assertRaises(DatasetWriteError):
                    writer.submit('cam7', pixels)

        with self.assertRaises(DatasetWriteError):
            _finish(writer)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['received'], len(invalid))
        self.assertEqual(_rows(writer.folder), [])

    def test_unknown_camera_rejection_still_allows_planned_camera_to_drain(self):
        writer = self.writer()
        pixels = np.array([[47]], dtype=np.uint8)

        with self.assertRaisesRegex(DatasetWriteError, 'cam0') as rejection:
            writer.submit('cam0', pixels)
        with self.assertRaises(DatasetWriteError) as observed:
            writer.check()
        self.assertIs(observed.exception.__cause__, rejection.exception.__cause__)

        writer.submit('cam7', pixels)
        with self.assertRaisesRegex(DatasetWriteError, 'cam0'):
            _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        camera = report['cameras']['cam7']
        self.assertEqual((camera['received'], camera['saved']), (1, 1))
        (row,) = _rows(writer.folder)
        restored = iio.imread(writer.folder / row['path'], plugin='pillow')
        np.testing.assert_array_equal(restored, pixels)

    def test_pairing_evidence_at_the_csv_field_limit(self):
        limit = 131_072
        prior_limit = csv.field_size_limit(limit * 2)
        self.addCleanup(csv.field_size_limit, prior_limit)

        evidence = 'é' * limit
        pixels = np.array([[13]], dtype=np.uint8)
        writer = self.writer()
        writer.submit('cam7', pixels, pairing_evidence=evidence)

        report = _finish(writer)
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(recover_run(writer.folder), report)
        (row,) = _rows(writer.folder)
        self.assertEqual(row['pairing_evidence'], evidence)

        reopened = subprocess.run(
            [
                sys.executable,
                '-B',
                '-c',
                'import sys\n'
                'from opencapture.dataset import recover_run\n'
                'assert recover_run(sys.argv[1])["outcome"] == "success"',
                str(writer.folder),
            ],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(reopened.returncode, 0, reopened.stderr)

        writer = self.writer()
        with self.assertRaisesRegex(DatasetWriteError, 'CSV field size'):
            writer.submit('cam7', pixels, pairing_evidence=evidence + 'é')
        with self.assertRaises(DatasetWriteError):
            _finish(writer)
        self.assertEqual(recover_run(writer.folder)['outcome'], 'failed')

    def test_completed_report_requires_its_snapshot_and_indexed_tiffs(self):
        writer = self.writer()
        writer.submit('cam7', np.array([[9]], dtype=np.uint8))
        report = _finish(writer)
        (row,) = _rows(writer.folder)
        for name in (row['path'], 'experiment.yaml', 'frames.csv'):
            path = writer.folder / name
            parked = path.rename(path.with_name('displaced'))
            with self.assertRaises(DatasetWriteError):
                recover_run(writer.folder)
            with self.assertRaises(OSError):
                dataset.read_run_report(writer.folder)
            parked.rename(path)

        self.assertEqual(recover_run(writer.folder), report)

    def test_buffered_archived_index_must_survive_tiff_verification(self):
        writer = self.writer()
        writer.submit('cam7', np.array([[37]], dtype=np.uint8))
        report = _finish(writer)
        index = writer.folder / 'frames.csv'
        original = index.read_bytes()
        read_frame = dataset._read_frame

        def truncate_after_decode(*args, **options):
            frame = read_frame(*args, **options)
            index.write_bytes(original.splitlines(keepends=True)[0])
            return frame

        with patch.object(dataset, '_read_frame', truncate_after_decode):
            with self.assertRaisesRegex(DatasetWriteError, 'frames.csv changed'):
                recover_run(writer.folder)

        self.assertEqual(_rows(writer.folder), [])
        index.write_bytes(original)
        self.assertEqual(recover_run(writer.folder), report)

    def test_changed_index_contents_survive_live_reconstruction(self):
        for phase in ('before_finish', 'during_snapshot'):
            with self.subTest(phase=phase):
                writer = self.writer()
                index = writer.folder / 'frames.csv'
                append = writer._append_index
                snapshot = dataset._check_snapshot
                competing = b'index from another experiment\r\n'

                def append_then_overwrite(row):
                    append(row)
                    if phase == 'before_finish':
                        index.write_bytes(competing)

                def verify_then_truncate(*args, **options):
                    bound = snapshot(*args, **options)
                    if phase == 'during_snapshot':
                        index.write_bytes(b'')
                    return bound

                with (
                    patch.object(writer, '_append_index', append_then_overwrite),
                    patch.object(dataset, '_check_snapshot', verify_then_truncate),
                ):
                    writer.submit('cam7', np.array([[53]], dtype=np.uint8))
                    with self.assertRaises(DatasetWriteError):
                        _finish(writer)

                (retained,) = writer.folder.glob('.retained-frames.csv-*')
                expected = competing if phase == 'before_finish' else b''
                self.assertEqual(retained.read_bytes(), expected)
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'failed')
                self.assertEqual(report['cameras']['cam7']['saved'], 1)
                self.assertEqual(len(_rows(writer.folder)), 1)

    def test_replacement_support_is_required_before_capture(self):
        plan = self.plan()
        replace = '_replace_windows' if os.name == 'nt' else '_exchange_outputs'
        error = OSError(errno.ENOTSUP, 'Volume cannot replace metadata')
        with patch.object(store, replace, side_effect=error):
            with self.assertRaisesRegex(OSError, 'cannot replace metadata'):
                DatasetWriter(plan, self.roots)

            (folder,) = self.runs.iterdir()
            self.assertFalse((folder / 'run.yaml').exists())
            report = recover_run(folder)

        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(folder), [])

    def test_recovery_before_first_snapshot_write(self):
        self.plan()
        folder = self.interrupt_capture('before_snapshot_write', 'Per camera')
        self.assertFalse((folder / 'experiment.yaml').exists())
        (staged,) = folder.glob('.write-experiment-*')

        report = recover_run(folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertIsNone(report['experiment'])
        self.assertIsNone(report['image_layout'])
        self.assertIsNone(report['samples'])
        self.assertEqual(report['cameras'], {})
        self.assertEqual(report['temporary_files'], [staged.name])
        self.assertEqual(_rows(folder), [])

        self.assertEqual(recover_run(folder), report)
        self.assertEqual(staged.read_bytes(), b'')

    def test_allocation_recovered_before_writer_lock_is_preserved(self):
        allocate = dataset.allocate_run_directory

        def recover_before_lock(parent, identity):
            folder = allocate(parent, identity)
            recover_run(folder)
            return folder

        with patch.object(dataset, 'allocate_run_directory', recover_before_lock):
            with self.assertRaises(FileExistsError):
                self.writer()

        (folder,) = self.runs.iterdir()
        self.assertFalse((folder / 'experiment.yaml').exists())
        self.assertEqual(recover_run(folder)['outcome'], 'interrupted')
        self.assertEqual(_rows(folder), [])

    def test_stalled_pixel_copy_respects_capacity_order_and_drain_deadline(self):
        self.document['capture']['samples'] = 2
        writer = self.writer(queue_size=1)
        started = threading.Event()
        release = threading.Event()
        drained = threading.Event()
        errors = []

        class StalledArray(np.ndarray):
            def copy(self):
                started.set()
                if not release.wait(10):
                    raise TimeoutError('The adapter buffer was never released.')
                return np.array(self)

        first = np.array([[31]], dtype=np.uint8).view(StalledArray)

        def submit_first():
            try:
                writer.submit('cam7', first)
            except Exception as error:
                errors.append(error)

        def finish_while_copying():
            try:
                writer.finish('success', timeout=0)
            except TimeoutError:
                drained.set()

        receipt = threading.Thread(target=submit_first)
        finisher = threading.Thread(target=finish_while_copying)
        receipt.start()
        try:
            self.assertTrue(started.wait(10))
            deadline = time.monotonic() + 5
            while writer._queue.qsize() and time.monotonic() < deadline:
                time.sleep(0.005)

            writer.submit('cam7', np.array([[72]], dtype=np.uint8))
            with self.assertRaisesRegex(DatasetWriteError, 'queue is full'):
                writer.submit('cam7', first)

            finisher.start()
            self.assertTrue(drained.wait(1))
        finally:
            release.set()
            receipt.join(10)
            if finisher.ident is not None:
                finisher.join(10)

        self.assertEqual(errors, [])
        first.fill(0)
        with self.assertRaises(DatasetWriteError):
            _finish(writer)

        rows = _rows(writer.folder)
        self.assertEqual([row['acquisition_order'] for row in rows], ['1', '2'])
        for row, value in zip(rows, (31, 72), strict=True):
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], value)

    def test_oversized_legacy_evidence_leaves_other_receipts_readable(self):
        self.document['capture']['samples'] = 2
        writer = self.writer()
        pixels = np.array([[21]], dtype=np.uint8)
        writer.submit('cam7', pixels)
        writer.submit('cam7', pixels)
        with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
            with self.assertRaises(OSError):
                _finish(writer)

        bad, good = _rows(writer.folder)
        image = writer.folder / bad['path']
        evidence = 'x' * 131_073
        _edit_frame_metadata(image, {'pairing_evidence': evidence})
        original = image.read_bytes()

        report = recover_run(writer.folder)
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(_rows(writer.folder), [good])
        (issue,) = report['index_issues']
        self.assertIn(bad['path'], issue)
        self.assertIn('CSV field size', issue)
        self.assertEqual(image.read_bytes(), original)

    def test_metadata_and_pixels_share_the_open_tiff(self):
        writer = self.writer()
        other = self.writer()
        other.submit('cam7', np.array([[97]], dtype=np.uint8))
        _finish(other)
        (row,) = _rows(other.folder)
        source = other.folder / row['path']
        path = writer.folder / row['path']

        immeta = iio.immeta
        imread = iio.imread
        open_path = Path.open
        displaced = False
        decoded = []

        def open_for_read(entry, mode='r', *args, **options):
            if os.name == 'nt' and entry == path and mode == 'rb':
                # Simulate a reader on storage that permits open-file renames.
                handle = _winapi.CreateFile(
                    str(entry),
                    0x80000000,  # GENERIC_READ
                    7,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
                    0,
                    _winapi.OPEN_EXISTING,
                    0,
                    0,
                )
                descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
                return os.fdopen(descriptor, mode)
            return open_path(entry, mode, *args, **options)

        def move_after_metadata(stream, **options):
            nonlocal displaced
            tags = immeta(stream, **options)
            if not displaced:
                path.rename(writer.folder / 'original.tif')
                source.rename(path)
                displaced = True
            return tags

        def decode(stream, **options):
            pixels = imread(stream, **options)
            decoded.append(int(pixels[0, 0]))
            return pixels

        writer.submit('cam7', np.array([[38]], dtype=np.uint8))
        with (
            patch.object(Path, 'open', open_for_read),
            patch.object(iio, 'immeta', move_after_metadata),
            patch.object(iio, 'imread', decode),
        ):
            with self.assertRaisesRegex(DatasetWriteError, 'changed during verification'):
                _finish(writer)

        self.assertEqual(decoded, [38])
        self.assertEqual(imread(path, plugin='pillow')[0, 0], 97)
        report = yaml.safe_load((writer.folder / 'run.yaml').read_bytes())
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(_rows(writer.folder), [])

    def test_snapshot_and_earlier_frame_must_survive_last_decode(self):
        self.document['capture']['samples'] = 2
        for name in ('experiment.yaml', 'images/cam7/frame_000001.tif'):
            with self.subTest(name=name):
                writer = self.writer()
                displaced = writer.folder / name
                read_frame = dataset._read_frame

                def read_then_move(path, *args, **options):
                    receipt = read_frame(path, *args, **options)
                    if path.name == 'frame_000002.tif' and displaced.exists():
                        displaced.rename(writer.folder / 'displaced')
                    return receipt

                with patch.object(dataset, '_read_frame', read_then_move):
                    for value in (16, 32):
                        writer.submit('cam7', np.array([[value]], dtype=np.uint8))
                    with self.assertRaises(DatasetWriteError):
                        _finish(writer)

                report = yaml.safe_load((writer.folder / 'run.yaml').read_bytes())
                self.assertEqual(report['outcome'], 'failed')
                self.assertEqual(len(_rows(writer.folder)), 2 if name == 'experiment.yaml' else 1)

    def test_unique_runs_and_rechecked_destination(self):
        first = self.writer()
        second = self.writer()
        self.assertNotEqual(first.folder, second.folder)
        self.assertEqual(first.folder.parent, self.runs)

        with self.assertRaises(Timeout):
            recover_run(first.folder)
        self.assertEqual(first.finish('aborted', cause='Operator stop')['outcome'], 'aborted')
        self.assertEqual(_finish(second)['outcome'], 'failed')

        other = self.root / 'other'
        (other / 'runs').mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'destination changed'):
            DatasetWriter(self.plan(), {'projects': other})
        self.assertEqual(list((other / 'runs').iterdir()), [])

    def test_allocation_rejects_a_parent_replaced_after_validation(self):
        plan = self.plan()
        parked = self.root / 'original-destination'
        validate = dataset.capture_destination

        def validate_then_replace(*args):
            selected = validate(*args)
            selected.rename(parked)
            selected.mkdir()
            return selected

        with patch.object(dataset, 'capture_destination', validate_then_replace):
            with self.assertRaisesRegex(OSError, 'directory changed'):
                DatasetWriter(plan, self.roots)

        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(list(parked.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'Requires POSIX directory permissions.')
    def test_write_and_search_permissions_allow_allocation(self):
        self.runs.chmod(0o300)
        self.addCleanup(self.runs.chmod, 0o700)
        if os.access(self.runs, os.R_OK):
            self.skipTest('Requires an unprivileged capture account.')

        writer = self.writer()
        writer.submit('cam7', np.array([[37]], dtype=np.uint8))
        self.assertEqual(_finish(writer)['outcome'], 'success')

    def test_pair_identity_and_two_camera_layouts(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        self.add_second_camera()

        image = np.zeros((2, 2), dtype=np.uint8)
        for layout in ('Per camera', 'Single folder'):
            with self.subTest(layout=layout):
                writer = self.writer(image_layout=layout)
                for role, frame_id in (('B', 8), ('A', 9)):
                    for alias in ('cam0', 'cam7'):
                        writer.submit(
                            alias,
                            image,
                            sample=1,
                            exposure=role,
                            verified=True,
                            pairing_evidence=f'Qualified trigger, edge {frame_id}',
                            device_frame_id=frame_id,
                            device_timestamp_ticks=52,
                            host_timestamp_ns=83,
                        )

                events = {'cam0': {'event_support': True, 'events': {'overtrigger': 0}}}
                report = _finish(writer, camera_events=events)
                self.assertEqual(report['outcome'], 'success')
                self.assertEqual(report['host']['platform'], sys.platform)
                self.assertTrue(report['host']['name'])
                self.assertEqual(report['programmed_timing']['programmed_ab_spacing_us'], 400)
                self.assertEqual(report['cameras']['cam0']['exposure_us'], 300)
                self.assertEqual(report['first_device_state'], 'RUNNING')
                self.assertEqual(report['last_device_state'], 'IDLE')
                self.assertEqual(report['started_at'], START)
                self.assertEqual(report['cameras']['cam0']['events'], {'overtrigger': 0})
                self.assertIsNone(report['cameras']['cam7']['event_support'])

                rows = _rows(writer.folder)
                self.assertEqual(len(rows), 4)
                for row in rows:
                    role = row['exposure']
                    filename = f'pair_000001_{role.lower()}.tif'
                    alias = row['camera']
                    separator = '_' if layout == 'Single folder' else '/'
                    self.assertEqual(row['path'], f'images/{alias}{separator}{filename}')
                    self.assertTrue((writer.folder / row['path']).is_file())
                    self.assertEqual(row['serial'], 'second' if alias == 'cam0' else '40192001')
                    self.assertEqual(row['device_timestamp_ticks'], '52')
                    self.assertEqual(row['host_timestamp_ns'], '83')
                    self.assertEqual(row['pairing'], 'verified')
                    self.assertEqual(row['acquisition_order'], '1' if role == 'B' else '2')
                    evidence = f"Qualified trigger, edge {row['device_frame_id']}"
                    self.assertEqual(row['pairing_evidence'], evidence)

    def test_uncertain_labels_are_preserved_and_disqualify_success(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        image = np.zeros((1, 1), dtype=np.uint8)
        writer.submit('cam7', image, sample=1, exposure='A', device_frame_id=100)
        writer.submit(
            'cam7',
            image,
            sample=2,
            exposure='B',
            verified=True,
            device_frame_id=101,
        )

        report = _finish(writer)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['unpaired'], 2)
        for order, row in enumerate(_rows(writer.folder), 1):
            self.assertEqual(row['path'], f'images/cam7/unpaired_{order:06d}.tif')
            self.assertEqual(row['sample'], '')
            self.assertEqual(row['exposure'], '')
            self.assertEqual(row['pairing'], 'unpaired')

    def test_colliding_path_preserves_original_and_reports_failure(self):
        writer = self.writer()
        previous = writer.folder / 'images/cam7/frame_000001.tif'
        previous.write_bytes(b'existing file')

        writer.submit('cam7', np.full((1, 1), 129, dtype=np.uint8), sample=1)
        with self.assertRaises(DatasetWriteError) as failure:
            _finish(writer)
        self.assertIsInstance(failure.exception.__cause__, FileExistsError)
        self.assertEqual(previous.read_bytes(), b'existing file')

        (row,) = _rows(writer.folder)
        self.assertEqual(row['path'], 'images/cam7/received_000001.tif')
        self.assertEqual(row['sample'], '')
        pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
        self.assertEqual(pixels[0, 0], 129)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertIn(
            'A file already occupies images/cam7/frame_000001.tif.',
            report['causes'],
        )
        self.assertEqual(
            report['path_collisions'],
            {row['path']: 'images/cam7/frame_000001.tif'},
        )
        camera = report['cameras']['cam7']
        self.assertEqual(camera['received'], 1)
        self.assertEqual(camera['saved'], 1)

    def test_duplicate_verified_role_keeps_both_images(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        for value in (10, 80):
            writer.submit(
                'cam7',
                np.full((1, 1), value, dtype=np.uint8),
                sample=1,
                exposure='A',
                verified=True,
            )

        with self.assertRaises(DatasetWriteError) as failure:
            _finish(writer)
        self.assertIsInstance(failure.exception.__cause__, FileExistsError)
        rows = _rows(writer.folder)
        self.assertEqual([row['pairing'] for row in rows], ['verified', 'unpaired'])
        for row, value in zip(rows, (10, 80), strict=True):
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], value)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        collisions = {rows[1]['path']: rows[0]['path']}
        self.assertEqual(report['path_collisions'], collisions)

    def test_recovery_identifies_the_disputed_pair_after_index_loss(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer(image_layout='Single folder')
        for exposure, value in (('A', 45), ('B', 52), ('A', 71)):
            writer.submit(
                'cam7',
                np.full((1, 1), value, dtype=np.uint8),
                sample=1,
                exposure=exposure,
                verified=True,
            )

        error = OSError('Report write failed')
        with patch.object(store, '_replace_owned', side_effect=error):
            with self.assertRaisesRegex(OSError, 'Report write failed'):
                _finish(writer)
        (writer.folder / 'frames.csv').write_bytes(b'partial index')

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 3)
        disputed = 'images/cam7_pair_000001_a.tif'
        alternate = 'images/cam7_unpaired_000003.tif'
        self.assertEqual(report['path_collisions'], {alternate: disputed})

        expected = {
            '1': ('verified', 45),
            '2': ('verified', 52),
            '3': ('unpaired', 71),
        }
        for row in _rows(writer.folder):
            pairing, value = expected.pop(row['acquisition_order'])
            self.assertEqual(row['pairing'], pairing)
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], value)
        self.assertEqual(expected, {})

        self.assertEqual(recover_run(writer.folder), report)
        self.assertEqual(len(_rows(writer.folder)), 3)

    def test_file_identity_error_after_encoding_retains_complete_staged_pixels(self):
        writer = self.writer()
        pixels = np.array([[0, 71, 255]], dtype=np.uint8)
        encode = iio.imwrite
        fstat = os.fstat
        encoded_descriptor = None

        def encode_frame(output, image, **options):
            nonlocal encoded_descriptor
            encode(output, image, **options)
            encoded_descriptor = output.fileno()

        def fail_identity_once(descriptor):
            nonlocal encoded_descriptor
            if descriptor == encoded_descriptor:
                encoded_descriptor = None
                raise OSError('Cannot identify the encoded TIFF')
            return fstat(descriptor)

        with (
            patch.object(iio, 'imwrite', encode_frame),
            patch.object(os, 'fstat', fail_identity_once),
        ):
            writer.submit('cam7', pixels)
            with self.assertRaisesRegex(DatasetWriteError, 'identify the encoded TIFF'):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(writer.folder), [])
        (sibling,) = report['staged_frames']
        restored = iio.imread(writer.folder / sibling, plugin='pillow')
        np.testing.assert_array_equal(restored, pixels)

    def test_sync_failure_retains_the_encoded_tiff(self):
        writer = self.writer()
        sync = os.fsync
        failure = OSError(errno.EIO, 'Could not sync encoded TIFF')
        failed = threading.Event()

        def fail_first_sync(descriptor):
            if not failed.is_set():
                failed.set()
                raise failure
            sync(descriptor)

        with patch.object(os, 'fsync', fail_first_sync):
            writer.submit('cam7', np.full((1, 1), 214, dtype=np.uint8))
            with self.assertRaises(DatasetWriteError) as raised:
                _finish(writer)

        self.assertIs(raised.exception.__cause__, failure)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(writer.folder), [])
        (sibling,) = report['temporary_files']
        pixels = iio.imread(writer.folder / sibling, plugin='pillow')
        self.assertEqual(pixels[0, 0], 214)

    def test_flushed_tiff_survives_rejected_publication(self):
        writer = self.writer()
        publish = 'rename' if os.name == 'nt' else 'link'
        error = OSError(errno.EPERM, 'Storage rejected publication')
        original = getattr(os, publish)

        def reject_frame(staged, path, **options):
            if path.suffix == '.tif':
                raise error
            original(staged, path, **options)

        with patch.object(os, publish, reject_frame):
            writer.submit('cam7', np.full((1, 1), 217, dtype=np.uint8))
            with self.assertRaises(DatasetWriteError) as failure:
                _finish(writer)

        self.assertIs(failure.exception.__cause__, error)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(writer.folder), [])
        (temporary,) = report['temporary_files']
        staged = report['staged_frames'][temporary]
        self.assertEqual(staged['camera'], 'cam7')
        self.assertEqual(staged['acquisition_order'], 1)
        pixels = iio.imread(writer.folder / temporary, plugin='pillow')
        self.assertEqual(pixels[0, 0], 217)

    def test_restart_retains_disputed_role_when_alternate_encoding_fails(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        occupant = writer.folder / 'images/cam7/pair_000001_a.tif'
        occupant.write_bytes(b'previous file')
        save = iio.imwrite

        def fail_alternate(output, image, **options):
            if 'collision' in json.loads(options['tiffinfo'][270]):
                raise ValueError('Alternate TIFF encoding failed')
            save(output, image, **options)

        write_yaml = dataset._write_yaml

        def fail_final_report(path, document, identity, **options):
            if document['outcome'] != 'in_progress':
                raise OSError('Report full')
            return write_yaml(path, document, identity, **options)

        with (
            patch.object(iio, 'imwrite', fail_alternate),
            patch.object(dataset, '_write_yaml', fail_final_report),
        ):
            for role, value in (('B', 50), ('A', 75)):
                writer.submit(
                    'cam7',
                    np.full((1, 1), value, dtype=np.uint8),
                    sample=1,
                    exposure=role,
                    verified=True,
                )
            with self.assertRaisesRegex(OSError, 'Report full'):
                _finish(writer)

        checkpoint = yaml.safe_load((writer.folder / 'run.yaml').read_text('utf-8'))
        occupied = 'images/cam7/pair_000001_a.tif'
        self.assertEqual(checkpoint['outcome'], 'in_progress')
        self.assertEqual(checkpoint['disputed_claims'][occupied]['exposure'], 'A')

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(occupant.read_bytes(), b'previous file')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(report['cameras']['cam7']['received'], 2)
        self.assertEqual(
            report['disputed_claims'],
            {occupied: {'camera': 'cam7', 'sample': 1, 'exposure': 'A'}},
        )
        (temporary,) = report['temporary_files']
        pixels = iio.imread(writer.folder / temporary, plugin='pillow')
        self.assertEqual(pixels[0, 0], 75)
        self.assertEqual(recover_run(writer.folder), report)

    def test_duplicate_claim_survives_failure_on_its_first_encode(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        encode = iio.imwrite
        failure = ValueError('Duplicate frame could not be encoded')
        report_path = writer.folder / 'run.yaml'
        checkpoints = []

        def encode_originals(output, image, **options):
            if image[0, 0] == 3:
                checkpoints.append(yaml.safe_load(report_path.read_bytes()))
                raise failure
            encode(output, image, **options)

        with patch.object(iio, 'imwrite', encode_originals):
            for value, role in enumerate(('A', 'B', 'A'), 1):
                writer.submit(
                    'cam7',
                    np.full((1, 1), value, dtype=np.uint8),
                    sample=1,
                    exposure=role,
                    verified=True,
                )

            with self.assertRaises(DatasetWriteError) as raised:
                _finish(writer)

        self.assertIs(raised.exception.__cause__, failure)
        report = recover_run(writer.folder)
        claim = {'camera': 'cam7', 'sample': 1, 'exposure': 'A'}
        dispute = {'images/cam7/pair_000001_a.tif': claim}
        (checkpoint,) = checkpoints
        self.assertEqual(checkpoint['disputed_claims'], dispute)
        self.assertEqual(report['disputed_claims'], dispute)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        self.assertEqual([row['exposure'] for row in _rows(writer.folder)], ['A', 'B'])

    def test_occupied_alternate_and_subsequent_camera_frame_survive(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        self.add_second_camera()

        writer = self.writer(image_layout='Single folder')
        images = writer.folder / 'images'
        existing = images / 'cam7_unpaired_000002.tif'
        existing.write_bytes(b'existing file')
        indexed = threading.Event()
        save = writer._save

        def signal_indexed(row, image, *, duplicate):
            save(row, image, duplicate=duplicate)
            if row['acquisition_order'] == 2:
                indexed.set()

        with patch.object(writer, '_save', signal_indexed):
            for value in (31, 59):
                writer.submit(
                    'cam7',
                    np.full((1, 1), value, dtype=np.uint8),
                    sample=1,
                    exposure='A',
                    verified=True,
                )
            self.assertTrue(indexed.wait(10))
            with self.assertRaises(DatasetWriteError):
                writer.check()

            writer.submit(
                'cam0',
                np.full((1, 1), 71, dtype=np.uint8),
                sample=1,
                exposure='B',
                verified=True,
            )
            with patch.object(store, '_replace_owned', side_effect=OSError('Final report failed')):
                with self.assertRaisesRegex(OSError, 'Final report failed'):
                    _finish(writer)

        report = recover_run(writer.folder)
        occupied = 'images/cam7_pair_000001_a.tif'
        alternate = 'images/cam7_unpaired_000002_1.tif'
        self.assertEqual(report['path_collisions'], {alternate: occupied})
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        self.assertEqual(report['cameras']['cam0']['saved'], 1)
        self.assertEqual(existing.read_bytes(), b'existing file')
        expected = {occupied: 31, alternate: 59, 'images/cam0_pair_000001_b.tif': 71}
        for row in _rows(writer.folder):
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], expected.pop(row['path']))
        self.assertEqual(expected, {})

    def test_recovery_withholds_every_conflicting_acquisition_order(self):
        self.document['capture'].update(mode='double_exposure_ab', samples=2)
        writer = self.writer()
        for sample, role in ((1, 'A'), (1, 'B'), (2, 'A')):
            writer.submit(
                'cam7',
                np.zeros((1, 1), dtype=np.uint8),
                sample=sample,
                exposure=role,
                verified=True,
            )

        with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
            with self.assertRaisesRegex(OSError, 'Report full'):
                _finish(writer)
        folder = writer.folder
        initial = (folder / 'run.yaml').read_bytes()
        first, second, unaffected = _rows(folder)
        _edit_frame_metadata(folder / second['path'], {'acquisition_order': 1})

        iterdir = Path.iterdir
        for reverse in (False, True):

            def scan(directory):
                return iter(sorted(iterdir(directory), reverse=reverse))

            (folder / 'run.yaml').write_bytes(initial)
            with patch.object(Path, 'iterdir', scan):
                report = recover_run(folder)
            self.assertEqual(report['outcome'], 'interrupted')
            self.assertEqual(report['cameras']['cam7']['saved'], 1)
            self.assertEqual(_rows(folder), [unaffected])
            conflicts = [issue.split(':')[0] for issue in report['index_issues']]
            self.assertEqual(conflicts, sorted([first['path'], second['path']]))
            self.assertTrue(all((folder / name).is_file() for name in conflicts))

    def test_oversized_image_is_rejected_before_it_can_be_published(self):
        writer = self.writer()
        image = np.zeros((2, 3), dtype=np.uint8)
        with patch.object(Image, 'MAX_IMAGE_PIXELS', 2):
            with self.assertRaisesRegex(DatasetWriteError, 'pixel limit'):
                writer.submit('cam7', image)
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(list((writer.folder / 'images/cam7').iterdir()), [])

    def test_invalid_utf8_cannot_block_indexing_other_images(self):
        writer = self.writer()
        image = np.zeros((1, 1), dtype=np.uint8)
        invalid = chr(0xD800)
        with self.assertRaises(DatasetWriteError) as failure:
            writer.submit('cam7', image, pairing_evidence=invalid)
        self.assertIsInstance(failure.exception.__cause__, UnicodeEncodeError)
        with self.assertRaises(DatasetWriteError):
            _finish(writer)
        self.assertEqual(_rows(writer.folder), [])

        self.document['capture']['samples'] = 2
        writer = self.writer()
        writer.submit('cam7', image)
        writer.submit('cam7', image)
        with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
            with self.assertRaisesRegex(OSError, 'Report full'):
                _finish(writer)

        bad, good = _rows(writer.folder)
        _edit_frame_metadata(writer.folder / bad['path'], {'pairing_evidence': invalid})
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(_rows(writer.folder), [good])
        self.assertIn(bad['path'], report['index_issues'][0])

    def test_final_publication_rejects_another_run_directory(self):
        writer = self.writer()
        other = self.writer()
        other.finish('aborted', cause='Different run')
        path = other.folder / 'run.yaml'
        previous = path.read_bytes()
        write_yaml = dataset._write_yaml

        def redirect_report(original, document, identity, **options):
            return write_yaml(path, document, identity, **options)

        with patch.object(dataset, '_write_yaml', redirect_report):
            with self.assertRaisesRegex(OSError, 'directory changed'):
                writer.finish('aborted')

        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(recover_run(writer.folder)['outcome'], 'interrupted')

    def test_completed_run_displaced_into_new_allocation_survives_intact(self):
        existing = self.writer()
        existing.submit('cam7', np.full((1, 1), 115, dtype=np.uint8))
        _finish(existing)

        def contents(folder):
            return {
                entry.relative_to(folder): entry.read_bytes()
                for entry in folder.rglob('*')
                if entry.is_file()
            }

        original = contents(existing.folder)
        allocate = dataset.allocate_run_directory
        moved = []

        def allocate_then_swap(parent, identity):
            folder = allocate(parent, identity)
            folder.rmdir()
            existing.folder.rename(folder)
            moved.append(folder)
            return folder

        plan = self.plan()
        with patch.object(dataset, 'allocate_run_directory', allocate_then_swap):
            with self.assertRaises(FileExistsError):
                DatasetWriter(plan, self.roots)

        (folder,) = moved
        self.assertEqual(contents(folder), original)

    def test_directory_replacement_cannot_modify_another_runs_index(self):
        for boundary in ('create', 'stage', 'append'):
            with self.subTest(boundary=boundary):
                other = self.writer()
                other.submit('cam7', np.full((1, 1), 19, dtype=np.uint8))
                _finish(other)
                previous = (other.folder / 'frames.csv').read_bytes()
                images = {
                    path.name: path.read_bytes()
                    for path in (other.folder / 'images/cam7').iterdir()
                }
                displaced = self.runs / f'displaced-{boundary}'
                replaced = []

                def replace_directory(folder):
                    folder.rename(displaced)
                    other.folder.rename(folder)
                    replaced.append(folder)

                write_yaml = dataset._write_yaml

                def write_then_move(path, document, identity, **options):
                    version = write_yaml(path, document, identity, **options)
                    if boundary == 'create' and path.name == 'experiment.yaml':
                        replace_directory(path.parent)
                    return version

                atomic_output = dataset.atomic_output

                def stage_frame(path, **options):
                    if boundary == 'stage' and path.suffix == '.tif':
                        replace_directory(path.parents[2])
                    return atomic_output(path, **options)

                publish = DatasetWriter._publish

                def publish_then_move(writer, row, image):
                    publish(writer, row, image)
                    if boundary == 'append':
                        replace_directory(writer.folder)

                # A separate lock location permits the directory move on NTFS.
                lock = FileLock(self.root / 'test-writer.lock')
                with (
                    patch.object(dataset, '_run_lock', return_value=lock),
                    patch.object(dataset, '_write_yaml', write_then_move),
                    patch.object(dataset, 'atomic_output', stage_frame),
                    patch.object(DatasetWriter, '_publish', publish_then_move),
                ):
                    with self.assertRaisesRegex(OSError, 'directory changed'):
                        writer = self.writer()
                        writer.submit('cam7', np.full((1, 1), 41, dtype=np.uint8))
                        _finish(writer)

                (folder,) = replaced
                self.assertEqual((folder / 'frames.csv').read_bytes(), previous)
                contents = {
                    path.name: path.read_bytes()
                    for path in (folder / 'images/cam7').iterdir()
                }
                self.assertEqual(contents, images)
                if boundary in ('stage', 'append'):
                    report = recover_run(displaced)
                    self.assertEqual(report['outcome'], 'interrupted')
                    self.assertEqual(report['cameras']['cam7']['saved'], int(boundary == 'append'))

    def test_replaced_image_directory_cannot_yield_a_successful_run(self):
        for more_frames in (True, False):
            with self.subTest(more_frames=more_frames):
                self.document['capture']['samples'] = 2 if more_frames else 1
                writer = self.writer()
                indexed = threading.Event()
                save = writer._save

                def signal_indexed(*args, **kwargs):
                    save(*args, **kwargs)
                    indexed.set()

                with patch.object(writer, '_save', signal_indexed):
                    writer.submit('cam7', np.full((1, 1), 37, dtype=np.uint8))
                    self.assertTrue(indexed.wait(10))

                directory = writer.folder / 'images/cam7'
                moved = writer.folder / 'original-camera'
                directory.rename(moved)
                directory.mkdir()
                if more_frames:
                    writer.submit('cam7', np.full((1, 1), 88, dtype=np.uint8))

                with self.assertRaisesRegex(OSError, 'image directory changed'):
                    _finish(writer)
                current = yaml.safe_load((writer.folder / 'run.yaml').read_bytes())
                self.assertEqual(current['outcome'], 'in_progress')
                self.assertEqual(list(directory.iterdir()), [])
                self.assertEqual(len(_rows(writer.folder)), 1)

                directory.rmdir()
                moved.rename(directory)
                recovered = recover_run(writer.folder)
                self.assertEqual(recovered['outcome'], 'interrupted')
                self.assertEqual(recovered['cameras']['cam7']['saved'], 1)

    def test_other_camera_drains_after_a_frame_rejection(self):
        self.add_second_camera()
        for failure in ('metadata', 'encoder', 'staging'):
            with self.subTest(failure=failure):
                writer = self.writer()
                encode = iio.imwrite
                image = np.full((1, 1), 19, dtype=np.uint8)

                def reject_one(output, frame, **options):
                    if failure == 'encoder' and frame[0, 0] == 19:
                        raise OSError(errno.EINVAL, 'Encoder rejected these samples')
                    encode(output, frame, **options)

                atomic_output = dataset.atomic_output

                def stage(path, **options):
                    if failure == 'staging' and path.parent.name == 'cam7':
                        raise PermissionError('Camera directory is read-only')
                    return atomic_output(path, **options)

                with (
                    patch.object(iio, 'imwrite', reject_one),
                    patch.object(dataset, 'atomic_output', stage),
                ):
                    if failure == 'metadata':
                        with self.assertRaises(DatasetWriteError):
                            writer.submit('cam7', image, pairing_evidence=chr(0xD800))
                    else:
                        writer.submit('cam7', image)

                    deadline = time.monotonic() + 10
                    with self.assertRaises(DatasetWriteError) as original:
                        while time.monotonic() < deadline:
                            writer.check()
                            time.sleep(0.005)

                    writer.submit('cam0', np.full((1, 1), 91, dtype=np.uint8))
                    with self.assertRaises(DatasetWriteError) as final:
                        _finish(writer)

                self.assertIs(final.exception.__cause__, original.exception.__cause__)
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'failed')
                self.assertEqual(report['cameras']['cam7']['saved'], 0)
                self.assertEqual(report['cameras']['cam0']['saved'], 1)
                (row,) = _rows(writer.folder)
                self.assertEqual(row['camera'], 'cam0')
                pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
                self.assertEqual(pixels[0, 0], 91)

    def test_capacity_and_encoding_errors_surface_after_drain(self):
        for error in (OSError(errno.ENOSPC, 'Disk full'), ValueError('TIFF encoder failed')):
            with self.subTest(error=error):
                writer = self.writer()
                with patch.object(iio, 'imwrite', side_effect=error):
                    writer.submit('cam7', np.zeros((1, 2), dtype=np.uint8))
                    with self.assertRaises(DatasetWriteError) as failure:
                        _finish(writer)

                self.assertIs(failure.exception.__cause__, error)
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'failed')
                self.assertEqual(report['cameras']['cam7']['saved'], 0)
                self.assertIn(str(error), report['causes'])
                self.assertEqual(list((writer.folder / 'images/cam7').iterdir()), [])

    def test_queue_overflow_drains_accepted_frames(self):
        self.document['capture']['samples'] = 4
        writer = self.writer(queue_size=1)
        encoding = threading.Event()
        release = threading.Event()
        capacity_returned = threading.Event()
        save = iio.imwrite

        def wait_then_save(output, image, **kwargs):
            encoding.set()
            if not release.wait(10):
                raise TimeoutError('The queue test did not release the encoder.')
            if image[0, 0] == 2:
                capacity_returned.set()
            save(output, image, **kwargs)

        image = np.zeros((1, 1), dtype=np.uint8)
        with patch.object(iio, 'imwrite', wait_then_save):
            try:
                writer.submit('cam7', image)
                self.assertTrue(encoding.wait(10))
                writer.submit('cam7', np.full((1, 1), 2, dtype=np.uint8))
                with self.assertRaisesRegex(DatasetWriteError, 'queue is full'):
                    writer.submit('cam7', image)
                with self.assertRaises(DatasetWriteError):
                    writer.check()
            finally:
                release.set()

            self.assertTrue(capacity_returned.wait(10))
            writer.submit('cam7', np.full((1, 1), 4, dtype=np.uint8))
            with self.assertRaisesRegex(DatasetWriteError, 'queue is full'):
                writer.check()
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        rows = _rows(writer.folder)
        self.assertEqual([row['acquisition_order'] for row in rows], ['1', '2', '4'])
        pixels = iio.imread(writer.folder / rows[-1]['path'], plugin='pillow')
        self.assertEqual(pixels[0, 0], 4)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        camera = report['cameras']['cam7']
        self.assertEqual((camera['received'], camera['saved']), (4, 3))

    def test_repeated_role_is_unpaired_when_first_receipt_overflowed(self):
        self.document['capture'].update(mode='double_exposure_ab', samples=2)
        writer = self.writer(queue_size=1)
        encoding = threading.Event()
        release = threading.Event()
        space = threading.Event()
        encode = iio.imwrite

        def wait_for_overflow(output, image, **options):
            if image[0, 0] == 1:
                encoding.set()
                if not release.wait(10):
                    raise TimeoutError('The encoder was never released.')
            else:
                space.set()
            encode(output, image, **options)

        def submit(value, sample, role):
            writer.submit(
                'cam7',
                np.full((1, 1), value, dtype=np.uint8),
                sample=sample,
                exposure=role,
                verified=True,
            )

        with patch.object(iio, 'imwrite', wait_for_overflow):
            try:
                submit(1, 1, 'B')
                self.assertTrue(encoding.wait(10))
                submit(2, 2, 'B')
                with self.assertRaisesRegex(DatasetWriteError, 'queue is full'):
                    submit(3, 1, 'A')
            finally:
                release.set()

            self.assertTrue(space.wait(10))
            submit(4, 1, 'A')
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        canonical = 'images/cam7/pair_000001_a.tif'
        self.assertFalse((writer.folder / canonical).exists())
        self.assertEqual(report['disputed_claims'][canonical]['exposure'], 'A')
        self.assertEqual(report['cameras']['cam7']['unpaired'], 1)

        row = _rows(writer.folder)[-1]
        self.assertEqual(row['path'], 'images/cam7/unpaired_000004.tif')
        self.assertEqual((row['pairing'], row['sample'], row['exposure']), ('unpaired', '', ''))
        pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
        self.assertEqual(pixels[0, 0], 4)

    def test_index_failure_allows_other_camera_to_drain_and_rebuilds_both_rows(self):
        self.add_second_camera()
        writer = self.writer()
        open_file = Path.open
        failure = OSError(errno.ENOSPC, 'Cannot append frame index')

        def reject_append(path, mode='r', *args, **kwargs):
            if path.name == 'frames.csv' and mode == 'r+b':
                raise failure
            return open_file(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', reject_append):
            writer.submit('cam7', np.full((1, 1), 51, dtype=np.uint8))
            deadline = time.monotonic() + 10
            with self.assertRaises(DatasetWriteError) as observed:
                while time.monotonic() < deadline:
                    writer.check()
                    time.sleep(0.005)
            self.assertIs(observed.exception.__cause__, failure)

            writer.submit('cam0', np.full((1, 1), 87, dtype=np.uint8))
            with self.assertRaises(DatasetWriteError) as final:
                _finish(writer)

        self.assertIs(final.exception.__cause__, failure)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertIn(str(failure), report['causes'])
        values = {'cam7': 51, 'cam0': 87}
        for row in _rows(writer.folder):
            camera = report['cameras'][row['camera']]
            self.assertEqual((camera['received'], camera['saved']), (1, 1))
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], values.pop(row['camera']))
        self.assertEqual(values, {})

    def test_displaced_index_after_last_append_leaves_report_in_progress(self):
        for replace_index in (False, True):
            with self.subTest(replace_index=replace_index):
                writer = self.writer()
                index = writer.folder / 'frames.csv'
                moved = writer.folder / 'original.csv'
                append = writer._append_index

                def append_then_move(row):
                    append(row)
                    index.rename(moved)
                    if replace_index:
                        index.write_bytes(b'other index')

                with patch.object(writer, '_append_index', append_then_move):
                    writer.submit('cam7', np.full((1, 1), 91, dtype=np.uint8))
                    with self.assertRaises(OSError):
                        _finish(writer)

                current = yaml.safe_load((writer.folder / 'run.yaml').read_bytes())
                self.assertEqual(current['outcome'], 'in_progress')
                if replace_index:
                    self.assertEqual(index.read_bytes(), b'other index')
                else:
                    self.assertFalse(index.exists())

                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['cameras']['cam7']['saved'], 1)
                self.assertEqual(index.read_bytes(), moved.read_bytes())
                self.assertEqual(recover_run(writer.folder), report)
                if replace_index:
                    (retained,) = writer.folder.glob('.retained-frames.csv-*')
                    self.assertEqual(retained.read_bytes(), b'other index')

    def test_displaced_index_during_reconstruction_is_preserved(self):
        for swap_file in (True, False):
            with self.subTest(swap_file=swap_file):
                writer = self.writer()
                path = writer.folder / 'frames.csv'
                read_frame = dataset._read_frame

                def read_then_displace(*args, **options):
                    receipt = read_frame(*args, **options)
                    if swap_file:
                        path.rename(writer.folder / 'torn-index.csv')
                    path.write_bytes(b'another experiment index')
                    return receipt

                with (
                    patch.object(writer, '_append_index', side_effect=OSError('Cannot append')),
                    patch.object(dataset, '_read_frame', read_then_displace),
                ):
                    writer.submit('cam7', np.array([[53]], dtype=np.uint8))
                    with self.assertRaisesRegex(OSError, 'active frames.csv changed'):
                        _finish(writer)

                self.assertEqual(path.read_bytes(), b'another experiment index')
                report = yaml.safe_load((writer.folder / 'run.yaml').read_bytes())
                self.assertEqual(report['outcome'], 'in_progress')
                self.assertTrue((writer.folder / 'images/cam7/frame_000001.tif').is_file())

    def test_timed_out_drain_keeps_report_open_for_retry(self):
        writer = self.writer()
        release = threading.Event()
        original = iio.imwrite

        def blocked_encoder(*args, **kwargs):
            if not release.wait(10):
                raise TimeoutError('The test did not release the encoder.')
            original(*args, **kwargs)

        events = {'cam7': {'event_support': True, 'events': {'overtrigger': 2}}}
        with patch.object(iio, 'imwrite', blocked_encoder):
            writer.submit('cam7', np.zeros((1, 1), dtype=np.uint8))
            try:
                with self.assertRaises(TimeoutError):
                    writer.finish(
                        'aborted',
                        started_at=START,
                        first_device_state='RUNNING',
                        last_device_state='ABORTED',
                        cause='Operator stopped capture',
                        camera_events=events,
                        timeout=0,
                    )
                report = yaml.safe_load((writer.folder / 'run.yaml').read_text('utf-8'))
                self.assertEqual(report['outcome'], 'in_progress')
                with self.assertRaises(Timeout):
                    recover_run(writer.folder)
            finally:
                release.set()
            with self.assertRaisesRegex(DatasetWriteError, 'Timed out draining'):
                writer.finish('aborted')

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'aborted')
        self.assertIn('Operator stopped capture', report['causes'])
        self.assertEqual(report['started_at'], START)
        self.assertEqual(report['first_device_state'], 'RUNNING')
        self.assertEqual(report['last_device_state'], 'ABORTED')
        self.assertTrue(report['cameras']['cam7']['event_support'])
        self.assertEqual(report['cameras']['cam7']['events'], {'overtrigger': 2})
        self.assertEqual(report['cameras']['cam7']['saved'], 1)

    def test_uncertain_publication_is_reconciled_before_final_report(self):
        writer = self.writer()
        publish = 'rename' if os.name == 'nt' else 'link'
        original = getattr(os, publish)

        def fail_after_publication(staged, path, **kwargs):
            original(staged, path, **kwargs)
            if path.suffix == '.tif':
                raise OSError('Publication acknowledgement lost')

        exists = Path.exists

        def stale_lookup(path):
            if path.suffix == '.tif':
                return False
            return exists(path)

        with (
            patch.object(os, publish, fail_after_publication),
            patch.object(Path, 'exists', stale_lookup),
        ):
            writer.submit('cam7', np.zeros((1, 1), dtype=np.uint8))
            with self.assertRaisesRegex(DatasetWriteError, 'acknowledgement'):
                _finish(writer)

        self.assertEqual(len(_rows(writer.folder)), 1)
        report = recover_run(writer.folder)
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(report['outcome'], 'failed')

    def test_committed_publication_reported_as_existing_is_indexed_once(self):
        writer = self.writer()
        publish = 'rename' if os.name == 'nt' else 'link'
        original = getattr(os, publish)

        def publish_then_report_exists(staged, path, **kwargs):
            original(staged, path, **kwargs)
            if path.suffix == '.tif':
                raise FileExistsError(errno.EEXIST, 'Retried publication already exists')

        with patch.object(os, publish, publish_then_report_exists):
            writer.submit('cam7', np.full((1, 1), 27, dtype=np.uint8))
            report = _finish(writer)

        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['path_collisions'], {})
        self.assertEqual(report['disputed_claims'], {})
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        (row,) = _rows(writer.folder)
        (path,) = (writer.folder / 'images/cam7').iterdir()
        self.assertEqual(path, writer.folder / row['path'])
        pixels = iio.imread(path, plugin='pillow')
        self.assertEqual(pixels[0, 0], 27)

    def test_drain_timeout_preserves_a_subsequent_storage_failure(self):
        writer = self.writer()
        release = threading.Event()
        disk_full = OSError(errno.ENOSPC, 'No space for TIFF')

        def fail_after_release(*args, **kwargs):
            if not release.wait(10):
                raise AssertionError('The encoder was never released.')
            raise disk_full

        with patch.object(iio, 'imwrite', fail_after_release):
            writer.submit('cam7', np.zeros((1, 1), dtype=np.uint8))
            try:
                with self.assertRaises(TimeoutError) as timeout:
                    writer.finish('failed', timeout=0)
            finally:
                release.set()

            with self.assertRaises(DatasetWriteError) as raised:
                writer.finish('failed')

        self.assertIs(raised.exception.__cause__, disk_full)
        report = recover_run(writer.folder)
        self.assertIn(str(timeout.exception), report['causes'])
        self.assertIn(str(disk_full), report['causes'])
        self.assertEqual(report['cameras']['cam7']['saved'], 0)

    def test_autocorrelation_and_overtrigger(self):
        self.document['capture'].update(mode='autocorrelation', interframe_us=60)
        writer = self.writer()
        writer.submit('cam7', np.zeros((1, 1), dtype=np.uint8))
        events = {'cam7': {'event_support': True, 'events': {'overtrigger': 1}}}
        report = _finish(writer, camera_events=events)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['mode'], 'autocorrelation')
        self.assertEqual(_rows(writer.folder)[0]['path'], 'images/cam7/frame_000001.tif')

    def test_failed_report_replacement_and_foreign_files(self):
        writer = self.writer(image_layout='Single folder')
        previous = (writer.folder / 'run.yaml').read_bytes()
        replace = store._replace_owned

        def fail_on_report(staged, path, *args):
            if path.name == 'run.yaml':
                raise OSError(errno.ENOSPC, 'Report storage full')
            replace(staged, path, *args)

        writer.submit('cam7', np.zeros((1, 1), dtype=np.uint8))
        with patch.object(store, '_replace_owned', fail_on_report):
            with self.assertRaisesRegex(OSError, 'Report storage full'):
                _finish(writer)
        self.assertEqual((writer.folder / 'run.yaml').read_bytes(), previous)

        foreign = writer.folder / 'images/cam7_frame_000002.tif'
        foreign.write_bytes(b'unrelated file')
        (writer.folder / 'images/unrelated.tif').mkdir()

        nested = writer.folder / 'images/nested.tif'
        depth = sys.getrecursionlimit() + 100
        description = '[' * depth + '0' + ']' * depth
        iio.imwrite(
            nested,
            np.zeros((1, 1), dtype=np.uint8),
            plugin='pillow',
            tiffinfo={270: description},
        )
        (writer.folder / 'frames.csv').write_bytes(b'torn csv')

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(len(report['index_issues']), 3)
        self.assertTrue(any('images/nested.tif' in issue for issue in report['index_issues']))
        self.assertEqual(_rows(writer.folder)[0]['path'], 'images/cam7_frame_000001.tif')
        self.assertEqual(foreign.read_bytes(), b'unrelated file')

    def test_unreadable_sibling_does_not_prevent_recovery_of_published_tiff(self):
        self.plan()
        folder = self.interrupt_capture('before_report', 'Single folder')
        staged = folder / 'images/.frame-denied'
        staged.write_bytes(b'orphan')
        read_frame = dataset._read_frame

        def read_accessible(path, *args, **options):
            if path == staged:
                raise PermissionError(errno.EACCES, 'Cannot read orphan')
            return read_frame(path, *args, **options)

        with patch.object(dataset, '_read_frame', read_accessible):
            report = recover_run(folder)

        self.assertEqual(report['outcome'], 'interrupted')
        self.assertIn('images/.frame-denied', report['temporary_files'])
        (issue,) = report['index_issues']
        self.assertIn('images/.frame-denied', issue)
        self.assertIn('Cannot read orphan', issue)
        self.assertEqual(staged.read_bytes(), b'orphan')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        (row,) = _rows(folder)
        pixels = iio.imread(folder / row['path'], plugin='pillow')
        self.assertEqual(pixels[0, 0], 173)

    def test_copied_staged_tiff_disputes_only_a_different_receipt_or_pixels(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        for changed in (False, True):
            with self.subTest(changed=changed):
                writer = self.writer()
                for role in ('A', 'B'):
                    writer.submit(
                        'cam7',
                        np.full((1, 1), 71, dtype=np.uint8),
                        sample=1,
                        exposure=role,
                        verified=True,
                    )

                with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
                    with self.assertRaisesRegex(OSError, 'Report full'):
                        _finish(writer)

                first, second = _rows(writer.folder)
                path = writer.folder / first['path']
                sibling = path.with_name('.frame-copied')
                sibling.write_bytes(path.read_bytes())
                if changed:
                    description = iio.immeta(path, plugin='pillow')['ImageDescription']
                    pixels = iio.imread(path, plugin='pillow')
                    pixels[0, 0] = 72
                    iio.imwrite(
                        sibling,
                        pixels,
                        plugin='pillow',
                        extension='.tif',
                        compression='raw',
                        tiffinfo={270: description},
                    )

                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['cameras']['cam7']['saved'], 2)
                self.assertEqual(_rows(writer.folder), [first, second])
                disputed = [first['path']] if changed else []
                self.assertEqual(list(report['disputed_claims']), disputed)
                self.assertEqual(recover_run(writer.folder), report)

    def test_recovery_of_older_report_versions(self):
        for version in (1, 2, 3):
            writer = self.writer()
            writer.submit('cam7', np.full((1, 1), 39, dtype=np.uint8))
            with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
                with self.assertRaisesRegex(OSError, 'Report full'):
                    _finish(writer)

            path = writer.folder / 'run.yaml'
            legacy = yaml.safe_load(path.read_text('utf-8'))
            legacy['schema_version'] = version
            if version < 3:
                del legacy['disputed_claims']
            if version == 1:
                del legacy['path_collisions']
            path.write_text(yaml.safe_dump(legacy), encoding='utf-8')

            report = recover_run(writer.folder)
            self.assertEqual(report['schema_version'], version)
            self.assertEqual(report['outcome'], 'interrupted')
            self.assertEqual(report['cameras']['cam7']['saved'], 1)
            (row,) = _rows(writer.folder)
            pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
            self.assertEqual(pixels[0, 0], 39)

    def interrupt_capture(self, point, layout):
        root = Path(tempfile.mkdtemp(dir=self.root))
        runs = root / 'runs'
        runs.mkdir()
        shutil.copyfile(self.root / 'plan.yaml', root / 'plan.yaml')

        crash = subprocess.run(
            [sys.executable, '-B', '-m', 'tests.test_dataset', str(root), point, layout],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(crash.returncode, 78, (point, layout, crash.stderr))

        (folder,) = runs.iterdir()
        return folder

    def interrupt_cases(self, cases):
        with ThreadPoolExecutor(max_workers=3) as workers:
            captures = [
                (case, workers.submit(self.interrupt_capture, *case))
                for case in cases
            ]

            yield from captures

    def test_interrupted_allocation_restores_the_declared_layout(self):
        self.add_second_camera()
        self.plan()

        cases = (
            ('after_snapshot', 'Single folder'),
            ('after_snapshot', 'Per camera'),
            ('after_images', 'Per camera'),
            ('after_first_camera', 'Per camera'),
        )
        for (point, layout), capture in self.interrupt_cases(cases):
            with self.subTest(point=point, layout=layout):
                folder = capture.result()
                snapshot = (folder / 'experiment.yaml').read_bytes()
                self.assertFalse((folder / 'run.yaml').exists())
                if point == 'after_snapshot':
                    self.assertFalse((folder / 'frames.csv').exists())
                if point == 'after_first_camera':
                    self.assertEqual(len(list((folder / 'images').iterdir())), 1)

                report = recover_run(folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['image_layout'], layout)
                self.assertEqual(_rows(folder), [])
                for camera in report['cameras'].values():
                    self.assertEqual((camera['received'], camera['saved']), (0, 0))

                directories = {entry.name for entry in (folder / 'images').iterdir()}
                self.assertEqual(directories, {'cam0', 'cam7'} if layout == 'Per camera' else set())
                self.assertEqual((folder / 'experiment.yaml').read_bytes(), snapshot)
                self.assertEqual(recover_run(folder), report)

    def test_recover_complete_staged_snapshot_before_its_first_publication(self):
        self.plan()
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                folder = self.interrupt_capture('before_snapshot', 'Single folder')
                self.assertFalse((folder / 'experiment.yaml').exists())
                (staged,) = folder.glob('.write-*')
                if legacy:
                    staged = staged.rename(folder / '.write-legacy')

                original = staged.read_bytes()
                report = recover_run(folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['image_layout'], 'Single folder')
                self.assertEqual(report['cameras']['cam7']['saved'], 0)
                self.assertEqual(_rows(folder), [])
                self.assertIn(staged.name, report['temporary_files'])
                self.assertEqual(staged.read_bytes(), original)
                self.assertEqual((folder / 'experiment.yaml').read_bytes(), original)
                self.assertEqual(recover_run(folder), report)

    def test_partial_staged_snapshot_stays_available_for_inspection(self):
        self.plan()
        folder = self.interrupt_capture('before_snapshot', 'Per camera')
        (staged,) = folder.glob('.write-*')
        partial = staged.read_bytes().split(b'sequence:', 1)[0]
        staged.write_bytes(partial)

        with self.assertRaisesRegex(ValueError, 'snapshot is incomplete'):
            recover_run(folder)
        self.assertEqual(staged.read_bytes(), partial)
        self.assertFalse((folder / 'experiment.yaml').exists())
        self.assertFalse((folder / 'run.yaml').exists())

    def test_duplicate_rejected_by_submit_is_disputed_after_restart(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        self.plan()
        folder = self.interrupt_capture('rejected_duplicate', 'Per camera')

        report = recover_run(folder)
        self.assertEqual(report['outcome'], 'interrupted')
        camera = report['cameras']['cam7']
        self.assertEqual((camera['received'], camera['saved']), (4, 2))
        claim = {'camera': 'cam7', 'sample': 1, 'exposure': 'A'}
        self.assertEqual(report['disputed_claims'], {'images/cam7/pair_000001_a.tif': claim})
        self.assertEqual([row['exposure'] for row in _rows(folder)], ['A', 'B'])
        self.assertEqual(recover_run(folder), report)

    def test_recover_receipt_from_interrupted_dispute_checkpoint(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        self.plan()
        folder = self.interrupt_capture('during_dispute_checkpoint', 'Per camera')
        public = folder / 'run.yaml'
        journal = folder / '.previous-run.yaml'
        self.assertTrue(public.is_file())
        self.assertTrue(journal.is_dir())
        predecessor = public if os.name == 'nt' else next(journal.iterdir())
        self.assertEqual(yaml.safe_load(predecessor.read_bytes())['disputed_claims'], {})
        (checkpoint,) = folder.glob('.write-disputes-*')
        self.assertTrue(yaml.safe_load(checkpoint.read_bytes())['disputed_claims'])

        report = recover_run(folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['received'], 3)
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        claim = report['disputed_claims']['images/cam7/pair_000001_a.tif']
        self.assertEqual(claim['exposure'], 'A')
        self.assertEqual([row['exposure'] for row in _rows(folder)], ['A', 'B'])
        self.assertEqual(recover_run(folder), report)

    def test_blocked_checkpoint_respects_drain_timeout(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        pixels = np.zeros((1, 1), dtype=np.uint8)
        writer.submit('cam7', pixels, sample=1, exposure='A', verified=True)

        entered = threading.Event()
        release = threading.Event()
        write_yaml = dataset._write_yaml

        def block_checkpoint(path, document, identity, **options):
            if document['outcome'] == 'in_progress':
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('The test did not release the checkpoint.')
            return write_yaml(path, document, identity, **options)

        def duplicate():
            writer.submit('cam7', pixels, sample=1, exposure='A', verified=True)

        with patch.object(dataset, '_write_yaml', block_checkpoint):
            receipt = threading.Thread(target=duplicate)
            receipt.start()
            try:
                self.assertTrue(entered.wait(10))
                start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    writer.finish('aborted', timeout=0.05)
                self.assertLess(time.monotonic() - start, 1)
                with self.assertRaises(Timeout):
                    recover_run(writer.folder)
            finally:
                release.set()
                receipt.join(10)

            with self.assertRaises(DatasetWriteError):
                writer.finish('aborted')
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'aborted')
        self.assertEqual(report['cameras']['cam7']['saved'], 2)

    def test_recovery_retries_a_transient_read_without_losing_other_rows(self):
        self.add_second_camera()
        writer = self.writer()
        for alias, value in (('cam7', 7), ('cam0', 13)):
            writer.submit(alias, np.array([[value]], dtype=np.uint8))

        with patch.object(dataset, '_write_yaml', side_effect=OSError('Report full')):
            with self.assertRaises(OSError):
                _finish(writer)
        original_rows = sorted(_rows(writer.folder), key=lambda row: row['camera'])
        read_pixels = iio.imread

        def fail_one(source, **options):
            if Path(source.name).parent.name == 'cam0':
                raise PermissionError('Camera TIFF is temporarily busy')
            return read_pixels(source, **options)

        with patch.object(iio, 'imread', fail_one):
            first = recover_run(writer.folder)
        self.assertEqual(first['outcome'], 'interrupted')
        self.assertEqual(_rows(writer.folder), original_rows[1:])
        self.assertEqual(first['cameras']['cam0']['saved'], 0)
        self.assertIn('temporarily busy', first['index_issues'][0])

        second = recover_run(writer.folder)
        self.assertEqual(second['outcome'], 'interrupted')
        self.assertEqual(second['cameras']['cam0']['saved'], 1)
        self.assertEqual(second['cameras']['cam7']['saved'], 1)
        self.assertEqual(second['index_issues'], [])
        self.assertEqual(_rows(writer.folder), original_rows)
        self.assertEqual(recover_run(writer.folder), second)

    def test_recovery_reindexes_a_restored_tiff_once(self):
        self.add_second_camera()
        writer = self.writer()
        for alias, value in (('cam7', 7), ('cam0', 13)):
            writer.submit(alias, np.array([[value]], dtype=np.uint8))

        with patch.object(dataset, '_write_yaml', side_effect=OSError('Report full')):
            with self.assertRaises(OSError):
                _finish(writer)

        first, second = sorted(_rows(writer.folder), key=lambda row: row['camera'])
        image = writer.folder / first['path']
        parked = image.rename(writer.folder / 'parked.tif')
        for _ in range(2):
            report = recover_run(writer.folder)
            self.assertEqual(report['outcome'], 'interrupted')
            self.assertEqual(report['cameras']['cam0']['saved'], 0)
            self.assertEqual(_rows(writer.folder), [second])

        parked.rename(image)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam0']['saved'], 1)
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(_rows(writer.folder), [first, second])
        self.assertEqual(iio.imread(image, plugin='pillow')[0, 0], 13)

        with patch.object(store, '_replace_owned', side_effect=OSError('Read-only archive')):
            self.assertEqual(recover_run(writer.folder), report)
        self.assertEqual(_rows(writer.folder), [first, second])

    def test_recovery_retries_reads_after_losing_the_snapshot(self):
        self.add_second_camera()
        writer = self.writer()
        for alias, value in (('cam0', 15), ('cam7', 27)):
            writer.submit(alias, np.array([[value]], dtype=np.uint8))

        with patch.object(dataset, '_write_yaml', side_effect=OSError('Report full')):
            with self.assertRaises(OSError):
                _finish(writer)

        rows = _rows(writer.folder)
        read_frame = dataset._read_frame

        def read_one_camera(path, *args, **options):
            if path.parent.name == 'cam0':
                raise PermissionError('TIFF is temporarily busy')
            return read_frame(path, *args, **options)

        with patch.object(dataset, '_read_frame', read_one_camera):
            first = recover_run(writer.folder)
        self.assertEqual(first['cameras']['cam0']['saved'], 0)

        snapshot = writer.folder / 'experiment.yaml'
        snapshot.rename(writer.folder / 'displaced-snapshot')
        second = recover_run(writer.folder)
        self.assertEqual(second['outcome'], 'interrupted')
        self.assertEqual(second['cameras']['cam0']['saved'], 1)
        self.assertEqual(second['cameras']['cam7']['saved'], 1)
        self.assertIn('The frozen experiment snapshot is missing.', second['causes'])
        self.assertEqual(_rows(writer.folder), rows)
        self.assertEqual(recover_run(writer.folder), second)

        other = self.writer()
        other.finish('aborted')
        foreign = (other.folder / 'run.yaml').read_bytes()
        report_path = writer.folder / 'run.yaml'
        report_path.write_bytes(foreign)
        with self.assertRaisesRegex(DatasetWriteError, 'Conflicting TIFF run identity'):
            recover_run(writer.folder)
        with self.assertRaisesRegex(DatasetWriteError, 'identify this archived report'):
            dataset.read_run_report(writer.folder)

        self.assertEqual(report_path.read_bytes(), foreign)
        self.assertEqual(_rows(writer.folder), rows)

    def test_same_length_tiff_header_damage_disqualifies_success(self):
        writer = self.writer()
        append = writer._append_index

        def append_then_damage(row):
            append(row)
            path = writer.folder / row['path']
            with path.open('r+b') as image:
                image.write(b'BAD!')

        with patch.object(writer, '_append_index', append_then_damage):
            writer.submit('cam7', np.array([[29]], dtype=np.uint8))
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(writer.folder), [])
        self.assertTrue(any('frame_000001.tif' in issue for issue in report['index_issues']))

    def test_foreign_report_survives_final_publication(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        other = self.writer()
        foreign = (other.folder / 'run.yaml').read_bytes()
        other.finish('aborted', cause='Unrelated run')

        for replace_file in (True, False):
            with self.subTest(replace_file=replace_file):
                writer = self.writer()
                pixels = np.array([[57]], dtype=np.uint8)
                roles = ('A', 'B') if replace_file else ('A', 'B', 'A')
                for role in roles:
                    writer.submit('cam7', pixels, sample=1, exposure=role, verified=True)

                path = writer.folder / 'run.yaml'
                checkpoint = path.read_bytes()
                disputes = yaml.safe_load(checkpoint)['disputed_claims']
                self.assertEqual(bool(disputes), len(roles) == 3)
                if replace_file:
                    path.rename(writer.folder / 'parked-report')
                path.write_bytes(foreign)

                with self.assertRaisesRegex(OSError, 'active run.yaml changed'):
                    _finish(writer)
                self.assertEqual(path.read_bytes(), foreign)

                index = writer.folder / 'frames.csv'
                original_index = index.read_bytes()
                with self.assertRaises(OSError):
                    recover_run(writer.folder)
                self.assertEqual(index.read_bytes(), original_index)
                self.assertEqual(path.read_bytes(), foreign)

                path.write_bytes(checkpoint)
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['cameras']['cam7']['saved'], len(roles))

    def test_foreign_terminal_report_cannot_describe_an_interrupted_run(self):
        writer = self.writer()
        writer.submit('cam7', np.array([[37]], dtype=np.uint8))
        with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
            with self.assertRaises(OSError):
                _finish(writer)

        index = writer.folder / 'frames.csv'
        original = index.read_bytes()
        path = writer.folder / 'run.yaml'
        for outcome in ('aborted', 'failed'):
            with self.subTest(outcome=outcome):
                other = self.writer()
                other.finish(outcome, cause='Different experiment')
                foreign = (other.folder / 'run.yaml').read_bytes()
                path.write_bytes(foreign)

                with self.assertRaisesRegex(OSError, 'another experiment snapshot'):
                    recover_run(writer.folder)
                self.assertEqual(index.read_bytes(), original)
                self.assertEqual(path.read_bytes(), foreign)

    def test_report_remains_readable_during_guarded_publication(self):
        writer = self.writer()
        writer.submit('cam7', np.array([[83]], dtype=np.uint8))
        path = writer.folder / 'run.yaml'
        previous = path.read_bytes()
        paused = threading.Event()
        resume = threading.Event()
        check = store._check_output_version
        calls = 0
        results = []

        def pause_publication(*args):
            nonlocal calls
            check(*args)
            calls += 1
            if calls == 2:
                paused.set()
                if not resume.wait(10):
                    raise TimeoutError('The test did not resume publication.')

        def finalize():
            results.append(_finish(writer))

        with patch.object(store, '_check_output_version', pause_publication):
            publisher = threading.Thread(target=finalize)
            publisher.start()
            try:
                self.assertTrue(paused.wait(10))
                visible = path.read_bytes()
                with self.assertRaises(BlockingIOError):
                    dataset.read_run_report(writer.folder)
            finally:
                resume.set()
                publisher.join(10)

        (final,) = results
        self.assertEqual(final['outcome'], 'success')
        self.assertIn(visible, (previous, path.read_bytes()))
        self.assertEqual(dataset.read_run_report(writer.folder), final)

    def test_reader_rejects_a_proposal_rolled_back_after_reading(self):
        writer = self.writer()
        report = writer.folder / 'run.yaml'
        previous = report.read_bytes()
        writer.submit('cam7', np.array([[83]], dtype=np.uint8))
        _finish(writer)

        # Recreate the two reports a reader can encounter across rollback.
        journal = writer.folder / '.previous-run.yaml'
        journal.mkdir()
        parked = journal / 'predecessor'
        parked.write_bytes(previous)
        lstat = Path.lstat

        def rollback_before_journal_lookup(path):
            if path == journal:
                parked.replace(report)
                journal.rmdir()
            return lstat(path)

        with patch.object(Path, 'lstat', rollback_before_journal_lookup):
            with self.assertRaisesRegex(OSError, 'run.yaml changed'):
                dataset.read_run_report(writer.folder)

        self.assertEqual(report.read_bytes(), previous)
        self.assertEqual(dataset.read_run_report(writer.folder)['outcome'], 'in_progress')

    def test_legacy_snapshot_with_identical_plans_requires_matching_receipts(self):
        self.document['capture']['samples'] = 2
        writer = self.writer()
        other = self.writer()
        snapshot = writer.folder / 'experiment.yaml'
        plan = yaml.safe_load(snapshot.read_bytes())
        legacy_snapshot = yaml.safe_dump(plan).encode('utf-8')
        path = writer.folder / 'run.yaml'
        local = yaml.safe_load(path.read_bytes())
        foreign = yaml.safe_load((other.folder / 'run.yaml').read_bytes())
        for report in (local, foreign):
            report['experiment_sha256'] = hashlib.sha256(legacy_snapshot).hexdigest()

        writer.submit('cam7', np.array([[37]], dtype=np.uint8))
        _finish(writer)
        other.submit('cam7', np.array([[11]], dtype=np.uint8), sample=2)
        _finish(other)

        renamed = writer.folder.rename(self.runs / 'archived')
        (renamed / snapshot.name).write_bytes(legacy_snapshot)
        (other_row,) = _rows(other.folder)
        other_tiff = renamed / other_row['path']
        other_tiff.write_bytes((other.folder / other_row['path']).read_bytes())

        path = renamed / path.name
        foreign_bytes = yaml.safe_dump(foreign).encode('utf-8')
        path.write_bytes(foreign_bytes)
        index = renamed / 'frames.csv'
        original_index = index.read_bytes()

        with self.assertRaisesRegex(DatasetWriteError, 'Conflicting TIFF run identity'):
            recover_run(renamed)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual(path.read_bytes(), foreign_bytes)

        other_tiff.unlink()
        path.write_text(yaml.safe_dump(local), encoding='utf-8')
        recovered = recover_run(renamed)
        self.assertEqual(recovered['outcome'], 'interrupted')
        self.assertEqual(recovered['cameras']['cam7']['saved'], 1)
        self.assertEqual(index.read_bytes(), original_index)

    def test_recover_interrupted_legacy_replacement_preserves_competing_files(self):
        for filename in ('frames.csv', 'run.yaml'):
            with self.subTest(filename=filename):
                writer = self.writer()
                writer.submit('cam7', np.array([[39]], dtype=np.uint8))
                with patch.object(store, '_replace_owned', side_effect=OSError('Report full')):
                    with self.assertRaisesRegex(OSError, 'Report full'):
                        _finish(writer)

                path = writer.folder / filename
                previous = path.read_bytes()
                journal = writer.folder / f'.previous-{filename}'
                journal.mkdir()
                parked = path.rename(journal / hashlib.sha256(b'intended').hexdigest())
                path.write_bytes(b'foreign contents')

                with self.assertRaisesRegex(OSError, 'Another file occupies'):
                    recover_run(writer.folder)
                self.assertEqual(path.read_bytes(), b'foreign contents')
                self.assertEqual(parked.read_bytes(), previous)

                path.rename(writer.folder / 'unrelated-file')
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['cameras']['cam7']['saved'], 1)
                (row,) = _rows(writer.folder)
                pixels = iio.imread(writer.folder / row['path'], plugin='pillow')
                self.assertEqual(pixels[0, 0], 39)

    def test_report_displacement_at_checkpoint_and_final_replacement(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        other = self.writer()
        foreign = (other.folder / 'run.yaml').read_bytes()
        other.finish('aborted')

        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                writer = self.writer()
                path = writer.folder / 'run.yaml'
                pixels = np.array([[63]], dtype=np.uint8)
                writer.submit('cam7', pixels, sample=1, exposure='A', verified=True)
                check = store._check_output_version
                displaced = False
                pending_reads = []

                def displace_after_check(target, directory, previous, name):
                    nonlocal displaced
                    if displaced and target.parent.name == '.previous-run.yaml':
                        # POSIX has exchanged the files but has yet to
                        # decide whether the predecessor belongs to us.
                        with self.assertRaises(BlockingIOError):
                            dataset.read_run_report(writer.folder)
                        pending_reads.append(True)

                    check(target, directory, previous, name)
                    if not displaced and target.name == 'run.yaml':
                        displaced = True
                        path.rename(writer.folder / 'original-report')
                        path.write_bytes(foreign)

                with patch.object(store, '_check_output_version', displace_after_check):
                    if checkpoint:
                        with self.assertRaises(DatasetWriteError):
                            writer.submit(
                                'cam7',
                                pixels,
                                sample=1,
                                exposure='A',
                                verified=True,
                                host_timestamp_ns=-1,
                            )
                        self.assertEqual(path.read_bytes(), foreign)

                    with self.assertRaisesRegex(OSError, 'active run.yaml changed'):
                        _finish(writer)

                self.assertEqual(path.read_bytes(), foreign)
                if os.name == 'posix':
                    self.assertTrue(pending_reads)
                index = writer.folder / 'frames.csv'
                rows = index.read_bytes()
                with self.assertRaises(OSError):
                    recover_run(writer.folder)
                self.assertEqual(index.read_bytes(), rows)
                self.assertEqual(path.read_bytes(), foreign)

    def test_displaced_snapshot_or_indexed_tiff_disqualifies_success(self):
        for name in ('experiment.yaml', 'images/cam7/frame_000001.tif'):
            for replace_file in (False, True):
                with self.subTest(name=name, replace_file=replace_file):
                    writer = self.writer()
                    path = writer.folder / name
                    append = writer._append_index
                    parked = writer.folder / 'original'

                    def displace(row):
                        append(row)
                        path.rename(parked)
                        if replace_file:
                            path.write_bytes(b'unrelated')

                    with patch.object(writer, '_append_index', displace):
                        writer.submit('cam7', np.array([[19]], dtype=np.uint8))
                        with self.assertRaises(DatasetWriteError):
                            _finish(writer)

                    report = recover_run(writer.folder)
                    self.assertEqual(report['outcome'], 'failed')
                    expected = int(name == 'experiment.yaml')
                    self.assertEqual(report['cameras']['cam7']['saved'], expected)
                    self.assertEqual(len(_rows(writer.folder)), expected)
                    self.assertTrue(parked.is_file())
                    if replace_file:
                        self.assertEqual(path.read_bytes(), b'unrelated')

    def test_legacy_allocation_reports_only_the_layout_supported_by_evidence(self):
        self.add_second_camera()
        self.plan()
        for point, layout in (('after_snapshot', None), ('after_first_camera', 'Per camera')):
            with self.subTest(point=point):
                folder = self.interrupt_capture(point, 'Per camera')
                path = folder / 'experiment.yaml'
                snapshot = yaml.safe_load(path.read_bytes())
                del snapshot['destination']['image_layout']
                path.write_text(yaml.safe_dump(snapshot), encoding='utf-8')

                report = recover_run(folder)
                self.assertEqual(report['schema_version'], 4)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['image_layout'], layout)
                self.assertEqual(_rows(folder), [])
                self.assertEqual(recover_run(folder), report)

    def test_interruptions_around_image_index_and_report_publication(self):
        self.plan()

        points = (
            'before_initial_report',
            'after_initial_report',
            'during_encoding',
            'before_frame',
            'after_frame',
            'partial_index',
            'before_report',
            'after_report',
        )
        cases = [(point, 'Per camera') for point in points]
        cases.append(('before_initial_report', 'Single folder'))
        for (point, layout), capture in self.interrupt_cases(cases):
            with self.subTest(point=point, layout=layout):
                folder = capture.result()
                frozen = yaml.safe_load((folder / 'experiment.yaml').read_text('utf-8'))
                self.assertEqual(frozen['capture']['mode'], 'single_exposure')
                if point == 'before_initial_report':
                    self.assertFalse((folder / 'run.yaml').exists())
                    existing = {
                        path: path.read_bytes() for path in folder.rglob('*') if path.is_file()
                    }

                report = recover_run(folder)
                self.assertEqual(report['image_layout'], layout)
                unpublished = (
                    'before_initial_report',
                    'after_initial_report',
                    'during_encoding',
                    'before_frame',
                )
                saved = int(point not in unpublished)
                expected = 'success' if point == 'after_report' else 'interrupted'
                self.assertEqual(report['outcome'], expected)
                self.assertEqual(report['received_exact'], point == 'after_report')
                self.assertEqual(report['cameras']['cam7']['saved'], saved)
                received = int(saved or point == 'before_frame')
                self.assertEqual(report['cameras']['cam7']['received'], received)

                rows = _rows(folder)
                self.assertEqual(len(rows), saved)
                if rows:
                    row = rows[0]
                    self.assertEqual(row['device_frame_id'], '0')
                    self.assertEqual(row['device_timestamp_ticks'], '1234')
                    self.assertEqual(row['host_timestamp_ns'], '5678')
                    pixels = iio.imread(folder / row['path'], plugin='pillow')
                    self.assertEqual(pixels[0, 0], 173)
                staged_sibling = point in (
                    'before_initial_report',
                    'during_encoding',
                    'before_frame',
                    'before_report',
                )
                if staged_sibling:
                    (temporary,) = report['temporary_files']
                    self.assertTrue((folder / temporary).is_file())
                if point == 'before_initial_report':
                    for path, contents in existing.items():
                        self.assertEqual(path.read_bytes(), contents)

                contents = (folder / 'frames.csv').read_bytes()
                final = (folder / 'run.yaml').read_bytes()
                self.assertEqual(recover_run(folder), report)
                self.assertEqual((folder / 'frames.csv').read_bytes(), contents)
                self.assertEqual((folder / 'run.yaml').read_bytes(), final)


if __name__ == '__main__':
    root, point, layout = sys.argv[1:]
    _crash_capture(Path(root), point, layout)
