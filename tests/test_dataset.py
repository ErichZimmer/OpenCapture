import copy
import csv
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import numpy as np
import yaml
from PIL import Image

from opencapture import dataset as storage
from opencapture.dataset import RunDataset, read_frame
from opencapture.experiment import CapturePlan, load_experiment
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


class DatasetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / 'runs'
        self.destination.mkdir()
        self.roots = {'projects': self.root}

        self.document = experiment_document()
        camera = copy.deepcopy(self.document['cameras'][0])
        camera.update(alias='cam2', serial='2')
        self.document['cameras'].append(camera)
        self.document['synchronizer']['outputs'][5] = 'camera-2'

    def plan(self):
        source = self.root / 'experiment.yaml'
        source.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(source, self.roots)

    def rows(self, dataset):
        path = dataset.folder / 'frames.csv'
        with path.open(encoding='utf-8', newline='') as source:
            return list(csv.DictReader(source))

    def test_uncompressed_unsigned_grayscale_round_trip(self):
        formats = (
            ('Mono8', np.uint8, 255),
            ('Mono10', np.uint16, 1023),
            ('Mono12', np.uint16, 4095),
        )
        for camera in self.document['cameras']:
            profile = camera['profile']
            profile['bitDepths'] = [name for name, _, _ in formats]
            timing = profile['timingByDepth']['Mono8']
            profile['timingByDepth'] = {name: timing.copy() for name in profile['bitDepths']}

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
                    metadata = json.loads(tags[270])
                    self.assertEqual(metadata['pixel_format'], pixel_format)
                    relative = path.relative_to(dataset.folder).as_posix()
                    self.assertEqual(metadata['path'], relative)
                    self.assertEqual(tags[258], (pixels.itemsize * 8,))
                    self.assertEqual(tags[259], 1)  # Uncompressed
                    self.assertEqual(tags[262], 1)  # BlackIsZero
                    self.assertEqual(tags.get(277, 1), 1)  # SamplesPerPixel
                    self.assertEqual(tags.get(339, (1,)), (1,))  # Unsigned

    def test_mono16_dataset_round_trip(self):
        # Camera profiles offer up to Mono12. Exercise the dataset's
        # Mono16 format directly at the resolved-plan boundary.
        snapshot = self.plan().as_dict()
        camera = snapshot['cameras'][0]
        camera['pixel_format'] = 'Mono16'
        plan = CapturePlan(json.dumps(snapshot))
        pixels = np.array([[0, 4096, 32768, 65535]], dtype=np.uint16)
        with closing(RunDataset(plan, self.roots)) as dataset:
            path = dataset.save_frame(
                pixels,
                camera_slot=camera['alias'],
                acquisition_order=1,
                sample=1,
                exposure_role='A',
            )

        restored = read_frame(path)
        self.assertEqual(restored.dtype, pixels.dtype)
        np.testing.assert_array_equal(restored, pixels)
        with Image.open(path) as image:
            metadata = json.loads(image.tag_v2[270])
            self.assertEqual(metadata['pixel_format'], 'Mono16')
            self.assertEqual(image.tag_v2[259], 1)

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
                            'device_frame_id': '',
                            'device_timestamp_ticks': '',
                            'interframe_us': '400',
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
        self.assertEqual({row['interframe_us'] for row in rows}, {'400'})
        self.assertEqual([row['exposure_role'] for row in rows], ['', ''])
        self.assertEqual([row['sample'] for row in rows], ['', '3'])

    def test_one_image_per_sample_modes(self):
        modes = [('single_exposure', ''), ('autocorrelation', '60')]
        for mode, spacing in modes:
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
                self.assertEqual(row['interframe_us'], spacing)

    def test_index_repair_checks_tiff_identity_and_is_idempotent(self):
        dataset = RunDataset(self.plan(), self.roots)
        self.addCleanup(dataset.close)
        identity = {
            'camera_slot': 'cam7',
            'acquisition_order': 1,
            'sample': 1,
            'exposure_role': 'A',
            'device_frame_id': 77,
            'device_timestamp_ticks': 2000,
        }
        pixels = np.array([[0, 1], [2, 3]], dtype=np.uint8)
        with (
            patch.object(storage, '_write_index_row', side_effect=OSError('index unavailable')),
            self.assertRaisesRegex(OSError, 'index unavailable'),
        ):
            dataset.save_frame(pixels, **identity)

        (path,) = dataset.folder.rglob('*.tif')
        published = path.read_bytes()
        np.testing.assert_array_equal(read_frame(path), pixels)
        self.assertEqual(self.rows(dataset), [])

        wrong = {**identity, 'device_timestamp_ticks': 2001}
        with self.assertRaisesRegex(ValueError, 'TIFF identity differs'):
            dataset.reconcile_writes([wrong])
        self.assertEqual(self.rows(dataset), [])

        for _ in range(2):
            saved, _, unpublished = dataset.reconcile_writes([identity])
            self.assertEqual(saved['cam7'], 1)
            self.assertEqual(unpublished, set())
            (row,) = self.rows(dataset)
            self.assertEqual(row['device_frame_id'], '77')
            self.assertEqual(row['device_timestamp_ticks'], '2000')
            self.assertEqual(row['interframe_us'], '400')

        self.assertEqual(path.read_bytes(), published)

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

        retry = dataset.save_frame(pixels, **identity, exposure_role='B')
        np.testing.assert_array_equal(read_frame(retry), pixels)
        roles = [row['exposure_role'] for row in self.rows(dataset)]
        self.assertEqual(roles, ['A', 'B'])

    def test_run_allocation_rechecks_destination_and_is_unique(self):
        plan = self.plan()
        allocation_id = uuid4()
        first = RunDataset(plan, self.roots, allocation_id=allocation_id)
        marker = first.folder / 'notes.txt'
        marker.write_text('prior run', encoding='utf-8')
        second = RunDataset(plan, self.roots, allocation_id=allocation_id)

        self.assertEqual(marker.read_text(encoding='utf-8'), 'prior run')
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

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX directory modes')
    def test_group_writable_destination_allows_capture(self):
        self.destination.chmod(0o775)

        with closing(RunDataset(self.plan(), self.roots)) as dataset:
            pixels = np.array([[7, 8]], dtype=np.uint8)
            path = dataset.save_frame(
                pixels,
                camera_slot='cam7',
                acquisition_order=1,
                sample=1,
                exposure_role='A',
            )

            self.assertEqual(dataset.folder.parent, self.destination)
            np.testing.assert_array_equal(read_frame(path), pixels)
            relative = path.relative_to(dataset.folder).as_posix()
            self.assertEqual(self.rows(dataset)[0]['path'], relative)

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
