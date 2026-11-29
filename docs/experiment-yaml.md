# Experiment YAML v1

Run `opencapture validate experiment.yaml` on the capture host to print the
resolved acquisition plan as JSON. Validation reads the experiment and its
equipment profiles. It checks the destination without creating a dataset or
contacting a device. A validation error exits with status 2.

The following experiment requests three A/B pairs from one Basler camera.
OpenSync output 2 drives camera input Line1. Output 1 drives the diode.

```yaml
schema_version: 1
name: Jet experiment
destination: {root: projects, folder: ""}
capture:
  mode: double_exposure_ab
  samples: 3
  timing: free_run
  repetition_frequency_hz: 5
  interframe_us: 400
  start: software
  on_overtrigger: stop
cameras:
  - alias: cam0
    serial: "40192001"
    pixel_format: Mono8
    exposure_us: 300
    trigger_input: Line1
    trigger_edge: rising
    profile: {id: ace2, name: Basler ace 2, adapter: GenICam}
opensync:
  device: "opensync:SYNC001"
  sequence_profile: piv-v1
  profile:
    id: sync-standard
    name: OpenSync
    adapter: OpenSync
    outputChannels: 8
    triggerChannels: 1
    gateChannels: 1
  laser_profile: {id: diode, name: OpenLDS, kind: diode}
  outputs:
    - diode-1
    - camera-0
    - unassigned
    - unassigned
    - unassigned
    - unassigned
    - unassigned
    - unassigned
  trigger: [disabled]
  gate: [disabled]
```

## Capture and timing

| Mode | Frame roles in sample order | Frames per camera for N samples | Illumination pulses per sample |
| --- | --- | ---: | ---: |
| `single_exposure` | Single exposure | N | 1 |
| `double_exposure_ab` (Double Exposure) | A, then B | 2N | 2 |
| `autocorrelation` | One exposure containing both pulses | N | 2 |

For a single exposure, change the example's `mode` to `single_exposure`.
For autocorrelation, select `autocorrelation` and set `interframe_us: 60`
to put the second pulse inside the 300 µs exposure.

The browser label is **Interframe time (µs)**. Its value specifies programmed
A–B spacing in Double Exposure and programmed illumination pulse separation
in Autocorrelation. The resolved sequence records ordered nominal events
relative to the first event of the sample, with one-based camera and
illumination outputs. A/B schedules two camera edges and two light pulses.
Autocorrelation schedules one camera edge and two light pulses. The plan
records `programmed_ab_spacing_us` for A/B and
`programmed_illumination_separation_us` for both two-pulse modes. Physical
edge timing, camera latency and successful frame receipt require bench or
run evidence.

Each event gives its `offset_us` from the first camera trigger. A camera
trigger carries a frame role. A light pulse carries an illumination output
and `illumination_duration_us`. Coincident edges share one event.
The planner delays illumination until every camera shutter is open. It
uses the camera profile's trigger delay and jitter bounds to find the
common exposure window. Both autocorrelation pulses must finish within
that window. If the earliest opening cannot be recorded with the exact
programmed spacing, the planner can move both pulses later within the
window. For example, with a 0.3333333333333333 µs trigger delay and a
300 µs exposure, two 1 µs pulses can start at 1 and 61 µs. The plan
stores whole microseconds as integers. Unspecified delay, jitter and blind
time contribute zero to these nominal calculations.

For a diode, the plan uses the positive minimum pulse duration in its
profile. Otherwise it uses 1 µs, reduced to the profile maximum if
necessary. For a flashlamp, it reserves the oscillator's Q-switch width,
defaulting to 1 µs. Each active oscillator also needs a positive flashlamp
pulse width (default 1 µs). For repeated free-run samples that width must
be shorter than the sample period so the lamp can fire again. The event
offsets must preserve the programmed spacing between light pulses.

- `samples` is an integer from 1 to 1,000,000. Double Exposure uses **Pair
  count**. Each camera exposure is 1–1,000,000 whole µs. Two-pulse spacing
  uses the same range and defaults to 60 µs. Single exposure ignores spacing.
