"""
Store acquisition frames as TIFFs with a run-relative CSV index.

Create a RunDataset for a validated capture plan and call save_frame from
the capture controller in acquisition order. Use read_frame for readback.
"""

import csv
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp

import imageio.v3 as iio
import numpy as np

from .project_folders import capture_destination
from .validation import ProjectError, settings_changes

_INDEX_FIELDS = (
    'path',
    'camera_slot',
    'acquisition_order',
    'sample',
    'exposure_role',
)


def read_frame(path):
    """
    Read the original grayscale pixels from one saved frame.

    Pass the TIFF path returned by save_frame. Returns a two-dimensional
    unsigned NumPy array. File and decoder errors propagate to the caller.
    """
    return iio.imread(path, plugin='pillow', index=0)


def _publish_tiff(path, pixels):
    temporary = NamedTemporaryFile(
        dir=path.parent,
        suffix='.tmp',
        delete=False,
    )
    staged = Path(temporary.name)

    try:
        with temporary:
            iio.imwrite(
                temporary,
                pixels,
                plugin='pillow',
                extension='.tif',
                compression='raw',
            )

        # The controller is the sole writer. POSIX rename replaces an
        # existing entry, including a dangling symlink, unless checked.
        if os.path.lexists(path):
            raise FileExistsError(path)
        staged.rename(path)
    finally:
        staged.unlink(missing_ok=True)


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


class RunDataset:
    """
    Own the TIFFs and frames.csv for one newly allocated run directory.

    Pass a validated CapturePlan, its trusted roots mapping, and the
    project's image_layout ('Per camera' or 'Single folder'). The folder
    attribute gives the new run directory. Initialization raises
    ProjectError if the selected destination or layout is invalid, or
    OSError if the directory or its initial contents cannot be created.
    One controller calls save_frame synchronously for this run.
    """

    def __init__(self, plan, roots, image_layout='Per camera'):
        settings = settings_changes({'imageLayout': image_layout})
        self._per_camera = settings['imageLayout'] == 'Per camera'

        snapshot = plan.as_dict()
        self._roles = snapshot['sequence']['frame_roles']
        self._formats = {}
        for camera in snapshot['cameras']:
            self._formats[camera['alias']] = camera['pixel_format']

        selection = snapshot['destination']
        destination = capture_destination(
            roots,
            selection['root'],
            selection['folder'],
        )
        if destination != Path(selection['path']):
            message = 'The capture destination changed after validation.'
            raise ProjectError(message)

        self.folder = Path(mkdtemp(prefix='run_', dir=destination))
        images = self.folder / 'images'
        images.mkdir()
        if self._per_camera:
            for slot in self._formats:
                (images / slot).mkdir()

        self._index = self.folder / 'frames.csv'
        with self._index.open('x', encoding='utf-8', newline='') as index:
            csv.writer(index).writerow(_INDEX_FIELDS)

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
        Encoder, publication and index I/O errors propagate to the caller.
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
        if self._per_camera:
            relative = Path('images', camera_slot, name)
        else:
            relative = Path('images', f'{camera_slot}_{name}')

        path = self.folder / relative
        _publish_tiff(path, pixels)

        row = (
            relative.as_posix(),
            camera_slot,
            acquisition_order,
            sample,
            exposure_role,
        )
        with self._index.open('a', encoding='utf-8', newline='') as index:
            csv.writer(index).writerow(row)

        return path
