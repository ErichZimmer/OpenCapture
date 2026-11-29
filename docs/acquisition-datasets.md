# Acquisition TIFFs and frame index

Each capture run gets a fresh `run_…` directory under the destination in
its validated plan. A controller run contains `experiment.yaml`,
`run.yaml`, `frames.csv` and `images/`.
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

The effective YAML records the project's `imageLayout` as `image_layout`.
An input YAML may select `Single folder` or `Per camera`. Omitting the
field selects `Per camera`. Replaying an effective YAML retains its layout.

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
including higher-depth samples in their 16-bit container. TIFF tag 270 (ImageDescription) contains JSON with the frame's index fields and the requested pixel format.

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
| Unresolved frame at order 5 | `images/cam2/unpaired_000005.tif` | `images/cam2_unpaired_000005.tif` |

For an unresolved exposure, pass `exposure_role=None`. Pass the sample
number if known, or `sample=None`. The filename uses acquisition order
and the CSV leaves each unknown field empty.

## Publication and indexing

Read `frames.csv` as UTF-8 CSV with the columns `path`, `camera_slot`,
`acquisition_order`, `sample`, `exposure_role`, `device_frame_id`, and
`device_timestamp_ticks`. The last two fields are empty when unavailable.
Camera timestamps are raw device ticks. Paths are relative
to the run directory and use forward slashes in both layouts.

The writer encodes a temporary sibling, publishes the complete TIFF at
its final name, then appends the row. An encoding or publication failure
leaves earlier images and index rows intact. A filename collision raises
`FileExistsError`. An index I/O failure propagates to the controller and
leaves the published TIFF available. After a partial append, the writer
truncates the index to the last committed row. If that repair fails,
the next append restores the boundary. After any failed frame write,
the controller also reconciles the final index before reporting counts.
It compares each missing row with the identity embedded in its published
TIFF. A match restores the row without re-encoding the pixels. Repaired
rows can appear at the end of the CSV. Use the acquisition order column
to order each camera's frames. The report retains the I/O failure.
If 64 failed frames are already waiting for storage, the next failed
frame stays in the write queue. The controller limits further camera
reads while the writer recovers. It retries retained pixels only after
confirming that both the TIFF and its index row are absent. If the retry
or its acknowledgement fails, cleanup keeps the pixels until it can
verify publication. Restoring storage lets cleanup finish the dataset.

## Run metadata and partial samples

`experiment.yaml` contains the resolved plan, including equipment profiles,
the programmed sequence, camera serials and the expected frame counts.
`run.yaml` initially records Preparing. The controller replaces it after
draining and closing the devices. The final report records the run ID,
state timestamps in UTC, device observations, faults and the outcome.
For CLI simulations, `run.yaml` records `capture_source: simulated`.
Other hosts can supply `capture_source` when constructing the controller.
Its default is `unspecified`.

The writer allocates the dataset and publishes both initial YAML files
under separate five-second I/O deadlines before the controller opens a
device. A setup timeout finalizes the run as failed and releases the host.
The controller selects the intended directory name before allocation. The
writer creates the directory exclusively and transfers a duplicate of the
open directory handle before inspecting its filesystem identity. If that
inspection stalls or fails, a new writer can verify the pinned directory
and publish the failure report there. Cleanup retains the handle if the
original writer still needs to exit. Publishing the report requires a
matching filesystem identity.
For each slot, `received` counts delivered images and `saved` counts
successful TIFF and index writes, including unpaired images.

Each camera enqueues its own frames as they arrive. A delayed camera can
catch up while the writer saves another camera's TIFFs. The initial index
records each image by camera and acquisition order. The controller compares
sample numbers, exposure roles and trigger timing independently of writing
the pixels. A completed sample contains every planned role on every camera.

After draining, the controller uses the saved rows to confirm the identities
of complete samples. A missing, conflicting or extra frame leaves its
original TIFF available for inspection. Earlier verified samples retain
their identities. A write failure cannot count a missing TIFF toward a
complete sample.

Basler counters observe local camera inputs or accepted FrameStart events.
A pulse that misses a camera input leaves no gap in its local counter.
During a physical run, each stream's TIFFs are therefore indexed as
unpaired through the end of a finite sequence.

For every exposure role, OpenCapture brackets each camera's timestamp
latch on the host clock before arming and after reading a frame. It
bounds exposure time between those latches using the qualified minimum
and maximum camera tick rates, then applies the camera profile's measured
trigger delay and jitter. The resulting windows for
each trigger must overlap across cameras and be distinct from those for
the preceding trigger. Double Exposure checks A across all cameras, then B.
A frame delivered during drain can be confirmed when its common trigger
window ends before the host sends the query that returns terminal status.
This excludes the time spent waiting for the firmware's reply and error
acknowledgement. If a software-started burst finishes between polls, the
START write completion and the first post-start IDLE bound its trigger
window. The adapter records the transmission timestamp before reading
the firmware acknowledgement. When a later active status establishes
execution, an earlier quiet reply still bounds its start. An exposure
that predates or overlaps that reply stays unpaired.

