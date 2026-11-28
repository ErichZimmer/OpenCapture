# Acquisition TIFFs and frame index

Each capture run gets a fresh `run_…` directory under the destination in
its validated plan. The directory contains `experiment.yaml`, `run.yaml`,
`frames.csv`, and `images/`.
To open an indexed TIFF, join the run directory with the row's `path`.

## Saving and reading a frame

Create one `RunDataset` with the same trusted roots used to validate the
plan. The writer opens that destination to allocate the run and holds
a directory handle for subsequent TIFF and index writes. Keep the run
at its original path while capturing. Call `finish()` to publish the
controller's outcome. Calling `close()` alone releases the handle and
leaves the run open for recovery.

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
    report = dataset.finish('aborted', stop_source='operator')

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

The writer embeds the run ID, the frame's position in publication order,
and its five index fields as JSON in the TIFF ImageDescription. It encodes
a temporary sibling, publishes the complete TIFF at its final name, then
appends the row. An encoding or publication failure leaves earlier images
and index rows intact. A filename collision raises
`FileExistsError`. An index I/O failure propagates to the controller and
leaves the published TIFF available.

## Snapshot and run report

At allocation, the writer freezes the resolved experiment, including
the equipment profiles, camera serials, expected frame counts, and
programmed timing. The snapshot identifies the destination by root ID
and relative folder and records the selected image layout. The writer
prepares the snapshot in a private `.allocating-…` directory and renames
the directory to its final `run_…` name. A process exit or I/O failure
before that rename can leave a private allocation directory for inspection.

The version 1 `run.yaml` starts with outcome `in_progress` and zero saved
counts. It records the run ID, mode, planned samples, each camera's
serial and expected frame count, and links to the snapshot and index.
After draining, the controller calls `finish('success')`, `finish('failed')`,
or `finish('aborted')`. It can supply `started_at` (an ISO 8601 timestamp),
`first_device_state`, `last_device_state`, `stop_source`, and `cause`.
The writer publishes the final report by atomic replacement. It records
the final saved count per camera and a UTC finish time. If a CSV append
raised an error, finalization rebuilds the index before publishing the
report. Capture and device outcomes come from the controller.

## Recovering a stopped process

Once the capture controller owns the host lock and the previous writer
has exited, pass the allocated run directory to the recovery function.

```python
from opencapture.dataset import recover_run

report = recover_run(run_directory)
saved = report['cameras']['cam2']['saved']
```

Recovery reads the frozen plan even when setup stopped before creating
the image directories, CSV header, or first report. It rebuilds the CSV
in publication order from the identities in the final TIFFs. Each
published frame contributes one row and one saved count. An unresolved
role stays empty, and its supplied sample number survives. Temporary
siblings named `<32 hex digits>.tmp` stay available for inspection and
appear under `temporary_files` in the recovered report.

Recovery atomically replaces the CSV before publishing the
`interrupted` report. Its finish time records when recovery established
the outcome. Even a full set of images retains that outcome. A retry
after either replacement is safe. A run with a final report returns that
report immediately. Recovery leaves published TIFF bytes intact.

Runs created by the earlier TIFF-only writer remain readable through
their original CSV and `read_frame`. Rebuilding a missing row requires
the frozen snapshot and the embedded frame identity introduced here.