- `timing: free_run` uses the OpenSync repetition frequency in Hz. A blank
  or omitted frequency resolves to 1 Hz. The minimum is 0.001 Hz. The
  exposure must fit in the sample period, including the offset of B.
  Each trigger must allow the preceding exposure and camera recovery to
  finish. The camera frame-rate limit applies to the shortest interval
  between triggers. For one pair, this is the A–B spacing. For repeated
  pairs, the planner also checks the interval from B to the next A.
  Recovery, minimum trigger spacing and maximum frame rate use the shortest
  interval allowed by the OpenSync period tolerance. At 100 ppm, a programmed
  100000 µs gap can be as short as 99990 µs.
  Illumination spacing is checked across repeated samples as well.
- `timing: hardware` requires one active OpenSync trigger input
  (`rising` or `falling`). Omit the repetition frequency. Optional
  `trigger_delay_us` and `trigger_skips` specify a nonnegative delay and
  a whole number of skipped input triggers. Free run uses disabled trigger
  inputs. Each gate input takes `disabled`, `active-high` or `active-low`.
  With hardware timing, the external source determines the interval
  between samples. For repeated samples, the equipment must support a
  common positive sample rate. For example, a diode requiring at least
  20 Hz and a camera limited to 10 frames/s cannot record repeated single
  exposures together. The laser’s minimum frequency sets the longest
  interval between samples. If the profile specifies a positive minimum,
  validation checks camera recovery, trigger spacing and illumination
  timing at that interval. The external sample period is independent of the
  OpenSync clock. For camera recovery, the planner allows the last edge in
  one sample to arrive late and the first edge in the next to arrive early.
- `start` independently selects `software` (default) or `physical` run
  start. `on_overtrigger` accepts `stop` (default) or `continue`.
  In the workspace, select **Preferences → Continue after frame count
  faults** to keep collecting after an extra frame, overtrigger or input
  counter gap. **Send** saves the preference with the project. **Start
  Capture** saves it and freezes it in the run's effective YAML. A count
  fault still marks the run failed.
- Flashlamp profiles accept a whole `pulse_energy_percent` from 0 to 100,
  with a default of 25. Diode profiles use their fixed pulse width. Omit
  the percentage for a diode. The workspace disables that field and Apply
  shows the programmed duration. Older effective YAML with a recorded
  diode waveform can be replayed when that waveform matches the plan.
- `warm_up_triggers` is optional. Both trigger counts use the
  saved project's integer range of 0 through 2⁵³ − 1. `save_tiffs` preserves
  the project's output choice and defaults to true.

## Equipment and routing

Assign one to eight unique slots `cam0` through `cam7` and quote each camera
serial as text. Supported unpacked formats are Mono8, Mono10, Mono12 and
Mono16. Each camera has a numbered input such as Line1 and a `rising` or
`falling` activation edge. Give the corresponding `camera-0` through
`camera-7` function exactly one position in the OpenSync outputs list.
The resolved camera records that position as `opensync_output`.
The Pico has eight outputs in total. Reserve the illumination outputs
when counting the cameras a single Pico can trigger. The planner checks
the finite buffers, burst count, pulse lead and total waveform duration
for CLI validation, simulation and browser Apply.

Supply all output, trigger and gate positions declared by the synchronizer
profile. List spare outputs as `unassigned`. Diodes use `diode-1` for each
pulse. Flashlamp profiles use `flashlamp-1` and `q-switch-1` for the first
oscillator. Two-pulse modes also require `flashlamp-2` and `q-switch-2`.
The illumination event names the output that emits the light pulse (the
Q-switch for a flashlamp). The full routing and oscillator parameters stay
in the plan for subsequent device programming.

