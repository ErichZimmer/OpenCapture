# Acquisition run datasets

Each TIFF capture gets a fresh `run-…` directory beneath the host-authorized
destination. Allocation uses the identity of the validated destination
directory. Keep the directory together when moving it. Every frame path
uses forward slashes and is relative to the run directory.

| File | Contents |
| --- | --- |
| `experiment.yaml` | Frozen, resolved plan with embedded equipment profiles, camera formats, trigger routing, expected frames and programmed sequence timing. The destination records the root ID, relative folder and selected image layout. |
| `frames.csv` | One UTF-8 CSV row per indexed, published image. |
| `run.yaml` | Version 4 report with the run ID, layout, capture host and platform, timestamps, programmed timing in microseconds, OpenSync identity and states, per-camera counts and exposure, path collisions and outcome. |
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
its acquisition order, even if the queue rejected the first receipt and the
pair filename is still available. Other collisions use `received_000003.tif`. Both
names take the camera prefix in the Single folder layout. The incoming
frame's index row leaves sample and exposure blank. If the alternate name is
also occupied, the writer adds a numeric suffix, such as
`unpaired_000003_1.tif`, and retries exclusive publication. A collision
disqualifies success. The writer can still accept frames from draining cameras.

The report's `path_collisions` mapping gives the originally claimed path for each
frame saved under an alternate name. For example, a mapping from
`images/cam0/unpaired_000003.tif` to `images/cam0/pair_000001_a.tif`
marks sample 1 of cam0 as disputed. The `disputed_claims` mapping records
the camera, sample and role by claimed path. The writer tracks verified
roles at receipt. Each repeated role checkpoints the disputed sample and
current receipt counts before `submit` returns. Two rejected duplicates
of the same role therefore both contribute to the recovered count. A
checkpoint storage error is observable through `check` and `finish`.
Exclude every disputed sample from pair processing, even when both A and B
filenames exist.

