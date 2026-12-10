import csv
import json
from contextlib import contextmanager
from io import SEEK_END, StringIO, TextIOWrapper
from pathlib import Path
from uuid import uuid4

import imageio.v3 as iio
import numpy as np
import yaml
from PIL import Image

from .adapters.camera import validate_frame_pixels
from .projects.folders import capture_destination
from .validation import ProjectError, settings_changes


_INDEX_FIELDS = (
    'path',
    'camera_slot',
    'acquisition_order',
    'sample',
    'exposure_role',
    'device_frame_id',
    'device_timestamp_ticks',
    'interframe_us',
)


def read_frame(path):
    return iio.imread(path, plugin='pillow', index=0)


@contextmanager
def _output_file(path, *, stage_name=None, replace=False):
    output = path.with_name(stage_name) if stage_name else path
    stream = output.open('xb')
    try:
        with stream:
            yield stream

        if stage_name:
            if not replace and (path.exists() or path.is_symlink()):
                raise FileExistsError(path)
            output.replace(path)
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def _write_tiff(path, pixels, metadata, *, stage_name=None):
    with _output_file(path, stage_name=stage_name) as stream:
        iio.imwrite(
            stream,
            pixels,
            extension='.tif',
            plugin='pillow',
            compression='raw',
            tiffinfo={270: json.dumps(metadata)},
        )


def _yaml_bytes(document):
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    return text.encode('utf-8')


