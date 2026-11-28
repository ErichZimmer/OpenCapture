import copy
import csv
import errno
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from filelock import Timeout
from PIL import Image

from opencapture.dataset import DatasetWriteError
from opencapture.dataset import DatasetWriter
from opencapture.dataset import recover_run
from opencapture.experiment import load_experiment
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


def _crash_capture(root, point):
    roots = {'projects': root}
    with patch.object(Path, 'home', return_value=root):
        plan = load_experiment(root / 'plan.yaml', roots)
        writer = DatasetWriter(plan, roots)

    publish = 'rename' if os.name == 'nt' else 'link'
    original_publish = getattr(os, publish)
    original_replace = os.replace

    def publish_frame(staged, path):
        if point == 'before_frame':
            os._exit(78)
        original_publish(staged, path)
        if point == 'after_frame':
            os._exit(78)
        if point == 'partial_index':
            with (writer.folder / 'frames.csv').open('ab') as index:
                index.write(b'cam7,4019')
            os._exit(78)

    def replace_report(staged, path):
        if point == 'before_report':
            os._exit(78)
        original_replace(staged, path)
        if point == 'after_report':
            os._exit(78)

    with patch.object(os, publish, publish_frame), patch.object(os, 'replace', replace_report):
        writer.submit(
            'cam7',
            Image.new('L', (1, 1), 173),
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
            ('Mono8', 'L', [0, 128, 255], 8),
            ('Mono10', 'I;16', [1, 512, 1023], 16),
            ('Mono12', 'I;16B', [0, 2049, 4095], 16),
            ('Mono16', 'I;16', [17, 32769, 65535], 16),
        )
        for pixel_format, mode, values, bits in cases:
            with self.subTest(pixel_format=pixel_format):
                self.document['cameras'][0]['pixel_format'] = pixel_format
                writer = self.writer()
                image = Image.new(mode, (3, 1))
                for x, value in enumerate(values):
                    image.putpixel((x, 0), value)
                writer.submit('cam7', image)
                image.putpixel((2, 0), 0)

                report = _finish(writer)
                self.assertEqual(report['outcome'], 'success')
                (row,) = _rows(writer.folder)
                self.assertEqual(row['path'], 'images/cam7/frame_000001.tif')
                with Image.open(writer.folder / row['path']) as saved:
                    self.assertEqual(saved.format, 'TIFF')
                    self.assertEqual(saved.tag_v2[258], (bits,))
                    self.assertEqual(saved.tag_v2[259], 1)
                    self.assertEqual(saved.tag_v2[262], 1)
                    decoded = [saved.getpixel((x, 0)) for x in range(3)]
                    self.assertEqual(decoded, values)

                config = writer.folder / report['experiment']
                frozen = yaml.safe_load(config.read_text('utf-8'))
                plan = self.plan().as_dict()
                del plan['destination']['path']
                self.assertEqual(frozen, plan)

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

    def test_pair_identity_and_two_camera_layouts(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        camera = copy.deepcopy(self.document['cameras'][0])
        camera.update(alias='cam0', serial='second')
        self.document['cameras'].append(camera)
        self.document['opensync']['outputs'][3] = 'camera-0'

        image = Image.new('L', (2, 2))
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
        image = Image.new('L', (1, 1))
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

        writer.submit('cam7', Image.new('L', (1, 1), 129), sample=1)
        with self.assertRaises(DatasetWriteError) as failure:
            _finish(writer)
        self.assertIsInstance(failure.exception.__cause__, FileExistsError)
        self.assertEqual(previous.read_bytes(), b'existing file')

        (row,) = _rows(writer.folder)
        self.assertEqual(row['path'], 'images/cam7/received_000001.tif')
        self.assertEqual(row['sample'], '')
        with Image.open(writer.folder / row['path']) as saved:
            self.assertEqual(saved.getpixel((0, 0)), 129)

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
                Image.new('L', (1, 1), value),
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
            with Image.open(writer.folder / row['path']) as image:
                self.assertEqual(image.getpixel((0, 0)), value)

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
                Image.new('L', (1, 1), value),
                sample=1,
                exposure=exposure,
                verified=True,
            )

        error = OSError('Report write failed')
        with patch.object(os, 'replace', side_effect=error):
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
            with Image.open(writer.folder / row['path']) as saved:
                self.assertEqual(saved.getpixel((0, 0)), value)
        self.assertEqual(expected, {})

        self.assertEqual(recover_run(writer.folder), report)
        self.assertEqual(len(_rows(writer.folder)), 3)

    def test_capacity_and_encoding_errors_surface_after_drain(self):
        for error in (OSError(errno.ENOSPC, 'Disk full'), ValueError('TIFF encoder failed')):
            with self.subTest(error=error):
                writer = self.writer()
                with patch.object(Image.Image, 'save', side_effect=error):
                    writer.submit('cam7', Image.new('L', (2, 1)))
                    with self.assertRaises(DatasetWriteError) as failure:
                        _finish(writer)

                self.assertIs(failure.exception.__cause__, error)
                report = recover_run(writer.folder)
                self.assertEqual(report['outcome'], 'failed')
                self.assertEqual(report['cameras']['cam7']['saved'], 0)
                self.assertIn(str(error), report['causes'])
                self.assertEqual(list((writer.folder / 'images/cam7').iterdir()), [])

    def test_queue_overflow_drains_accepted_frames(self):
        self.document['capture']['samples'] = 3
        writer = self.writer(queue_size=1)
        encoding = threading.Event()
        release = threading.Event()
        save = Image.Image.save

        def wait_then_save(image, *args, **kwargs):
            encoding.set()
            if not release.wait(10):
                raise TimeoutError('The queue test did not release the encoder.')
            save(image, *args, **kwargs)

        image = Image.new('L', (1, 1))
        with patch.object(Image.Image, 'save', wait_then_save):
            try:
                writer.submit('cam7', image)
                self.assertTrue(encoding.wait(10))
                writer.submit('cam7', image)
                with self.assertRaisesRegex(DatasetWriteError, 'queue is full'):
                    writer.submit('cam7', image)
                with self.assertRaises(DatasetWriteError):
                    writer.check()
            finally:
                release.set()
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        self.assertEqual(len(_rows(writer.folder)), 2)
        camera = recover_run(writer.folder)['cameras']['cam7']
        self.assertEqual((camera['received'], camera['saved']), (3, 2))

    def test_index_failure_rebuilds_from_published_frame(self):
        writer = self.writer()
        original_open = Path.open

        def open_path(path, mode='r', *args, **kwargs):
            if path.name == 'frames.csv' and mode == 'ab':
                raise OSError(errno.ENOSPC, 'Cannot append frame index')
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', open_path):
            writer.submit('cam7', Image.new('L', (1, 1)))
            with self.assertRaises(DatasetWriteError):
                _finish(writer)

        self.assertEqual(len(_rows(writer.folder)), 1)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)

    def test_timed_out_drain_keeps_report_open_for_retry(self):
        writer = self.writer()
        release = threading.Event()
        original = Image.Image.save

        def blocked_encoder(image, *args, **kwargs):
            if not release.wait(10):
                raise TimeoutError('The test did not release the encoder.')
            original(image, *args, **kwargs)

        with patch.object(Image.Image, 'save', blocked_encoder):
            writer.submit('cam7', Image.new('L', (1, 1)))
            try:
                with self.assertRaises(TimeoutError):
                    _finish(writer, timeout=0)
                report = yaml.safe_load((writer.folder / 'run.yaml').read_text('utf-8'))
                self.assertEqual(report['outcome'], 'in_progress')
                with self.assertRaises(Timeout):
                    recover_run(writer.folder)
            finally:
                release.set()
            with self.assertRaisesRegex(DatasetWriteError, 'Timed out draining'):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)

    def test_uncertain_publication_is_reconciled_before_final_report(self):
        writer = self.writer()
        publish = 'rename' if os.name == 'nt' else 'link'
        original = getattr(os, publish)

        def fail_after_publication(staged, path):
            original(staged, path)
            raise OSError('Publication acknowledgement lost')

        with patch.object(os, publish, fail_after_publication):
            writer.submit('cam7', Image.new('L', (1, 1)))
            with self.assertRaisesRegex(DatasetWriteError, 'acknowledgement'):
                _finish(writer)

        self.assertEqual(len(_rows(writer.folder)), 1)
        report = recover_run(writer.folder)
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(report['outcome'], 'failed')

    def test_autocorrelation_and_overtrigger(self):
        self.document['capture'].update(mode='autocorrelation', interframe_us=60)
        writer = self.writer()
        writer.submit('cam7', Image.new('L', (1, 1)))
        events = {'cam7': {'event_support': True, 'events': {'overtrigger': 1}}}
        report = _finish(writer, camera_events=events)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['mode'], 'autocorrelation')
        self.assertEqual(_rows(writer.folder)[0]['path'], 'images/cam7/frame_000001.tif')

    def test_failed_report_replacement_and_foreign_files(self):
        writer = self.writer(image_layout='Single folder')
        previous = (writer.folder / 'run.yaml').read_bytes()
        replace = os.replace

        def fail_on_report(staged, path):
            if path.name == 'run.yaml':
                raise OSError(errno.ENOSPC, 'Report storage full')
            replace(staged, path)

        writer.submit('cam7', Image.new('L', (1, 1)))
        with patch.object(os, 'replace', fail_on_report):
            with self.assertRaisesRegex(OSError, 'Report storage full'):
                _finish(writer)
        self.assertEqual((writer.folder / 'run.yaml').read_bytes(), previous)

        foreign = writer.folder / 'images/cam7_frame_000002.tif'
        foreign.write_bytes(b'unrelated file')
        (writer.folder / 'images/unrelated.tif').mkdir()
        (writer.folder / 'frames.csv').write_bytes(b'torn csv')
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(len(report['index_issues']), 2)
        self.assertEqual(_rows(writer.folder)[0]['path'], 'images/cam7_frame_000001.tif')
        self.assertEqual(foreign.read_bytes(), b'unrelated file')

    def test_recovery_of_a_version_one_run(self):
        writer = self.writer()
        path = writer.folder / 'run.yaml'
        legacy = yaml.safe_load(path.read_text('utf-8'))
        legacy['schema_version'] = 1
        del legacy['path_collisions']
        path.write_text(yaml.safe_dump(legacy), encoding='utf-8')

        writer.submit('cam7', Image.new('L', (1, 1), 39))
        with patch.object(os, 'replace', side_effect=OSError('Report full')):
            with self.assertRaisesRegex(OSError, 'Report full'):
                _finish(writer)

        report = recover_run(writer.folder)
        self.assertEqual(report['schema_version'], 1)
        self.assertEqual(report['outcome'], 'interrupted')
        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        (row,) = _rows(writer.folder)
        with Image.open(writer.folder / row['path']) as saved:
            self.assertEqual(saved.getpixel((0, 0)), 39)

    def test_interruptions_around_image_index_and_report_publication(self):
        self.plan()
        points = (
            'before_frame',
            'after_frame',
            'partial_index',
            'before_report',
            'after_report',
        )
        for point in points:
            with self.subTest(point=point):
                before = set(self.runs.iterdir())
                script = (
                    'import sys\n'
                    'from pathlib import Path\n'
                    'from tests.test_dataset import _crash_capture\n'
                    '_crash_capture(Path(sys.argv[1]), sys.argv[2])\n'
                )
                crash = subprocess.run(
                    [sys.executable, '-B', '-c', script, str(self.root), point],
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(crash.returncode, 78, crash.stderr)
                (folder,) = set(self.runs.iterdir()) - before
                report = recover_run(folder)
                saved = int(point != 'before_frame')
                expected = 'success' if point == 'after_report' else 'interrupted'
                self.assertEqual(report['outcome'], expected)
                self.assertEqual(report['received_exact'], point == 'after_report')
                self.assertEqual(report['cameras']['cam7']['saved'], saved)
                self.assertEqual(report['cameras']['cam7']['received'], saved)

                rows = _rows(folder)
                self.assertEqual(len(rows), saved)
                if rows:
                    row = rows[0]
                    self.assertEqual(row['device_frame_id'], '0')
                    self.assertEqual(row['device_timestamp_ticks'], '1234')
                    self.assertEqual(row['host_timestamp_ns'], '5678')
                    with Image.open(folder / row['path']) as image:
                        self.assertEqual(image.getpixel((0, 0)), 173)
                if point in ('before_frame', 'before_report'):
                    (temporary,) = report['temporary_files']
                    self.assertTrue((folder / temporary).is_file())

                contents = (folder / 'frames.csv').read_bytes()
                final = (folder / 'run.yaml').read_bytes()
                self.assertEqual(recover_run(folder), report)
                self.assertEqual((folder / 'frames.csv').read_bytes(), contents)
                self.assertEqual((folder / 'run.yaml').read_bytes(), final)
