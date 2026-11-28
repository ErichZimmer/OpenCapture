import copy
import csv
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import yaml
from PIL import Image

from opencapture import dataset as storage
from opencapture.dataset import RunDataset, read_frame, recover_run
from opencapture.experiment import load_experiment
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


def _interrupt_capture(root, layout, boundary):
    root = Path(root)
    roots = {'projects': root}
    plan = load_experiment(root / 'experiment.yaml', roots)

    if boundary == 'setup':
        create = storage._Directory.create_directory

        def stop_during_setup(directory, name, private=False):
            if name == 'images':
                os._exit(41)
            return create(directory, name, private)

        with patch.object(storage._Directory, 'create_directory', stop_during_setup):
            RunDataset(plan, roots, layout)
        return

    dataset = RunDataset(plan, roots, layout)
    dataset.save_frame(
        np.array([[0, 255]], dtype=np.uint8),
        camera_slot='cam2',
        acquisition_order=5,
        sample=3,
        exposure_role='A',
    )

    def stop_during_append(directory, row):
        if boundary == 'torn':
            with directory.open_output('frames.csv', 'a', encoding='utf-8') as index:
                index.write(row[0] + ',cam')
        os._exit(41)

    def stop_during_encode(stream, *args, **kwargs):
        stream.write(b'partial TIFF')
        stream.flush()
        os._exit(41)

    if boundary == 'staging':
        interruption = patch.object(storage.iio, 'imwrite', stop_during_encode)
    else:
        interruption = patch.object(storage, '_write_index_row', stop_during_append)

    with interruption:
        dataset.save_frame(
            np.array([[4095, 127]], dtype=np.uint16),
            camera_slot='cam7',
            acquisition_order=9,
            sample=3,
            exposure_role=None,
        )


class DatasetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / 'runs'
        self.destination.mkdir(mode=0o700)
        self.roots = {'projects': self.root}

        self.document = experiment_document()
        camera = copy.deepcopy(self.document['cameras'][0])
        camera.update(alias='cam2', serial='2')
        self.document['cameras'].append(camera)
        self.document['opensync']['outputs'][5] = 'camera-2'

    def plan(self):
        source = self.root / 'experiment.yaml'
        source.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(source, self.roots)

    def rows(self, dataset):
        path = dataset.folder / 'frames.csv'
        with path.open(encoding='utf-8', newline='') as source:
            return list(csv.DictReader(source))

    def test_finished_report_and_frozen_plan(self):
        self.document['capture']['samples'] = 1
        plan = self.plan()
        dataset = RunDataset(plan, self.roots)
        with closing(dataset):
            snapshot = yaml.safe_load((dataset.folder / 'experiment.yaml').read_bytes())
            expected = plan.as_dict()
            expected['destination'].pop('path')
            expected['destination']['image_layout'] = 'Per camera'
            self.assertEqual(snapshot, expected)

            report_path = dataset.folder / 'run.yaml'
            initial = yaml.safe_load(report_path.read_bytes())
            self.assertEqual(initial['outcome'], 'in_progress')
            for slot in ('cam7', 'cam2'):
                self.assertEqual(initial['cameras'][slot]['saved'], 0)
                for order, role in enumerate(('A', 'B'), start=1):
                    dataset.save_frame(
                        np.array([[order]], dtype=np.uint8),
                        camera_slot=slot,
                        acquisition_order=order,
                        sample=1,
                        exposure_role=role,
                    )

            started_at = initial['created_at']
            report = dataset.finish(
                'success',
                started_at=started_at,
                first_device_state='RUNNING',
                last_device_state='IDLE',
            )

        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['started_at'], started_at)
        self.assertGreaterEqual(report['finished_at'], started_at)
        self.assertEqual(report['first_device_state'], 'RUNNING')
        self.assertEqual(report['last_device_state'], 'IDLE')
        self.assertEqual(yaml.safe_load(report_path.read_bytes()), report)
        for camera in report['cameras'].values():
            self.assertEqual((camera['expected'], camera['saved']), (2, 2))

        index = (dataset.folder / 'frames.csv').read_bytes()
        self.assertEqual(recover_run(dataset.folder), report)
        self.assertEqual((dataset.folder / 'frames.csv').read_bytes(), index)
        for row in self.rows(dataset):
            order = int(row['acquisition_order'])
            self.assertEqual(row['exposure_role'], ('A', 'B')[order - 1])
            self.assertEqual(row['sample'], '1')
            pixels = read_frame(dataset.folder / row['path'])
            np.testing.assert_array_equal(pixels, [[order]])

    def interrupted_run(self, layout, boundary):
        previous = set(self.destination.iterdir())
        command = [
            sys.executable,
            '-B',
            '-c',
            'import sys\n'
            'from tests.test_dataset import _interrupt_capture\n'
            '_interrupt_capture(*sys.argv[1:])',
            str(self.root),
            layout,
            boundary,
        ]
        result = subprocess.run(command, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 41, result.stderr)

        (folder,) = set(self.destination.iterdir()) - previous
        return folder

    def test_process_exit_during_setup_encoding_and_indexing(self):
        self.document['cameras'][0]['pixel_format'] = 'Mono12'
        self.plan()
        cases = (
            ('setup', 'Per camera', 0),
            ('staging', 'Single folder', 1),
            ('published', 'Per camera', 2),
            ('torn', 'Single folder', 2),
        )
        for boundary, layout, count in cases:
            with self.subTest(boundary=boundary, layout=layout):
                folder = self.interrupted_run(layout, boundary)
                index = folder / 'frames.csv'
                if boundary == 'setup':
                    self.assertFalse(index.exists())
                    self.assertFalse((folder / 'images').exists())
                elif boundary == 'torn':
                    self.assertTrue(index.read_bytes().endswith(b',cam'))

                images = {p: p.read_bytes() for p in folder.rglob('*.tif')}
                self.assertEqual(len(images), count)
                report = recover_run(folder)
                self.assertEqual(report['outcome'], 'interrupted')
                self.assertEqual(report['image_layout'], layout)
                self.assertEqual(report['cameras']['cam2']['saved'], int(count >= 1))
                self.assertEqual(report['cameras']['cam7']['saved'], int(count == 2))
                self.assertEqual(report['cameras']['cam7']['expected'], 6)
                temporary = report['temporary_files']
                self.assertEqual(len(temporary), int(boundary == 'staging'))
                for staged in temporary:
                    self.assertEqual((folder / staged).read_bytes(), b'partial TIFF')

                join = '/' if layout == 'Per camera' else '_'
                first = f'images/cam2{join}pair_000003_a.tif'
                last = f'images/cam7{join}unpaired_000009.tif'
                expected = [
                    [first, 'cam2', '5', '3', 'A'],
                    [last, 'cam7', '9', '3', ''],
                ][:count]
                with index.open(encoding='utf-8', newline='') as stream:
                    header, *rows = csv.reader(stream)
                self.assertEqual(tuple(header), storage._INDEX_FIELDS)
                self.assertEqual(rows, expected)
                for row, pixels in zip(rows, ([[0, 255]], [[4095, 127]])):
                    np.testing.assert_array_equal(read_frame(folder / row[0]), pixels)

                rebuilt = index.read_bytes()
                self.assertEqual(recover_run(folder), report)
                self.assertEqual(index.read_bytes(), rebuilt)
                for path, original in images.items():
                    self.assertEqual(path.read_bytes(), original)

    def test_finish_reconciles_a_reported_index_failure(self):
        dataset = RunDataset(self.plan(), self.roots)
        error = OSError('injected append failure')
        with closing(dataset):
            with (
                patch.object(storage, '_write_index_row', side_effect=error),
                self.assertRaisesRegex(OSError, 'injected append failure'),
            ):
                dataset.save_frame(
                    np.array([[65]], dtype=np.uint8),
                    camera_slot='cam7',
                    acquisition_order=7,
                    sample=None,
                    exposure_role=None,
                )

            self.assertEqual(self.rows(dataset), [])
            report = dataset.finish('failed', cause=str(error), stop_source='controller')

        self.assertEqual(report['cameras']['cam7']['saved'], 1)
        self.assertEqual(report['cause'], str(error))
        self.assertEqual(report['stop_source'], 'controller')
        self.assertEqual(recover_run(dataset.folder), report)
        (row,) = self.rows(dataset)
        self.assertEqual((row['sample'], row['exposure_role']), ('', ''))
        np.testing.assert_array_equal(read_frame(dataset.folder / row['path']), [[65]])

    def test_failed_report_write_keeps_a_full_run_recoverable(self):
        self.document['capture'].update(mode='single_exposure', samples=1)
        dataset = RunDataset(self.plan(), self.roots)
        report_path = dataset.folder / 'run.yaml'
        initial = report_path.read_bytes()

        def fail_report(report, stream, **options):
            stream.write(b'outcome: suc')
            raise OSError('injected report failure')

        with closing(dataset):
            for slot in ('cam2', 'cam7'):
                dataset.save_frame(
                    np.array([[255]], dtype=np.uint8),
                    camera_slot=slot,
                    acquisition_order=1,
                    sample=1,
                    exposure_role='single_exposure',
                )

            with (
                patch.object(storage.yaml, 'safe_dump', fail_report),
                self.assertRaisesRegex(OSError, 'injected report failure'),
            ):
                dataset.finish('success')
        self.assertEqual(report_path.read_bytes(), initial)

        report = recover_run(dataset.folder)
        self.assertEqual(report['outcome'], 'interrupted')
        for camera in report['cameras'].values():
            self.assertEqual((camera['expected'], camera['saved']), (1, 1))
        self.assertEqual(recover_run(dataset.folder), report)

    def test_uncompressed_unsigned_grayscale_round_trip(self):
        formats = (
            ('Mono8', np.uint8, 255),
            ('Mono10', np.uint16, 1023),
            ('Mono12', np.uint16, 4095),
            ('Mono16', np.uint16, 65535),
        )
        for pixel_format, dtype, peak in formats:
            with self.subTest(pixel_format=pixel_format):
                self.document['cameras'][0]['pixel_format'] = pixel_format
                dataset = RunDataset(self.plan(), self.roots)
                values = [[0, peak, 17], [1, 128, 250]]
                pixels = np.array(values, dtype=dtype)
                path = dataset.save_frame(
                    pixels,
                    camera_slot='cam7',
                    acquisition_order=1,
                    sample=1,
                    exposure_role='A',
                )

                result = read_frame(path)
                self.assertEqual(result.dtype.type, dtype)
                np.testing.assert_array_equal(result, pixels)
                with Image.open(path) as image:
                    self.assertEqual(image.format, 'TIFF')
                    self.assertEqual(image.n_frames, 1)
                    tags = image.tag_v2
                    self.assertEqual(tags[258], (pixels.itemsize * 8,))
                    self.assertEqual(tags[259], 1)  # Uncompressed
                    self.assertEqual(tags[262], 1)  # BlackIsZero
                    self.assertEqual(tags.get(277, 1), 1)  # SamplesPerPixel
                    self.assertEqual(tags.get(339, (1,)), (1,))  # Unsigned

    def test_interleaved_camera_pairs_in_both_layouts(self):
        plan = self.plan()
        frames = (
            ('cam7', 7, 3, 'A'),
            ('cam2', 5, 3, 'A'),
            ('cam2', 6, 3, 'B'),
            ('cam7', 8, 3, 'B'),
        )
        for layout in ('Per camera', 'Single folder'):
            with self.subTest(layout=layout):
                dataset = RunDataset(plan, self.roots, layout)
                expected = []
                for slot, order, sample, role in frames:
                    pixels = np.full((2, 3), order, dtype=np.uint8)
                    path = dataset.save_frame(
                        pixels,
                        camera_slot=slot,
                        acquisition_order=order,
                        sample=sample,
                        exposure_role=role,
                    )

                    name = f'pair_{sample:06d}_{role.lower()}.tif'
                    separator = '/' if layout == 'Per camera' else '_'
                    relative = f'images/{slot}{separator}{name}'
                    self.assertEqual(path, dataset.folder / relative)
                    np.testing.assert_array_equal(read_frame(path), pixels)
                    expected.append(
                        {
                            'path': relative,
                            'camera_slot': slot,
                            'acquisition_order': str(order),
                            'sample': str(sample),
                            'exposure_role': role,
                        },
                    )

                self.assertEqual(self.rows(dataset), expected)
                self.assertEqual(len(list(dataset.folder.rglob('*.tif'))), 4)

    def test_unresolved_roles_use_acquisition_order(self):
        dataset = RunDataset(self.plan(), self.roots)
        pixels = np.zeros((2, 3), dtype=np.uint8)
        for order, sample in [(18, None), (19, 3)]:
            path = dataset.save_frame(
                pixels,
                camera_slot='cam7',
                acquisition_order=order,
                sample=sample,
                exposure_role=None,
            )
            self.assertEqual(path.name, f'unpaired_{order:06d}.tif')

        rows = self.rows(dataset)
        orders = [row['acquisition_order'] for row in rows]
        self.assertEqual(orders, ['18', '19'])
        self.assertEqual([row['exposure_role'] for row in rows], ['', ''])
        self.assertEqual([row['sample'] for row in rows], ['', '3'])

    def test_one_image_per_sample_modes(self):
        for mode in ('single_exposure', 'autocorrelation'):
            with self.subTest(mode=mode):
                self.document['capture'].update(mode=mode, interframe_us=60)
                dataset = RunDataset(self.plan(), self.roots)
                path = dataset.save_frame(
                    np.zeros((2, 3), dtype=np.uint8),
                    camera_slot='cam2',
                    acquisition_order=5,
                    sample=3,
                    exposure_role=mode,
                )

                relative = 'images/cam2/frame_000003.tif'
                self.assertEqual(path, dataset.folder / relative)
                row = self.rows(dataset)[0]
                self.assertEqual(row['exposure_role'], mode)

    def test_collision_and_failed_encode_preserve_files_and_index(self):
        dataset = RunDataset(self.plan(), self.roots)
        pixels = np.array([[0, 1], [2, 3]], dtype=np.uint8)
        identity = dict(camera_slot='cam7', acquisition_order=1, sample=1)
        path = dataset.save_frame(pixels, **identity, exposure_role='A')
        original = path.read_bytes()
        index = dataset.folder / 'frames.csv'
        indexed = index.read_bytes()

        with self.assertRaises(FileExistsError):
            dataset.save_frame(pixels + 10, **identity, exposure_role='A')
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(index.read_bytes(), indexed)

        def fail_encoding(stream, *args, **kwargs):
            stream.write(b'incomplete TIFF')
            self.assertFalse((path.parent / 'pair_000001_b.tif').exists())
            self.assertEqual(index.read_bytes(), indexed)
            raise OSError('injected encoder failure')

        identity['acquisition_order'] = 2
        encoder = 'opencapture.dataset.iio.imwrite'
        with (
            patch(encoder, side_effect=fail_encoding),
            self.assertRaisesRegex(OSError, 'injected encoder failure'),
        ):
            dataset.save_frame(pixels, **identity, exposure_role='B')

        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(index.read_bytes(), indexed)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_publication_error_leaves_index_ready_for_retry(self):
        dataset = RunDataset(self.plan(), self.roots)
        pixels = np.array([[20, 10]], dtype=np.uint8)
        identity = {
            'camera_slot': 'cam7',
            'acquisition_order': 1,
            'sample': 1,
            'exposure_role': 'A',
        }
        target = dataset.folder / 'images' / 'cam7' / 'pair_000001_a.tif'

        def deny_rename(parent, stream, staged, destination):
            self.assertEqual(dataset.folder / destination, target)
            self.assertGreater((dataset.folder / staged).stat().st_size, 0)
            self.assertFalse(target.exists())
            self.assertEqual(self.rows(dataset), [])
            raise PermissionError('injected publication failure')

        with (
            patch.object(storage, '_rename_frame', deny_rename),
            self.assertRaisesRegex(PermissionError, 'publication failure'),
        ):
            dataset.save_frame(pixels, **identity)

        self.assertEqual(list(target.parent.iterdir()), [])
        self.assertEqual(self.rows(dataset), [])
        self.assertEqual(dataset.save_frame(pixels, **identity), target)
        np.testing.assert_array_equal(read_frame(target), pixels)
        self.assertEqual(len(self.rows(dataset)), 1)

    def test_run_allocation_rechecks_destination_and_is_unique(self):
        plan = self.plan()
        first = RunDataset(plan, self.roots)
        second = RunDataset(plan, self.roots)
        self.assertEqual(first.folder.parent, self.destination)
        self.assertEqual(second.folder.parent, self.destination)
        self.assertNotEqual(first.folder, second.folder)

        other = self.root / 'other'
        (other / 'runs').mkdir(parents=True)
        with self.assertRaises(ProjectError):
            RunDataset(plan, {'projects': other})
        self.assertEqual(list((other / 'runs').iterdir()), [])

    def test_case_only_change_to_canonical_destination(self):
        plan = self.plan()
        selected = self.destination.resolve()
        different_case = selected.with_name(selected.name.upper())

        # Case-insensitive test volumes cannot hold both spellings.
        with (
            patch.object(
                storage,
                'capture_destination',
                return_value=different_case,
            ),
            self.assertRaisesRegex(ProjectError, 'changed after validation'),
        ):
            RunDataset(plan, self.roots)

        self.assertEqual(list(selected.iterdir()), [])

    def test_allocation_rejects_a_different_directory_identity(self):
        plan = self.plan()
        replacement = self.root / 'replacement'
        replacement.mkdir()

        with (
            closing(storage._open_destination(replacement)) as other,
            patch.object(storage, '_open_destination', return_value=other),
            self.assertRaisesRegex(ProjectError, 'changed after validation'),
        ):
            RunDataset(plan, self.roots)

        self.assertEqual(list(replacement.iterdir()), [])
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_posix_parent_permissions_for_the_capture_account(self):
        capture_uid = 1001
        for owner, mode in ((capture_uid, 0o755), (0, 0o1777)):
            with self.subTest(owner=owner, mode=mode):
                directory = SimpleNamespace(st_uid=owner, st_mode=mode)
                storage._check_posix_run_parent(directory, capture_uid)

        for owner, mode in ((capture_uid, 0o775), (0, 0o777), (1002, 0o1777)):
            with self.subTest(owner=owner, mode=mode):
                directory = SimpleNamespace(st_uid=owner, st_mode=mode)
                with self.assertRaises(ProjectError):
                    storage._check_posix_run_parent(directory, capture_uid)

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX directory modes')
    def test_run_descriptor_requires_exclusive_write_access(self):
        substitute = self.root / 'substitute'
        substitute.mkdir()
        owner = substitute.stat().st_uid
        original_open = os.open

        def open_directory(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None and str(path).startswith('run_'):
                return original_open(substitute, flags)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with closing(storage._open_destination(self.destination)) as parent:
            for mode, capture_uid in ((0o770, owner), (0o700, owner + 1)):
                with self.subTest(mode=mode, capture_uid=capture_uid):
                    substitute.chmod(mode)
                    with (
                        patch.object(os, 'open', open_directory),
                        patch.object(os, 'geteuid', return_value=capture_uid),
                        self.assertRaisesRegex(ProjectError, 'own and write'),
                    ):
                        parent.create_directory(f'run_{mode}', private=True)

                    self.assertEqual(list(substitute.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX directory modes')
    def test_unsafe_parent_is_rejected_before_run_creation(self):
        existing = self.destination / 'prior_work'
        existing.mkdir(mode=0o700)
        marker = existing / 'notes'
        marker.write_bytes(b'prior work')

        self.destination.chmod(0o777)
        plan = self.plan()

        with self.assertRaisesRegex(ProjectError, 'sticky bit'):
            RunDataset(plan, self.roots)

        self.assertEqual(list(self.destination.iterdir()), [existing])
        self.assertEqual(list(existing.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b'prior work')

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX directory modes')
    def test_sticky_shared_destination_protects_the_new_run(self):
        self.destination.chmod(0o1777)

        with closing(RunDataset(self.plan(), self.roots)) as dataset:
            self.assertEqual(dataset.folder.parent, self.destination)
            self.assertEqual(self.rows(dataset), [])

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX directory modes')
    def test_fixed_owner_writable_directory_mode_allows_capture(self):
        self.destination.chmod(0o755)
        plan = self.plan()

        mkdir = os.mkdir

        def mkdir_with_fixed_mode(path, mode=0o777, *, dir_fd=None):
            mkdir(path, mode, dir_fd=dir_fd)
            os.chmod(path, 0o755, dir_fd=dir_fd)

        with (
            patch.object(os, 'mkdir', mkdir_with_fixed_mode),
            closing(RunDataset(plan, self.roots)) as dataset,
        ):
            pixels = np.array([[7, 8]], dtype=np.uint8)
            path = dataset.save_frame(
                pixels,
                camera_slot='cam7',
                acquisition_order=1,
                sample=1,
                exposure_role='A',
            )

            mode = stat.S_IMODE(dataset.folder.stat().st_mode)
            self.assertEqual(mode, 0o755)
            np.testing.assert_array_equal(read_frame(path), pixels)
            relative = path.relative_to(dataset.folder).as_posix()
            self.assertEqual(self.rows(dataset)[0]['path'], relative)

    def test_directory_allocation_uses_the_open_parent(self):
        previous = self.root / 'previous'
        with closing(storage._open_destination(self.destination)) as parent:
            self.destination.rename(previous)
            self.destination.mkdir()
            parent.create_directory('run_test').close()

        self.assertTrue((previous / 'run_test').is_dir())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_frame_write_rejects_a_replaced_run_directory(self):
        dataset = RunDataset(self.plan(), self.roots)
        self.addCleanup(dataset.close)
        previous = self.destination / 'previous_run'
        dataset.folder.rename(previous)
        dataset.folder.mkdir()

        with self.assertRaises(ProjectError):
            dataset.save_frame(
                np.zeros((2, 3), dtype=np.uint8),
                camera_slot='cam7',
                acquisition_order=1,
                sample=1,
                exposure_role='A',
            )

        self.assertEqual(list(dataset.folder.iterdir()), [])
        self.assertEqual(list(previous.rglob('*.tif')), [])
        with (previous / 'frames.csv').open(newline='') as index:
            self.assertEqual(list(csv.DictReader(index)), [])

    def test_closed_dataset_preserves_the_saved_frame(self):
        dataset = RunDataset(self.plan(), self.roots)
        pixels = np.array([[1, 2]], dtype=np.uint8)
        identity = dict(camera_slot='cam7', acquisition_order=1, sample=1)
        path = dataset.save_frame(pixels, **identity, exposure_role='A')
        dataset.close()

        with self.assertRaisesRegex(ValueError, 'closed'):
            dataset.save_frame(pixels, **identity, exposure_role='B')

        np.testing.assert_array_equal(read_frame(path), pixels)
        self.assertEqual(len(self.rows(dataset)), 1)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_rejects_invalid_frame_before_publication(self):
        dataset = RunDataset(self.plan(), self.roots)
        pixels = np.ones((2, 3), dtype=np.uint8)
        identity = {
            'camera_slot': 'cam2',
            'acquisition_order': 1,
            'sample': 1,
            'exposure_role': 'A',
        }
        for bad_pixels, changes in (
            (pixels, {'camera_slot': 'cam0'}),
            (pixels, {'exposure_role': 'single_exposure'}),
            (pixels, {'sample': None}),
            (pixels, {'acquisition_order': 0}),
            (pixels[..., None], {}),
            (pixels.astype(np.uint16), {}),
            (pixels.astype(np.int8), {}),
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                dataset.save_frame(bad_pixels, **(identity | changes))

        self.assertEqual(self.rows(dataset), [])
        self.assertEqual(list(dataset.folder.rglob('*.tif')), [])