A profile field accepts either an embedded OpenCapture profile record or a
relative file name, for example `profile: profiles/camera-ace2.json`.
Place referenced YAML or JSON files under the experiment directory. Both
`profiles/camera.json` and `./profiles/camera.json` select the same file.
The existing library JSON format includes an optional matching `type`
(`camera`, `laser` or `synchronizer`). During resolution, references to the
same file share its first read, including hard links and alternate spellings
on case-insensitive filesystems. If a reference points to a different file
when the planner finishes reading profiles, validation fails. The snapshot
contains the validated values.
Camera exposure, minimum A/B spacing, frame rate, light pulse separation and
sample frequency are checked against applicable supplied limits.

PyYAML's SafeLoader reads one UTF-8 document of up to 256 KiB per file.
Experiments and referenced profiles may omit the YAML version directive or
declare `%YAML 1.1`. Write decimal counts without leading zeros. Under the
loader's YAML 1.1 integer rules, `010` means eight. The separate
`schema_version: 1` field identifies the OpenCapture experiment schema.
The schema permits ordinary mappings, lists and scalar values. Field
names must be unique strings. Tags, anchors, aliases, merge keys, more
than 32 nesting levels, more than 8,192 nodes, and scalars longer than
4,096 characters are rejected.

## Destinations and saved projects

The host authorizes the root. The CLI's `projects` root comes from
`--projects DIRECTORY`, `OPENCAPTURE_PROJECT_ROOT`, or the existing
`OpenCapture Projects` directory beside the resolved app-data directory,
in that order. With the default app-data location this is
`~/OpenCapture Projects`. Use an empty `folder`
for the root itself or a slash-separated relative path to an existing,
writable directory. The planner checks each component for traversal,
links and unsafe folder names. It checks directory identities to exclude
`~/.opencapture` and its children even on filesystems with alternate
spellings for the same directory. This includes Linux bind mounts and Windows
network shares rooted inside app-data. The writer rechecks access before creation.

Python callers use `load_experiment(path, roots)` or
`load_project_plan(folder, roots, destination)` from
`opencapture.experiment`. Supply a trusted mapping such as
`{'projects': capture_root}` and the same destination selection as in YAML.
Both return a frozen `CapturePlan`. Whole-valued settings such as 5 Hz and
5.0 Hz have the same numeric representation in the snapshot. Call `as_dict()`
to obtain a detached copy for the acquisition service or reporting.

The project resolver checks the workspace project ID, positive integer
revision, boolean `sampleFrames` field and all required workspace settings
in `project.json` before using the saved equipment. Both entry points use
the workspace name rules, including support for Unicode names with internal
nonbreaking spaces. Definitions in `setupRecords` take precedence over
those in the local `opensync.json` catalog. Within each source, an
equipment ID must be unique in its category. V2 projects can supply all
assigned equipment in `setupRecords` alone. Existing projects supply
the exposure, sample timing, slot and output assignments. The browser
plan uses Mono8 and a rising edge. The assigned Camera Profile's
**Trigger input** (0–7) selects the camera line. For example, 0 freezes
as `trigger_input: Line0`. Simulation uses Line1 for older profiles
without a selection. Physical browser capture requires an explicit input.

Legacy scalar trigger and gate assignments select the first available
input. Additional inputs default to disabled. When the profile has zero
inputs of that kind, only a disabled scalar or an empty list is valid.

For a selected device with a discovery ID (`gentl:<vendor>:<serial>` or
`opensync:<serial>`), the saved identity must agree with the ID. Serial
numbers are case-sensitive. An `opensync:` selector requires a nonempty
serial after the prefix. Older projects with opaque IDs use the saved
serial. OpenSync registrations without a saved serial use the serial in
the discovery ID or, for an opaque ID, the saved port. In the physical
browser workflow, refresh and save the identified device to pin its serial
before applying settings, starting a run, or using Sharpness. The caller can
select `start` and `on_overtrigger` when resolving a project.