For physical start, wait for **Armed** before pressing Run. The adapter
records when OpenSync acknowledges enabling its clock. An exposure with
a trigger window before that boundary stays unpaired, even if its pixels
arrive after the operator presses Run.
When no active status was sampled, the complete waveform must fit between
the recorded IDLE queries, including the final illumination pulse.

On each camera, A-to-B spacing must agree with the interframe time within
twice the qualified trigger jitter plus one camera clock tick. The gap
between pairs must be distinguishable from A-to-B. Free-run capture
checks successive sample starts against the programmed period and the
synchronizer profile's qualified host-relative period tolerance. A timing
conflict stops the sequence and leaves the provisional TIFFs unpaired.
At finalization the controller also checks unmatched grabs against each
candidate sample's programmed trigger windows. Two plausible originals
for one exposure stay unpaired. Independent complete samples keep their
labels. While a grab is pending in cleanup, the writer retains the
unpaired names and descriptions until the camera finishes draining.

One physical camera taking repeated externally timed samples has no
independent sample reference. Apply and capture report the limitation
before programming the outputs, including in Double Exposure.

After a verified completion the writer prepares the numbered TIFFs,
atomically replaces the index, then removes the unpaired copies. The
project tree and viewer resolve images using the run folder, camera and
acquisition order. An open download finishes from its original file handle.
Allow disk space for both copies during confirmation. If the index
acknowledgement is lost, cleanup reads the published index before
removing either copy. A locked TIFF can be retried after other unused
copies have been removed. The index retains
unresolved exposures under their original unpaired names. Double
Exposure requires an input-edge counter on every camera.

Frames delivered before an ordered overtrigger or overflow can still
complete a sample when their peers arrive. A separate fault notification
has no position in the frame stream, so only samples already matched
across all cameras retain their identities.

An operator or observed physical stop records an abort. An extra frame,
an overtrigger or a forward input-counter gap marks the run failed.
With `on_overtrigger: stop`, the controller requests a device stop if
the sequence is still active. With `continue`, it collects through the
end of the finite sequence. Either choice preserves extra frames under
unpaired names. The final report also records missing frames discovered
during drain. A skipped grab or
regressing counter reports buffer loss and requests a stop. An explicit conflicting
sample index or role still stops the sequence under either policy.
A stop during preparation cancels the remaining setup. The controller
also drains a camera whose arm acknowledgement was lost. It checks the
device status after programming for both start modes and again before a
software start. A fresh physical abort cancels the pending start. The
controller reads the current device status before classifying interrupted
frames or stream ends received in the same poll. An interrupted frame
can supply just a sample index or exposure role. When the supplied field
matches the expected exposure, the frame is saved as unpaired. A
conflicting field is recorded as a fault. The operator can read
progress and request a stop while a start acknowledgement is pending.

After observing execution in free-run mode, the controller allows one
programmed period per sample and warm-up trigger, plus five seconds for
completion. Hardware-timed samples follow the external trigger source.
After all frames arrive, the controller allows time for any programmed
illumination remaining after the last camera edge, then five seconds
for terminal status. Observing disarming or aborting starts the terminal
wait immediately. The five-second stop confirmation window starts when
the controller issues the command and includes acknowledgement time.

After a terminal observation, each stream can deliver in-flight frames
until it confirms the frame stream has ended and its diagnostic queue is
empty. A failed frame read, diagnostic read or finish signal is recorded.
The controller continues draining the camera and retains recoverable
frames with uncertain roles as unpaired. A Basler grab whose metadata
cannot be read still supplies its copied pixels and a diagnostic.
FrameStart-only cameras use the transfer grace for outstanding results.
The controller allows a separate bounded interval for the final SDK poll.

If a camera read crosses the five-second drain deadline, its frames are
saved as unpaired. The run fails and the controller allows another five
seconds to recover buffered frames. If the device stop could not be
confirmed, the Basler adapter issues AcquisitionStop on the camera.
The host grab queue remains open for buffered results while the controller
continues polling OpenSync. If AcquisitionStop stalls, other cameras
can drain. The host stays reserved until cleanup observes the outstanding
call and releases the camera. A rejected camera cutoff records a fault
and gives buffered frames a bounded drain attempt.
A late terminal status gives the cameras a fresh five seconds to release
buffered frames. Those frames are saved as unpaired and the original
stop deadline fault stays in the report.