`device_timestamp_ticks` uses the camera clock. `host_timestamp_ns` is Unix
time in nanoseconds from the host. A blank device field means unavailable.
A zero counter or timestamp is preserved. The TIFF ImageDescription tag
contains the run ID and the frame's full CSV metadata as JSON. A frame
saved after a collision also carries the originally claimed sample and
exposure so recovery can reconstruct the original claim.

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
    pixels,
    sample=1,
    exposure='A',
    verified=True,
    pairing_evidence=trigger_evidence,
    device_frame_id=frame_id,
    device_timestamp_ticks=camera_ticks,
    host_timestamp_ns=received_ns,
)
```

Pass the adapter’s two-dimensional NumPy array as `pixels`. Use `uint8` for
Mono8 and unpacked unsigned 16-bit samples in either byte order for Mono10,
Mono12 and Mono16. `submit` copies accepted pixels before it returns, so the
adapter can reuse its buffer. ImageIO v3 writes that array directly using
the Pillow TIFF plugin with raw compression. ImageIO also decodes pixels
during recovery. Both paths respect Pillow’s configured `MAX_IMAGE_PIXELS`
limit. Pairing evidence must be UTF-8 encodable and fit in one CSV field.
Pairing evidence has a portable maximum of 131072 characters. If the
capture host sets a smaller CSV field limit, that limit also applies.
The default Python CSV reader can reopen captures from hosts that have
raised their field limit.

The queue holds up to eight waiting images by default and accepts a
positive `queue_size`. Each submission reserves its place before copying
the pixels. A slow copy from mapped camera memory keeps its acquisition
order and counts toward the drain deadline. One background thread encodes
the images. It flushes each temporary sibling to disk, publishes the TIFF
exclusively, then appends
and flushes its CSV row. Staging, publication and temporary-file cleanup
use the image directory allocated for that camera. Index creation checks
the run directory identity.
Each append verifies that the opened file is the index created for this run.
Windows uses a non-replacing rename. POSIX requires hard-link support on
the destination filesystem. If flushing, syncing, closing or publishing a
completed TIFF fails, the writer retains its temporary sibling for recovery.
The report lists the sibling under `temporary_files`. Only published TIFFs
count toward the saved total.

The acquisition service polls `writer.check()` between frames. A full queue
or a write failure raises `DatasetWriteError` with the underlying exception.
An unknown camera alias also fails the run. Planned cameras can still drain.
Stop acquisition on failure and call `finish` to drain accepted frames.
A frame rejected by a full queue leaves a gap in acquisition order. When
capacity returns, the writer can accept subsequent frames from stopping
cameras. The overflow remains visible through `check` and `finish`.
After a camera supplies invalid metadata, fails to encode, or encounters a
storage error while staging its TIFF, other cameras can still submit their
already-triggered frames.
A CSV append failure also allows draining to continue. At finalization the
writer rebuilds the index from published TIFFs and reports the append error.
Frame rejections, index errors and filename collisions disqualify success.
The report records the first occurrence of each type of writer failure.
A failure to publish the report propagates to the caller.

`finish` allows 30 seconds for the image queue to drain by default. Pass
`timeout` in seconds to use the controller's drain deadline. A timeout
raises `TimeoutError` and leaves the report in progress with the run lock
held. The first call that begins draining freezes the controller's outcome,
start time, device states, cause and camera events. Retry `finish` with the
same outcome when storage can proceed. Accepted frames can still be saved,
and the report records the timeout. If the write later fails, the report
retains both causes and the retry raises the underlying write failure
through `DatasetWriteError`.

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

The writer creates the frozen plan and empty index in the new run directory.
It exercises guarded replacement on the empty index before publishing the
first `in_progress` report. If the volume rejects replacement, setup
fails before the controller arms the cameras. After draining it checks the
frozen snapshot’s SHA-256 digest, decodes the published TIFFs, and checks
their identities and embedded receipts against the index. A damaged TIFF
or a displaced snapshot or TIFF disqualifies success. The writer tracks
the file identity of its index throughout reconstruction. It also tracks
the identity and digest of the last report, including dispute checkpoints.

While the writer holds the run lock, a direct reader can open the old or
new complete report throughout publication. On Windows, the capture volume
must support filesystem transactions. The writer checks the predecessor
while its rename is pending and commits both renames together. On Linux
and macOS the filesystem must support atomic rename exchange. The writer
checks the exchanged predecessor and restores it if the name changed hands.
A filesystem that rejects the operation raises a storage error.

Use `read_run_report(run_directory)` when a live reader needs to act on a
committed outcome. On POSIX, the public YAML can contain the proposed
outcome while the exchange journal `.previous-run.yaml` exists. The
reader checks the journal and the version it read. A pending publication
raises `BlockingIOError`. After a writer interruption, use `recover_run`
to reconcile the journal and verify the dataset.

Readers in other languages can apply the same commit check. Open
`run.yaml`, record the file identity, size and modification time from
the open handle, then read the YAML. After reading, check for
`.previous-run.yaml`. If it exists, retry. Before using the outcome,
verify that the public path still identifies the version read. This last
check detects a proposal that rolled back while the reader held it open.

Success requires start evidence, terminal `IDLE`,
exact counts from every camera, verified A/B roles where applicable, and
no reported overtrigger or failure. Inspect `causes` in unsuccessful runs.

## Restart and recovery

Call `recover_run(run_directory)` on a host-selected run directory after a
writer process stops. A per-run lock excludes a live writer. Recovery checks
terminal reports against the available run identity evidence. Before returning
an existing `success` report, it checks the snapshot and reads the receipt
and pixels through the same open TIFF. A missing or displaced file raises
`DatasetWriteError` so the caller can restore the dataset and retry. For an
`in_progress` run, recovery performs the following steps.

1. Check the frozen snapshot against the report. New snapshots record the
   run ID in a YAML comment, so two captures with identical plans can still
   be distinguished after moving a directory. For a renamed legacy run
   without that comment, a readable TIFF receipt must identify the run
   and conflicting run IDs require inspection. Recovery checks each TIFF's run ID,
   camera, path and format, then decodes its pixels.
2. Rebuild `frames.csv` from those TIFFs through a temporary file. This
   restores omitted or torn rows, including their timestamps. When multiple
   published files claim one camera acquisition order, recovery lists every
   conflicting path in `index_issues` and omits all of them from the index.
   The recovered rows are sorted by camera and acquisition order. When
   reconstruction changes an existing index, its previous bytes remain in
   `.retained-frames.csv-…`. This preserves torn rows and competing CSV
   contents during live repair and recovery.
3. Record each unreadable TIFF or staged sibling in `index_issues` and
   continue indexing readable images. A receipt whose pairing evidence
   exceeds the CSV field limit stays in its original TIFF and is listed
   in `index_issues`. List orphaned
   `.frame-*` and `.write-*` siblings in `temporary_files`. They remain
   available for inspection and contribute zero saved frames. For each complete
   staged TIFF, `staged_frames` maps its temporary path to its decoded frame
   metadata. Use that path with `imageio.v3.imread` to retrieve its pixels. A complete
   temporary TIFF with a competing claim supplies evidence for
   `disputed_claims` if alternate publication was interrupted. A temporary
   and published TIFF with identical contents represent the same receipt
   even when copying the dataset gave them distinct file identities.
4. Atomically publish the `interrupted` outcome. Received counts include
   receipts observed at a dispute checkpoint and any later acquisition
   orders recovered from published or complete staged TIFFs.
   The field `received_exact: false` identifies this lower bound. Buffered
   frames and controller observations held only in memory may be lost.

A complete staged dispute checkpoint carries its SHA-256 digest in its
filename. Recovery merges its claims and received counts even when the
process stopped before replacing `run.yaml`.

After an interrupted metadata replacement, recovery uses the digests in
the replacement journal to identify the surviving files. It keeps the
journaled copy under `.retained-…` for inspection. For an older journal
with a vacant public name, it restores the parked predecessor. Conflicting
versions require inspection and their bytes remain available.

Calling `recover_run` again on a previously scanned run reconciles the
current TIFFs. A temporarily absent frame rejoins the index when restored,
even if the earlier scan found every visible file readable. Each camera
receipt appears at most once. If the frozen snapshot is missing or damaged,
an unsuccessful run records the fault and uses the original run directory
or matching TIFF receipts to identify the capture. A conflicting snapshot
marker or conflicting receipts in an unidentified directory require
inspection. The same operation recovers a crash during index
reconstruction or before report replacement.

If allocation stopped before the first `run.yaml` was published, recovery
reads `destination.image_layout` from the frozen experiment.
It creates a missing CSV header and any missing image directories after
checking that the existing index and layout contain no frames. The report
records zero frames, an unknown creation time and any staged siblings.

If the process stopped before staging any snapshot bytes, the empty
allocated run receives a header-only index and an interrupted report.
Its experiment, layout, mode and sample count are null. Its camera map
is empty. If the writer had already opened the snapshot staging file,
recovery lists its zero-byte sibling in `temporary_files`.

If the process stopped just before publishing `experiment.yaml`, recovery
checks the staged snapshot against the SHA-256 digest in its temporary name
and restores its exact bytes. It preserves the staged copy. For an older
generic temporary name, recovery checks that the snapshot ends with the
complete sequence derived from the plan. An ambiguous or incomplete snapshot
requires inspection.

Recovery also reads version 1 through 3 reports and TIFFs. For an older
snapshot missing its initial report and layout setting, an existing camera
directory identifies the per-camera layout. With no surviving layout
evidence, the version 4 interrupted report records `image_layout: null`.
Older datasets can lack the original claim for a duplicate role. When a
version 1 report records a collision, review the acquisition evidence before
selecting pairs.