An OpenSync profile can specify `clockDriftPpm`, the qualified maximum
difference, in parts per million, between a programmed sample period
and its duration on the host performance clock. Enter the measured bound
in **Synchronizer Profiles → OpenSync to host period tolerance (ppm)**
and save the assignment. Physical capture requires a qualified bound.
A measured zero selects exact programmed timing. Simulation also accepts
a blank field. Qualify the bound over the intended run, including the
time to the last illumination pulse. Double Exposure checks the A/B and
between-pair gaps in camera ticks using both clock bounds and the camera's
trigger jitter. Overlapping ranges prevent arming.

Each physical camera needs its own `clockDriftPpm` in its camera profile.
Enter the maximum fractional deviation of its timestamp tick rate from
nominal, relative to the host clock, in **Camera clock rate bound (ppm)**.
Qualify the bound throughout the exposure and transfer interval. The
host uses it with both timestamp latches to bound a buffered exposure.
A blank camera bound leaves simulation available and prevents physical arming.

A saved A/B setup with 300 µs exposures and 60 µs interframe time fails
validation because B would start during A. Set **Interframe time (µs)**
to allow the exposure and the camera profile's recovery time.

## Running a simulation

`opencapture run experiment.yaml --simulate --projects DIRECTORY`
records the experiment under its selected destination. Omit `--projects`
to use the same root selection as `validate`. Set `save_tiffs: true` for
a recorded run. Each assigned slot has a separate simulated camera stream.
Free-run simulations use the programmed repetition frequency and A/B spacing
on the same monotonic clock as the controller. The generated waveform
includes the lead for the flashlamp and falling-edge outputs. Each stream
records camera edges from the moment it arms. A camera that misses an earlier trigger
keeps the original sample and role of subsequent exposures. Frames due
between status polls remain available to the armed cameras.

A simulated frame receives its exposure role after the programmed light
pulse ends. The synchronizer stays active through the last pulse in the
sequence. An autocorrelation frame requires both pulses to finish, even
when they overlap on separate outputs. If capture stops between a camera
edge and the end of its illumination, the dataset keeps the interrupted
sample's images as unpaired. In Double Exposure this includes A when B's
pulse was interrupted.

For hardware timing, the fixture offers one external input on each
running poll while it is waiting for a trigger. It skips the configured
number of inputs before each accepted trigger and consumes any warm-up
triggers. An accepted sample trigger schedules its first camera edge
after `trigger_delay_us`. Double Exposure schedules B another
`interframe_us` later. Stopping retains only edges already due.

The command prints the run ID, progress in complete samples, the final
outcome and the dataset directory. Exit status 0 means finalized success.
An aborted or failed capture exits with status 1. A rejected command,
invalid experiment or busy host exits with status 2.

Software start follows writer and camera readiness. With `start: physical`,
the fixture simulates the button press after an idle poll. The controller
waits up to five seconds for an active status or a frame from an armed
stream. Press Ctrl+C to request a stop. Repeated presses during drain
refer to the same run, and the CLI prints its final outcome. The CLI,
web calibration utility and discovery share `OPENCAPTURE_HOST_LOCK`.

## Capturing on the bench

Run `opencapture run experiment.yaml --projects DIRECTORY` for a physical
capture. Physical capture requires the `opensync:<serial>` ID from
`opencapture devices` so a replay selects the same Pico after a port change.
A native assignment is resolved on the current port and checked against
the complete identification reply when the serial connection is opened.
For a legacy assignment with only a port, reconnect the original Pico at
its saved port, refresh **Assign Synchronizers**, check its identity, and
save. Subsequent captures can then follow the serial across port changes.
The hardware and simulator both accept the effective `experiment.yaml`
from an earlier run. Supply the authorized projects root for this replay.
The planner reconstructs the sequence, counts, and destination path from
the input settings.

## Device inventory and server

`opencapture devices` prints the host inventory and any discovery issues.
It uses the host acquisition lock and the workspace's indexed discovery
adapters. On a fresh host it uses built-in discovery without initializing
app data. Built-in discovery enumerates GenTL information with cameras
closed and sends OpenSync only identification and its associated error query.

`opencapture serve --port 5107` starts the existing workspace.
`python -m opencapture --port 5107` and the other existing workspace flags
continue to work.
