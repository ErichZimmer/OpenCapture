# Acquisition run datasets

Each TIFF capture gets a fresh `run-…` directory beneath the host-authorized
destination. Keep the directory together when moving it. Every frame path
uses forward slashes and is relative to the run directory.

| File | Contents |
| --- | --- |
| `experiment.yaml` | Frozen, resolved plan with embedded equipment profiles, camera formats, trigger routing, expected frames and programmed sequence timing. The destination keeps the root ID and relative folder. |
| `frames.csv` | One UTF-8 CSV row per indexed, published image. |
| `run.yaml` | Version 2 report with the run ID, layout, timestamps, first and last known device states, counts, path collisions and outcome. |
| `images/` | Uncompressed grayscale TIFFs. Mono8 uses an 8-bit sample. Mono10, Mono12 and Mono16 keep their original values in unsigned 16-bit samples. |

## Layout and frame identity

| Capture | Per camera | Single folder |
| --- | --- | --- |
| Single exposure or autocorrelation | `images/cam0/frame_000001.tif` | `images/cam0_frame_000001.tif` |
| Verified A/B | `images/cam0/pair_000001_a.tif`, `images/cam0/pair_000001_b.tif` | `images/cam0_pair_000001_a.tif`, `images/cam0_pair_000001_b.tif` |
| Unverified A/B | `images/cam0/unpaired_000003.tif` | `images/cam0_unpaired_000003.tif` |

The index identifies the camera by alias and serial. Acquisition order
starts at one independently for each camera. Single images use their
supplied sample number or, when unavailable, their acquisition order.
An empty sample field means the intended sample was unknown.

For A/B, acquisition supplies the verified one-based sample and the
exposure role (`A` or `B`). The optional `pairing_evidence` field keeps
the acquisition service's explanation of the trigger or camera evidence.
The writer indexes an image with incomplete
evidence as `unpaired` and leaves sample and exposure blank. Device frame
IDs and timestamps are recorded as observed. To select a pair, require
both verified roles for the same run, camera and sample, and check the
report for acquisition faults.

If a frame's intended filename is occupied, the first file stays in place.
A duplicate verified A/B role gets an `unpaired_000003.tif` name based on
its acquisition order. Other collisions use `received_000003.tif`. Both
names take the camera prefix in the Single folder layout. The incoming
frame's index row leaves sample and exposure blank. The collision fails
the run even if all received images were saved.

The report's `path_collisions` mapping gives the occupied path for each
frame saved under an alternate name. For example, a mapping from
`images/cam0/unpaired_000003.tif` to `images/cam0/pair_000001_a.tif`
marks sample 1 of cam0 as disputed. Exclude that sample from pair processing
even when both A and B filenames exist.

`device_timestamp_ticks` uses the camera clock. `host_timestamp_ns` is Unix
time in nanoseconds from the host. A blank device field means unavailable.
A zero counter or timestamp is preserved. The TIFF ImageDescription tag
contains the run ID and the frame's full CSV metadata as JSON. A frame
saved after a collision also carries the originally claimed sample and
exposure so recovery can reconstruct the occupied path.

## Using the writer

Create a writer from a resolved plan with TIFF saving enabled. Pass the
host's trusted root mapping again so the writer can recheck the destination
at creation. For a saved project, pass its creation-time `imageLayout`
value. Standalone captures default to `Per camera`.

```python
from opencapture.dataset import DatasetWriter

writer = DatasetWriter(plan, roots, image_layout=project['imageLayout'])
writer.submit(
    'cam0',
    original_image,
    sample=1,
    exposure='A',
    verified=True,
    pairing_evidence=trigger_evidence,
    device_frame_id=frame_id,
    device_timestamp_ticks=camera_ticks,
    host_timestamp_ns=received_ns,
)
```

`submit` copies the Pillow image, so acquisition can immediately reuse its
buffer. The queue holds up to eight waiting images by default and accepts a
positive `queue_size`. One background thread encodes the images. It flushes
each temporary sibling to disk, publishes the TIFF exclusively, then appends
and flushes its CSV row. Windows uses a non-replacing rename. POSIX requires
hard-link support on the destination filesystem.

The acquisition service polls `writer.check()` between frames. A full queue
or a write failure raises `DatasetWriteError` with the underlying exception.
Stop acquisition on failure and call `finish` to drain accepted frames.
The report records the first writer error. A failure to publish the report
propagates to the caller.

`finish` allows 30 seconds for the image queue to drain by default. Pass
`timeout` in seconds to use the controller's drain deadline. A timeout
raises `TimeoutError` and leaves the report in progress with the run lock
held. Call `finish` again when storage can proceed. Accepted frames can
still be saved and the timeout is recorded as a failure.

```python
report = writer.finish(
    'success',
    started_at=observed_start_iso8601,
    first_device_state='RUNNING',
    last_device_state='IDLE',
    camera_events={'cam0': {'event_support': True, 'events': {'overtrigger': 0}}},
)
```

Use `failed` or `aborted` with a `cause` for acquisition failure or operator
stop. The controller supplies observed device state and start time. Each
camera has independent expected, received, saved and unpaired counts.
Event support can be true, false or unknown (null). A supported event with
a count of zero records an observation. Omitted support remains unknown.

The initial outcome is `in_progress`. After the writer drains, it atomically
replaces the report. Success requires start evidence, terminal `IDLE`,
exact counts from every camera, verified A/B roles where applicable, and
no reported overtrigger or failure. Inspect `causes` in unsuccessful runs.

## Restart and recovery

Call `recover_run(run_directory)` on a host-selected run directory after a
writer process stops. A per-run lock excludes a live writer. Recovery
returns an existing final report. For an `in_progress` run it performs
the following steps.

1. Read the published TIFFs. Check the embedded run and camera identity,
   path and format, and decode the pixels.
2. Rebuild `frames.csv` from those TIFFs through a temporary file. This
   restores omitted or torn rows, including their timestamps. Each camera
   acquisition order enters the index at most once. Use the order column
   to sort a recovered index.
3. Record unreadable or inconsistent TIFFs in `index_issues`. List orphaned
   `.frame-*` and `.write-*` siblings in `temporary_files`. They remain
   available for inspection and contribute zero saved frames.
4. Atomically publish the `interrupted` outcome. Received counts reflect
   the highest recoverable order per camera. `received_exact: false`
   identifies this lower bound. Buffered frames and controller observations
   that existed only in memory may be lost.

Running recovery again returns the published report. A crash during index
reconstruction or before report replacement can be recovered by the same
operation. If allocation stopped before the first `run.yaml` was published,
the directory has no initialized writer or accepted frames.

Recovery also reads version 1 reports and TIFFs. Those datasets can lack
the original claim for a duplicate role. When a version 1 report records a
collision, review the acquisition evidence before selecting pairs.