A disconnect records a camera fault and the host drains completed pylon
results. At cutoff, the adapter retains the observed line-counter value.
A buffered grab can account for a pending edge. An edge still missing
after transfer settlement is recorded as a count fault.

The capture worker retrieves bounded batches of ready grab results between
OpenSync status exchanges. One writer process publishes TIFFs and index
rows in delivery order. When at least 64 writes are outstanding, the
controller pauses frame reads. Each stream
exposes pending overtrigger and overflow events through `read_event()` so
the controller can still observe faults and stop the device. Time spent
waiting for writer capacity is excluded from the camera drain window.
Every confirmed terminal status starts a fixed five-second window for
new exposures, including an early IDLE on a long plan. A Basler still
grabbing at that boundary receives AcquisitionStop. The controller keeps
its host buffers open for retrieval, including results whose timestamp
could not be read. A stream without a hardware cutoff can identify its
remaining accepted frames by count or trigger time. Writer backpressure
does not extend the window for accepting unrelated exposures.

A lost writer connection or five seconds without a completed write
records a failure and requests a device stop. After confirming writer
exit, the controller recounts the complete rows in `frames.csv`,
including any frame indexed before its acknowledgement was lost. It
retains outstanding camera arrays. A replacement writer retries a frame
only if both its row and its final TIFF are absent. It also saves frames
released during drain. Writer shutdown allows five seconds each for
graceful exit, termination and a hard kill, as needed.

Index reconciliation, sample confirmation and the atomic index rewrite
allow five seconds without progress. Each completed row or confirmed
absent TIFF advances reconciliation. Final report publication
has a five-second I/O deadline. A replacement writer reclaims the
previous writer's staging file in each dataset directory before retrying.

If reconciliation fails, the saved counts reflect acknowledged writes and
the report records the fault.
If final report publication loses its acknowledgement, the controller
reads back the intended report. A read error gets one more read on a
fresh writer connection, with the same deadline per attempt. An exact
match confirms publication. If the report differs or is absent, the
controller attempts to publish a failure report and exposes the failure
through the CLI and snapshot. Unavailable storage can leave the previous
report on disk. After storage recovers, use **Retry cleanup** on that run.
The CLI makes one cleanup retry after hardware release when only the
report is pending. If publication still fails, it prints the output
directory and exits with a failure code.
The project keeps the retry action and folder visible after a subsequent
capture. The retry reconciles outstanding TIFFs and retained arrays, recounts the index,
and publishes the corrected report with the original failure. The host can
accept a new capture once its devices and writer have closed. A TIFF
published before an interrupted index append stays in the dataset.

Each new run checks for a fresh quiescent device before programming.
Only observed execution, a confirmed idle finish and exact valid frame
counts produce success.

Host applications can keep one `AcquisitionController(roots, device_factory)`
and submit a validated plan with `start(run_id, plan)`. The returned snapshot
is immutable. Use `snapshot(run_id)` to read progress, `stop(run_id)` to
request an operator stop and `wait(run_id)` to read the final outcome after
cleanup. The controller accepts stops through device and frame draining.
Once it freezes the outcome for final report publication, repeated intents
return the current snapshot.

A device, dataset, writer or host cleanup error finalizes the run with
a failure. The controller keeps the reservation while cleanup is
uncertain. A stalled device close returns a cleanup-pending failure
after the drain timeout. Retry waits for the same close operation. The
CLI automatically retries while hardware cleanup or dataset recovery is
pending. It keeps the retained frames in memory during a storage outage
even after the host is free. Reconnect the identified Pico or restore
access to the device or storage. A camera that exceeds its setup deadline
also keeps the host reserved until the same setup operation settles and
its buffers and settings have been recovered.
Discovery and serial open also have a start deadline. A Stop during either
operation leaves the host reserved until cleanup collects the outstanding
open and closes any resulting connection. The run records the handshake
transcript, including a partial reply when a version query fails.
In the browser, choose **Retry cleanup**. An embedding application calls
`retry_cleanup(run_id)` after resolving the error.

If the previous writer's exit was uncertain, cleanup confirms its exit and
reconciles outstanding writes against `frames.csv` and the published TIFFs.
While awaiting writer exit or index reconciliation, the controller reads
up to 32 pending frames per disarmed camera. If that buffer fills, it
keeps the camera sessions open. Cleanup resumes their drain after the writer
can accept frames again. It saves retained frames whose files and rows
are both absent, updates the counts in `run.yaml` and the snapshot, then
releases the host. The final report retains the original failure.