def _index_append_offset(index):
    end = index.seek(0, SEEK_END)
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
    with (directory / 'frames.csv').open(mode, buffering=0) as index:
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
    def __init__(
        self,
        plan,
        roots,
        image_layout=None,
        *,
        initialize_images=True,
        allocation_id=None,
    ):
        snapshot = plan.as_dict()
        if image_layout is None:
            image_layout = snapshot.get('image_layout', 'Per camera')
        settings = settings_changes({'imageLayout': image_layout})
        self._per_camera = settings['imageLayout'] == 'Per camera'
        self._roles = snapshot['sequence']['frame_roles']
        self._interframe_us = snapshot['capture']['interframe_us']
        self._formats = {}
        self._rois = {}

        for camera in snapshot['cameras']:
            slot = camera['alias']
            self._formats[slot] = camera['pixel_format']
            self._rois[slot] = camera.get('roi')

        selection = snapshot['destination']
        destination = capture_destination(
            roots,
            selection['root'],
            selection['folder'],
        )
        if destination.parts != Path(selection['path']).parts:
            message = 'The capture destination changed after validation.'
            raise ProjectError(message)

        self.closed = False
        self.first_image = None
        self._stage_name = f'{uuid4().hex}.tmp'

        while True:
            run_id = allocation_id or uuid4()
            self.folder = destination / f'run_{run_id.hex}'
            try:
                self.folder.mkdir()
            except FileExistsError:
                allocation_id = None
                continue
            break

        if initialize_images:
            self.initialize_images()

    def initialize_images(self):
        images = self.folder / 'images'
        images.mkdir()
        if self._per_camera:
            for slot in self._formats:
                (images / slot).mkdir()

        _write_index_row(self.folder, _INDEX_FIELDS, header=True)

    def close(self):
        self.closed = True

    def reclaim_staging(self):
        # A stopped Sharpness writer may leave its staging file here.
        images = self.folder / 'images'
        parents = [self.folder]
        if self._per_camera:
            parents.extend(images / slot for slot in self._formats)
        else:
            parents.append(images)

        for parent in parents:
            (parent / self._stage_name).unlink(missing_ok=True)

    def write_yaml(self, name, document):
        if name not in ('experiment.yaml', 'run.yaml'):
            raise ValueError('Unknown acquisition metadata file.')
        if self.closed and name != 'run.yaml':
            raise ValueError('The dataset is closed.')

        path = self.folder / name
        with _output_file(
            path,
            stage_name=self._stage_name,
            replace=name == 'run.yaml',
        ) as stream:
            stream.write(_yaml_bytes(document))

    def report_matches(self, report):
        try:
            actual = (self.folder / 'run.yaml').read_bytes()
        except FileNotFoundError:
            return False
        return actual == _yaml_bytes(report)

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
            (item['camera_slot'], item['acquisition_order']): item
            for item in outstanding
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

        with (self.folder / 'frames.csv').open('r+b') as index:
            index.readline()
            while True:
                start = index.tell()
                line = index.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    index.truncate(start)
                    break

                row = next(csv.reader([line.decode('utf-8')]))
                path, slot, order, sample, role, *_ = row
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
                stream = (self.folder / relative).open('rb')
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
                message = 'TIFF identity differs from the pending write'
                raise ValueError(f'{message}: {relative}')

            self._append_frame_row(metadata)
            count_frame(
                relative, slot, identity['sample'], identity['exposure_role'],
            )

        return saved, completed, unpublished

    def _append_frame_row(self, metadata):
        fields = {**metadata, 'interframe_us': self._interframe_us}
        _write_index_row(self.folder, [fields[key] for key in _INDEX_FIELDS])

    def _frame_path(self, camera_slot, acquisition_order, sample, exposure_role):
        name = _frame_name(
            self._roles, acquisition_order, sample, exposure_role,
        )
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
        with Image.open(self.folder / original) as image:
            metadata = json.loads(image.tag_v2[270])
            pixels = np.array(image)

        metadata.update(identity)
        _write_tiff(
            self.folder / identity['path'], pixels, metadata,
            stage_name=self._stage_name,
        )

    def complete_samples(self, through, progress=None):
        expected = {
            (slot, role) for slot in self._formats for role in self._roles
        }
        identities = {}
        path = self.folder / 'frames.csv'
        with path.open(encoding='utf-8', newline='') as index:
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
            sample for sample, members in identities.items()
            if members == expected
        }

    def publish_confirmed_index(self, samples=None, progress=None):
        path = self.folder / 'frames.csv'
        first_image = None
        staged_file = _output_file(
            path, stage_name=self._stage_name, replace=True,
        )
        with staged_file as staged:
            with (
                path.open(encoding='utf-8', newline='') as original,
                TextIOWrapper(staged, encoding='utf-8', newline='') as output,
            ):
                writer = csv.DictWriter(output, fieldnames=_INDEX_FIELDS)
                writer.writeheader()
                for row in csv.DictReader(original):
                    order = int(row['acquisition_order'])
                    sample = (order - 1) // len(self._roles) + 1
                    if samples is None or sample in samples:
                        slot = row['camera_slot']
                        row.update(self._confirmed_identity(slot, order))
                    if first_image is None:
                        first_image = self.folder / row['path']

                    writer.writerow(row)
                    if progress is not None:
                        progress()

        return first_image

    def discard_frame_copy(self, slot, order, *, confirmed):
        if confirmed:
            identity = self._confirmed_identity(slot, order)
            relative = Path(identity['path'])
        else:
            relative = self._frame_path(slot, order, None, None)

        (self.folder / relative).unlink(missing_ok=True)

    def validate_pixels(self, camera_slot, pixels):
        if camera_slot not in self._formats:
            raise ValueError('Choose an assigned camera slot.')

        validate_frame_pixels(
            pixels,
            self._formats[camera_slot],
            self._rois[camera_slot],
        )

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
        staged=False,
    ):
        """
        Publish a grayscale frame and append its identity to frames.csv.

        Supply a two-dimensional NumPy array of unsigned samples matching
        the assigned camera_slot. acquisition_order and known sample
        numbers start at one for each camera. Use a plan exposure_role,
        or None for an unresolved exposure. Its sample may be None.

        Returns the published TIFF path. Invalid pixels or identities
        raise ValueError. Filename collisions raise FileExistsError.
        Encoder and index I/O errors propagate to the caller.
        """
        if self.closed:
            raise ValueError('The dataset is closed.')
        self.validate_pixels(camera_slot, pixels)
        relative = self._frame_path(
            camera_slot, acquisition_order, sample, exposure_role,
        )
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
        path = self.folder / relative
        _write_tiff(
            path,
            pixels,
            metadata,
            stage_name=self._stage_name if staged else None,
        )

        self._append_frame_row(metadata)

        return path
