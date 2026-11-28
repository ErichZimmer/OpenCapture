import copy
import csv
import errno
import io
import json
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

from opencapture import dataset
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


def _edit_frame_metadata(path, changes):
    with Image.open(io.BytesIO(path.read_bytes())) as saved:
        image = saved.copy()
        description = json.loads(saved.tag_v2[270])

    description['frame'].update(changes)
    with image:
        image.save(path, compression='raw', tiffinfo={270: json.dumps(description)})


def _crash_capture(root, point):
    roots = {'projects': root}
    original_replace = os.replace

    def initialize_report(staged, path, **kwargs):
        initial = path.name == 'run.yaml'
        if initial and point == 'before_initial_report':
            os._exit(78)
        original_replace(staged, path, **kwargs)
        if initial and point == 'after_initial_report':
            os._exit(78)

    with (
        patch.object(Path, 'home', return_value=root),
        patch.object(os, 'replace', initialize_report),
    ):
        plan = load_experiment(root / 'plan.yaml', roots)
        writer = DatasetWriter(plan, roots)

    publish = 'rename' if os.name == 'nt' else 'link'
    original_publish = getattr(os, publish)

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

    def replace_report(staged, path, **kwargs):
        if point == 'before_report':
            os._exit(78)
        original_replace(staged, path, **kwargs)
        if point == 'after_report':
            os._exit(78)

    save = Image.Image.save

    def encode_frame(image, staged, **options):
        if point == 'during_encoding':
            staged.write(b'incomplete TIFF')
            staged.flush()
            os._exit(78)
        save(image, staged, **options)

    with (
        patch.object(Image.Image, 'save', encode_frame),
        patch.object(os, publish, publish_frame),
        patch.object(os, 'replace', replace_report),
    ):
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

    def test_flushed_tiff_survives_rejected_publication(self):
        writer = self.writer()
        publish = 'rename' if os.name == 'nt' else 'link'
        error = OSError(errno.EPERM, 'Storage rejected publication')
        with patch.object(os, publish, side_effect=error):
            writer.submit('cam7', Image.new('L', (1, 1), 217))
            with self.assertRaises(DatasetWriteError) as failure:
                _finish(writer)

        self.assertIs(failure.exception.__cause__, error)
        report = recover_run(writer.folder)
        self.assertEqual(report['outcome'], 'failed')
        self.assertEqual(report['cameras']['cam7']['saved'], 0)
        self.assertEqual(_rows(writer.folder), [])
        (temporary,) = report['temporary_files']
        with Image.open(writer.folder / temporary) as saved:
            self.assertEqual(saved.getpixel((0, 0)), 217)

    def test_restart_retains_disputed_role_when_alternate_encoding_fails(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        writer = self.writer()
        save = Image.Image.save

        def fail_alternate(image, output, **options):
            if 'collision' in json.loads(options['tiffinfo'][270]):
                raise ValueError('Alternate TIFF encoding failed')
            save(image, output, **options)

        write_yaml = dataset._write_yaml

        def fail_final_report(path, document, identity):
            if document['outcome'] != 'in_progress':
                raise OSError('Report full')
            write_yaml(path, document, identity)

        with (
            patch.object(Image.Image, 'save', fail_alternate),
            patch.object(dataset, '_write_yaml', fail_final_report),
        ):
            for role, value in (('A', 25), ('B', 50), ('A', 75)):
                writer.submit(
                    'cam7',
                    Image.new('L', (1, 1), value),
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
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        self.assertEqual(report['cameras']['cam7']['received'], 3)
        self.assertEqual(
            report['disputed_claims'],
            {occupied: {'camera': 'cam7', 'sample': 1, 'exposure': 'A'}},
        )
        (temporary,) = report['temporary_files']
        with Image.open(writer.folder / temporary) as saved:
            self.assertEqual(saved.getpixel((0, 0)), 75)
        self.assertEqual(recover_run(writer.folder), report)

    def test_occupied_alternate_and_subsequent_camera_frame_survive(self):
        self.document['capture']['mode'] = 'double_exposure_ab'
        camera = copy.deepcopy(self.document['cameras'][0])
        camera.update(alias='cam0', serial='second')
        self.document['cameras'].append(camera)
        self.document['opensync']['outputs'][3] = 'camera-0'

        writer = self.writer(image_layout='Single folder')
        images = writer.folder / 'images'
        existing = images / 'cam7_unpaired_000002.tif'
        existing.write_bytes(b'existing file')
        indexed = threading.Event()
        save = writer._save

        def signal_indexed(row, image):
            save(row, image)
            if row['acquisition_order'] == 2:
                indexed.set()

        with patch.object(writer, '_save', signal_indexed):
            for value in (31, 59):
                writer.submit(
                    'cam7',
                    Image.new('L', (1, 1), value),
                    sample=1,
                    exposure='A',
                    verified=True,
                )
            self.assertTrue(indexed.wait(10))
            with self.assertRaises(DatasetWriteError):
                writer.check()

            writer.submit(
                'cam0',
                Image.new('L', (1, 1), 71),
                sample=1,
                exposure='B',
                verified=True,
            )
            with patch.object(os, 'replace', side_effect=OSError('Final report failed')):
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
            with Image.open(writer.folder / row['path']) as saved:
                self.assertEqual(saved.getpixel((0, 0)), expected.pop(row['path']))
        self.assertEqual(expected, {})

    def test_recovery_withholds_every_conflicting_acquisition_order(self):
        self.document['capture'].update(mode='double_exposure_ab', samples=2)
        writer = self.writer()
        for sample, role in ((1, 'A'), (1, 'B'), (2, 'A')):
            writer.submit(
                'cam7',
                Image.new('L', (1, 1)),
                sample=sample,
                exposure=role,
                verified=True,
            )

        with patch.object(os, 'replace', side_effect=OSError('Report full')):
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
        image = Image.new('L', (3, 2))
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
        image = Image.new('L', (1, 1))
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
        with patch.object(os, 'replace', side_effect=OSError('Report full')):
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

        def redirect_report(original, document, identity):
            write_yaml(path, document, identity)

        with patch.object(dataset, '_write_yaml', redirect_report):
            with self.assertRaisesRegex(OSError, 'directory changed'):
                writer.finish('aborted')

        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(recover_run(writer.folder)['outcome'], 'interrupted')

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

        events = {'cam7': {'event_support': True, 'events': {'overtrigger': 2}}}
        with patch.object(Image.Image, 'save', blocked_encoder):
            writer.submit('cam7', Image.new('L', (1, 1)))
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

        def fail_after_publication(staged, path):
            original(staged, path)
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

        def fail_on_report(staged, path, **kwargs):
            if path.name == 'run.yaml':
                raise OSError(errno.ENOSPC, 'Report storage full')
            replace(staged, path, **kwargs)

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

    def test_recovery_of_older_report_versions(self):
        for version in (1, 2):
            writer = self.writer()
            path = writer.folder / 'run.yaml'
            legacy = yaml.safe_load(path.read_text('utf-8'))
            legacy['schema_version'] = version
            del legacy['disputed_claims']
            if version == 1:
                del legacy['path_collisions']
            path.write_text(yaml.safe_dump(legacy), encoding='utf-8')

            writer.submit('cam7', Image.new('L', (1, 1), 39))
            with patch.object(os, 'replace', side_effect=OSError('Report full')):
                with self.assertRaisesRegex(OSError, 'Report full'):
                    _finish(writer)

            report = recover_run(writer.folder)
            self.assertEqual(report['schema_version'], version)
            self.assertEqual(report['outcome'], 'interrupted')
            self.assertEqual(report['cameras']['cam7']['saved'], 1)
            (row,) = _rows(writer.folder)
            with Image.open(writer.folder / row['path']) as saved:
                self.assertEqual(saved.getpixel((0, 0)), 39)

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
                frozen = yaml.safe_load((folder / 'experiment.yaml').read_text('utf-8'))
                self.assertEqual(frozen['capture']['mode'], 'single_exposure')
                if point == 'before_initial_report':
                    self.assertFalse((folder / 'run.yaml').exists())
                    self.assertEqual(_rows(folder), [])
                    continue

                report = recover_run(folder)
                unpublished = ('during_encoding', 'before_frame', 'after_initial_report')
                saved = int(point not in unpublished)
                expected = 'success' if point == 'after_report' else 'interrupted'
                self.assertEqual(report['outcome'], expected)
                self.assertEqual(report['received_exact'], point == 'after_report')
                self.assertEqual(report['cameras']['cam7']['saved'], saved)
                received = int(point not in ('during_encoding', 'after_initial_report'))
                self.assertEqual(report['cameras']['cam7']['received'], received)

                rows = _rows(folder)
                self.assertEqual(len(rows), saved)
                if rows:
                    row = rows[0]
                    self.assertEqual(row['device_frame_id'], '0')
                    self.assertEqual(row['device_timestamp_ticks'], '1234')
                    self.assertEqual(row['host_timestamp_ns'], '5678')
                    with Image.open(folder / row['path']) as image:
                        self.assertEqual(image.getpixel((0, 0)), 173)
                if point in ('during_encoding', 'before_frame', 'before_report'):
                    (temporary,) = report['temporary_files']
                    self.assertTrue((folder / temporary).is_file())

                contents = (folder / 'frames.csv').read_bytes()
                final = (folder / 'run.yaml').read_bytes()
                self.assertEqual(recover_run(folder), report)
                self.assertEqual((folder / 'frames.csv').read_bytes(), contents)
                self.assertEqual((folder / 'run.yaml').read_bytes(), final)
