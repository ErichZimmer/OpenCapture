# Acquisition TIFFs and frame index

Each capture run gets a fresh `run_…` directory under the destination in
its validated plan. The directory contains `frames.csv` and `images/`.
To open an indexed TIFF, join the run directory with the row's `path`.

## Saving and reading a frame

Create one `RunDataset` with the same trusted roots used to validate the
plan. The writer opens that destination to allocate the run and holds
a directory handle for subsequent TIFF and index writes. Keep the run
at its original path while capturing. Call `close()` when writing ends.

On POSIX, choose a destination owned by the capture account or root.
If the group or other users can write to it, set the sticky bit so the
new run keeps its name while the writer opens it. The new run directory
must be owned by the capture account and writable only by that account.
A volume with fixed `0755` directory permissions meets this requirement
when mounted with the capture account as owner.

For a saved project, pass its `imageLayout` setting. YAML callers
can omit the layout to use `Per camera`.

```python
from contextlib import closing

from opencapture.dataset import RunDataset, read_frame

with closing(RunDataset(plan, roots, image_layout='Single folder')) as dataset:
    path = dataset.save_frame(
        pixels,
        camera_slot='cam2',
        acquisition_order=5,
        sample=3,
        exposure_role='A',
    )

restored = read_frame(path)
```

`pixels` is a two-dimensional NumPy array. Supply `uint8` for Mono8 and
`uint16` for unpacked Mono10, Mono12, or Mono16. The TIFF stores one
uncompressed grayscale image and preserves the original sample values,
including higher-depth samples in their 16-bit container.

## Frame identity and filenames

The capture controller supplies each frame's assigned slot, acquisition
order, sample number, and exposure role. Order and sample are one-based
within each camera. Call `save_frame` synchronously in acquisition order
from the single owner of the run. The writer records the supplied identity.

| Exposure role | Per camera | Single folder |
| --- | --- | --- |
| `single_exposure` or `autocorrelation` | `images/cam2/frame_000003.tif` | `images/cam2_frame_000003.tif` |
| `A` | `images/cam2/pair_000003_a.tif` | `images/cam2_pair_000003_a.tif` |
| `B` | `images/cam2/pair_000003_b.tif` | `images/cam2_pair_000003_b.tif` |
| Unresolved A/B role at order 5 | `images/cam2/unpaired_000005.tif` | `images/cam2_unpaired_000005.tif` |

For an unresolved A/B exposure, pass `exposure_role=None`. Pass the sample
number if known, or `sample=None`. The filename uses acquisition order
and the CSV leaves each unknown field empty.

## Publication and indexing

Read `frames.csv` as UTF-8 CSV with the columns `path`, `camera_slot`,
`acquisition_order`, `sample`, and `exposure_role`. Paths are relative
to the run directory and use forward slashes in both layouts.

The writer encodes a temporary sibling, publishes the complete TIFF at
its final name, then appends the row. An encoding or publication failure
leaves earlier images and index rows intact. A filename collision raises
`FileExistsError`. An index I/O failure propagates to the controller and
leaves the published TIFF available.
