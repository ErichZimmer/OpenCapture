# Experiment YAML v1

Run `opencapture validate experiment.yaml` on the capture host to print the
resolved acquisition plan as JSON. Validation reads the experiment and its
equipment profiles. It checks the destination without creating a dataset or
contacting a device. A validation error exits with status 2.

The following experiment requests three A/B pairs from one Basler camera.
OpenSync output 2 drives camera input Line1. Output 1 drives the diode.
For a different synchronizer, use the device ID from discovery and the
registry ID of its adapter in the profile. The v1 reader accepts both
`synchronizer` and the original `opensync` key. V1 effective snapshots
retain the original key.

```yaml
schema_version: 1
name: Jet experiment
destination: {root: projects, folder: ""}
capture:
  mode: double_exposure_ab
  samples: 3
  timing: free_run
  repetition_frequency_hz: 5
  interframe_us: 100
  diode_pulse_duration_us: 20
  start: software
  on_overtrigger: stop
  keep_incomplete_capture: false
cameras:
  - alias: cam0
    serial: "40192001"
    pixel_format: Mono8
    exposure_us: 300
    trigger_input: Line1
    trigger_edge: rising
    profile:
      id: camera-a2a1920-160umbas
      name: a2A1920-160umBAS
      adapter: genicam
      bitDepths: [Mono8, Mono12]
      triggerTtlWidthUs: 100
      triggerDelayUs: 17
      minExposureUs: 100
      maxExposureUs: 1000000
      defaultExposureUs: 300
      pivShutter: false
      timingByDepth:
        Mono8: {minInterframeUs: 65, maxFrameRateHz: 160}
        Mono12: {minInterframeUs: 130, maxFrameRateHz: 80}
synchronizer:
  device: "opensync:SYNC001"
  sequence_profile: piv-v1
  profile:
    id: sync-standard
    name: OpenSync
    adapter: opensync
    outputChannels: 8
    externalTrigger: true
    externalGate: true
  laser_profile: {id: demo-diode, name: Simulated diode, kind: diode}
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
  gate: [active-high]
  gated: [true, false, false, false, false, false, false, false]
  output_levels: [LVTTL, TTL, LVTTL, LVTTL, LVTTL, LVTTL, LVTTL, LVTTL]
  trigger_voltages: [5.0]
  gate_voltages: [3.3]
```

Here the gate inhibits the diode output. Camera triggers keep their
programmed timing. **Assign Synchronizer** numbers the outputs from 1
in the same order as these lists. Each output can use LVTTL (3.3 V,
the default) or TTL (5 V). Each **Gated** checkbox overrides the
function default. Q-switch and diode functions default to checked.
Omit `gated` or use `null` at a position to follow its function.

In **Synchronizer Profiles**, **Output channels** sets the number of
outputs. Check **External trigger** and **External gate** independently
to match the device. Both are checked for OpenSync. **Assign
Synchronizer** always shows both inputs. Clearing **External trigger**
in the profile disables the edge and trigger voltage. Clearing
**External gate** disables the polarity, gate voltage and each output's
**Gated** box. The assignment keeps these choices for the next time
you enable the input.

For older profiles, a count of zero leaves the box unchecked and one
checks it. A profile with multiple triggers or gates stays in the
library. To assign it, open **Synchronizer Profiles**, choose the inputs
to use, and click **Save Changes**. The profile then supports one
channel for each checked input.

A frozen experiment records an empty input list for each unsupported
input and omits its voltage. Hardware timing requires **External
trigger** and an enabled edge. Internal timing works with both
capabilities unchecked.

With a supported gate, select **Disabled** to suspend gating and keep
its per-output choices. An enabled gate with all outputs unchecked also
leaves every output running normally.
Trigger and gate input voltages are independent settings from 1.6 to
20 V inclusive. OpenCapture saves them in the timing configuration.
The current OpenSync command set has no numeric input-voltage setting.

## Capture and timing

| Mode | Frame roles in sample order | Frames per camera for N samples | Illumination pulses per sample |
| --- | --- | ---: | ---: |
| `single_exposure` | Single exposure | N | 1 |
| `double_exposure_ab` (Double Exposure) | A, then B | 2N | 2 |
| `autocorrelation` | One exposure containing both pulses | N | 2 |

For a single exposure, change the example's `mode` to `single_exposure`.
For autocorrelation, select `autocorrelation` and set `interframe_us: 60`
to put the second pulse inside the 300 µs exposure.

**Interframe time (µs)** (`interframe_us`) is the separation Δt between
light pulse centers. If omitted from YAML, it defaults to 100 µs for
Double Exposure and 60 µs for Autocorrelation. The resolved sequence
records it as `programmed_illumination_separation_us`. In Double Exposure,
`programmed_ab_spacing_us` records the interval between the two shutter openings.
These are requested values. Measured timing requires bench evidence.

Double Exposure requires the same trigger delay D (`triggerDelayUs`),
exposure E (`exposure_us`) and minimum shutter gap G
(`minInterframeUs`) for all cameras. Specify both profile times, including
zero if applicable. A conventional camera receives trigger B at E + G.
The shutters open at D and D + E + G. Light pulse centers fall at
D + E + G/2 ± Δt/2. Each pulse must fit entirely within its shutter
window, including any trigger and exposure jitter. The time from the
latest possible close of shutter A to the earliest possible opening of
shutter B must cover each camera's specified blind time.

For example, with D = 20, E = 100 and G = 60 µs, triggers occur at
0 and 160 µs. The shutters span 20–120 and 180–280 µs.

| Light source | Δt (µs) | Light A (µs) | Light B (µs) |
|---|---:|---:|---:|
| Diode, 20 µs | 80 | 100–120 | 180–200 |
| Diode, 20 µs | 100 | 90–110 | 190–210 |
| Flashlamp | 60 | 120 | 180 |

Set **Diode pulse duration (µs)** (`diodePulseDurationUs` in the
project, `diode_pulse_duration_us` in YAML) to a positive duration W
within the profile limits. Blank retains the positive profile minimum,
or 1 µs capped at the profile maximum. Both diode pulses have width W.
Without jitter, G + W ≤ Δt ≤ G + 2E − W. The output must go low between
pulses. Both laser types must meet the profile separation limits.

For Double Exposure a flashlamp's optical duration is zero. Each
oscillator's Q-switch edge precedes its light by `qSwitchToLightDelayUs`
(default 0). For each oscillator, OpenCapture interpolates the pump
delay between low and full power at the selected energy, then rounds
it to the nearest whole µs, with exact halves rounded up. It subtracts
this delay from the Q-switch time to schedule the flashlamp edge.
The two TTL widths are independent of optical duration. Free Run shifts
all channels equally to accommodate early edges. Triggered uses the
specified external delay and reports the required lead if it is too short.

Each event gives its `offset_us` from the first camera trigger. A camera
trigger carries a frame role. A light pulse carries an illumination output
and `illumination_duration_us`. Coincident edges share one event.
For Single exposure and Autocorrelation, the planner delays illumination until every camera shutter is open. It
uses the camera profile's trigger delay and jitter bounds to find the
common exposure window. Both autocorrelation pulses must finish within
that window. If the earliest opening cannot be recorded with the exact
programmed spacing, the planner can move both pulses later within the
window. For example, with a 0.3333333333333333 µs trigger delay and a
300 µs exposure, two 1 µs pulses can start at 1 and 61 µs. The plan
stores whole microseconds as integers. Unspecified delay, jitter and blind
time contribute zero to these nominal calculations.

Single exposure and Autocorrelation retain the Q-switch width as a
conservative illumination window. Each active oscillator needs positive
TTL widths (default 1 µs). For repeated samples in either mode, the time
from the latest possible shutter close to the next earliest opening must
meet the selected bit depth’s minimum shutter gap. At 80 Hz the shipped
a2A Mono12 profile allows 12,370 µs of exposure in a 12,500 µs period.

- `samples` is an integer from 1 to 1,000,000. Double Exposure uses **Pair
  count**. Two-pulse spacing is 1–1,000,000 whole µs and defaults to
  100 µs. Single exposure ignores spacing. Each camera exposure must be
  positive whole µs within the camera profile's specified limits.
- `timing: free_run` uses the OpenSync repetition frequency in Hz.
  The Free Run limits are **Minimum (Hz)** and **Maximum (Hz)** under
  **Internal Trigger** in the assigned synchronizer profile. Each
  configured bound is inclusive. Omitted bounds are unspecified.
  A blank or omitted repetition frequency defaults to 1 Hz when the
  plan is built. This default must also satisfy the profile limits. The
  exposure must fit in the sample period, including the offset of B.
  For repeated pairs, the interval from B to the next A must allow the
  shutter gap and camera recovery. The sustained frame rate is twice
  the pair rate for conventional shutters. Native shutters use their pair rate.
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
  timing at that interval. The external trigger source determines the actual
  interval.
- `start` independently selects `software` (default) or `physical` run
  start. `on_overtrigger` accepts `stop` (default) or `continue`.
  In the workspace, select **Preferences → Continue after frame count
  faults** to keep collecting after an extra frame, overtrigger or input
  counter gap. **Send** saves the preference with the project. **Start
  Capture** saves it and freezes it in the run's effective YAML. A count
  fault still marks the run failed.
- `keep_incomplete_capture` defaults to `false`. When enabled, OpenCapture
  retains valid buffered frames from a failed or stopped run. The browser
  exposes it as **Preferences → Keep images from incomplete captures**.
  The CLI saves retained frames after acquisition and device cleanup.
- Flashlamp profiles accept a whole `pulse_energy_percent` from 0 to 100,
  with a default of 25. Omit the percentage for a diode. The workspace
  shows the duration field for diodes and Send
  shows the programmed duration. Older effective YAML with a recorded
  diode waveform can be replayed when that waveform matches the plan.
- PIV Images defaults to 1 Hz Free Run, zero warm-up triggers, zero skips
  and a 0.0 µs external trigger delay. Fractional delays such as 0.001 µs
  are supported. `warm_up_triggers` is optional. Both trigger counts use the
  saved project's integer range of 0 through 2⁵³ − 1. `save_tiffs` preserves
  the project's output choice and defaults to true.

### Inspect requested timing

Open **Utilities → Visualize Timing** to inspect one active sequence
from the project's saved PIV settings and assigned profiles. The window
uses the output parameters that Send and Start request. It works offline
without connecting to devices. To inspect changes, click **Save** in
**Acquisition → PIV Images** and reopen the timing window.

Each row shows a synchronizer output relative to T0. Camera pulses show
the trigger width. The first exposure comes from the resolved camera settings.
Hover over a row to read the nearest pulse's edges and width. Drag the
nearest cursor or type times in µs to compare edges using B − A.

The plot fits the pulses by default. **Used channels only** hides inactive
outputs and preserves channel numbers. **Full period** shows the entire
Free Run clock interval. With external triggering, the displayed clock
period does not predict the next trigger. Warm-up and skipped triggers
are outside the displayed sequence.

## Equipment and routing

Assign one to eight unique slots `cam0` through `cam7` and quote each
camera serial as text. Each camera's `profile.adapter` selects its
installed driver. To replay an exact discovery selection, include its
native `device_id` alongside the serial. When one driver handles two
cameras with the same serial, give each its own `device_id`.

Choose an unpacked format declared in the camera profile. Older YAML
profiles without a format list also allow Mono16.
Each camera has a numbered input such as Line1 and a `rising` or
`falling` activation edge. Give the corresponding `camera-0` through
`camera-7` function exactly one position in the OpenSync outputs list.
The resolved camera records that position as `opensync_output`.
The Pico has eight outputs in total. Reserve the illumination outputs
when counting the cameras a single Pico can trigger. The planner checks
the finite buffers, burst count, pulse lead and total waveform duration
for CLI validation, simulation and browser Apply.

Supply one function for each output and one selection for each supported
input. List spare outputs as `unassigned`. Diodes use `diode-1` for each
pulse. Flashlamp profiles use `flashlamp-1` and `q-switch-1` for the first
oscillator. Two-pulse modes also require `flashlamp-2` and `q-switch-2`.
The illumination event names the output that emits the light pulse (the
Q-switch for a flashlamp). The full routing and oscillator parameters stay
in the plan for subsequent device programming.

A profile field accepts either an embedded OpenCapture profile record or a
relative file name, for example `profile: profiles/camera-a2a1920-160umbas.json`.
Place referenced YAML or JSON files under the experiment directory. Both
`profiles/camera.json` and `./profiles/camera.json` select the same file.
The existing library JSON format includes an optional matching `type`
(`camera`, `laser` or `synchronizer`). During resolution, references to the
same file share its first read, including hard links and alternate spellings
on case-insensitive filesystems. If a reference points to a different file
when the planner finishes reading profiles, validation fails. The snapshot
contains the validated values.
Camera exposure, minimum shutter gap, frame rate, light pulse separation and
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
plan uses a rising edge. The browser uses the current shared camera
profile, falling back to the saved profile if it has been removed.
The assigned Camera Profile's
**Trigger input** (0–7) selects the camera line. For example, 0 freezes
as `trigger_input: Line0`. Simulation uses Line1 for older profiles
without a selection. Physical browser capture requires an explicit input.

**Trigger TTL width (µs)** (`triggerTtlWidthUs`) sets how long the
assigned camera output stays high in PIV, Sharpness and synchronized
calibration. Enter a positive finite number, including fractional µs.
Leave the field blank or omit the key for 1 µs, unless a
[calibration wiring file](calibration.md) supplies a fallback.
The shipped acA2500-60um and a2A1920-160umBAS profiles use 100 µs.
[Basler's opto-coupled input guidance](https://docs.baslerweb.com/opto-coupled-io-lines)
says 100 µs is usually sufficient. Check your camera and input line.
Existing profiles keep their settings.

The pulse starts at a rising trigger or ends at a falling trigger.
Free Run adds a common lead time when needed. For external triggers,
set enough delay for the earliest edge. Pulses must go low between
triggers and fit in the sample period. Each OpenSync channel buffer ends
with its last ON pulse. The firmware then returns the output LOW. For
example, two 100 µs pulses separated by 995 µs of LOW time produce
`ON,100US,OFF,995US,ON,100US`. OpenSync rounds each duration to 12
significant digits. The sum of a camera channel’s pulse widths, initial
delay and internal gaps must be shorter than the rounded clock period.
Changing the width leaves exposure, shutter gap, PIV Δt and relative
light timing unchanged.

Open **Assign Cameras** from the **Devices** menu or click a camera
card under **Assigned Devices**. To open **Camera Parameters** for a
slot, click its `devices/camN.json` file in the project tree.

In **Profiles → Camera Profiles**, declare capabilities offline using
the model specifications. Mono8 is required. Check Mono10 and Mono12
only if supported. Enter finite, inclusive minimum and maximum gain in
dB. Check **Sensor Binning** for 2×2 support. No camera is queried
and opening a deployed profile leaves it unchanged.

Both shipped Basler profiles use single shutter with a 100 µs minimum,
300 µs default and 1,000,000 µs maximum exposure. Both use Line 1 and
a 17 µs trigger-to-exposure delay.

| Model | Depth | Minimum shutter gap (µs) | Max fps | Max pairs/s | Gain | 2×2 binning |
| --- | --- | ---: | ---: | ---: | --- | --- |
| acA2500-60um | Mono8 | 95 | 60 | 30 | 0–12 dB | No |
| acA2500-60um | Mono10 | 95 | 30 | 15 | 0–12 dB | No |
| a2A1920-160umBAS | Mono8 | 65 | 160 | 80 | 0–48 dB | Yes |
| a2A1920-160umBAS | Mono12 | 130 | 80 | 40 | 0–48 dB | Yes |

In each `timingByDepth` row, `minInterframeUs` is the minimum gap
between shutters. `maxFrameRateHz` limits single-shutter frames per
second. Conventional Double Exposure needs two triggers and two frames
per pair, so its sustained pair rate is half this value.

Select **PIV Shutter** (`pivShutter`) for a native double-shutter
camera. For Double Exposure, one trigger initiates A and B. The planner
places the two light pulses around the shutter gap and uses the row's
`maxPivRateHz` in pairs/s. With **Fixed Exposures** (`fixedExposures`),
`exposure1Us` in that row supplies the first shutter duration. The
adapter selects native fixed mode and skips the exposure write. YAML may
omit the camera's `exposure_us` for fixed native pairs.
For adjustable Exposure 1, put `minExposureUs`, `maxExposureUs` and
`defaultExposureUs` under `pivExposure`. Camera Parameters retains
the camera’s saved exposure across mode changes. Single exposure and
Autocorrelation always use single-shutter settings.

See Basler's [pixel format](https://docs.baslerweb.com/pixel-format),
[gain](https://docs.baslerweb.com/gain) and
[binning](https://docs.baslerweb.com/binning) tables.

In **Camera Parameters**, choose **Bit Depth**, **Gain (dB)** and optional
**Sensor Binning**. Each Reset changes only its own draft value.
Defaults are Mono8, 0 dB (unity) and binning off. An older device
file without a format inherits any explicit legacy profile selection.
If a profile no longer supports a saved value, select a supported
value or reset that field before saving or using the camera.

YAML camera entries use `pixel_format`, `gain_db` and `sensor_binning`,
with the same defaults when omitted. The profile uses `bitDepths` (a list
including Mono8), `minGainDb`, `maxGainDb` and `sensorBinning`.
Both binning fields are booleans. Omitted gain limits allow only 0 dB.
An omitted capability disables the per-camera checkbox.

In **Camera Profiles**, set **Default exposure (µs)** and optional
minimum and maximum limits in positive whole µs. Both limits are
inclusive. A blank maximum leaves exposure uncapped in software.
The camera must accept the setting and the trigger timing must allow
exposure and recovery. Each newly assigned device starts with its
profile default. Both shipped Basler profiles default to 300 µs.

In **Camera Parameters**, set **Exposure (µs)** for this camera.
Its **Reset** restores the current profile default. Saved values follow
the device across slot changes and survive edits to the profile default.
Single shutter, adjustable PIV shutter, Sharpness and calibration use the saved value. In YAML, set
`cameras[].exposure_us` independently for each camera.

Older profiles without a default use 300 µs. A missing camera exposure
uses the assigned profile default. Opening a project leaves its files
unchanged and ignores any old shared acquisition exposure.

Under **Region of interest**, X and Y start at zero in the top-left
corner. X end and Y end are exclusive. Enter four nonnegative integers
or clear all four to request the full frame. The same optional `roi`
in a YAML camera entry uses `xStart`, `yStart`, `xEnd` and `yEnd`.
Older assignments without a camera file use the full frame.

**Reset** beside the ROI heading clears only the coordinates.
**Cancel** discards the draft. **Save** checks the current profile and
stores `exposureUs`, `bitDepth`, `gainDb`, `sensorBinning` and `roi`
together without opening devices.

**Send** checks every camera and restores its settings before loading
synchronizer timing. Capture and Sharpness check again when arming.
GenICam disables automatic gain where available and checks gain readback
to camera precision. OpenCapture supports only 2×2 Sensor Sum. This
halves the width and height. Coordinates refer to the resulting output.
Blank ROI requests its full extent. The adapter checks dimensions,
increments and readback before triggering. It leaves raw ADC settings
alone and performs no software binning.

With binning off, OpenCapture skips all binning nodes. After changing
the factors it restores 1×1 on session cleanup, including Stop. If
another application left binning enabled, return the camera to 1×1
in that application before using OpenCapture.

The PIV simulator uses a 2 × 2 test pattern with a minimum binned size
of 1 × 1. Calibration uses a 640 × 384 fixture before binning.

Existing OpenSync profiles with one trigger channel and one gate channel
open with both capabilities checked. Project assignments keep one trigger
edge and one gate polarity, including when their controls are disabled.

Managed GenTL discovery IDs pin the vendor folder, producer, interface,
device, manufacturer and serial. Use the ID from Devices in `device_id`.
Earlier `gentl:<vendor>:<serial>` assignments and serial-only YAML
require a unique match among the managed producers.

For a selected device with a discovery ID (GenTL or
`opensync:<serial>`), the saved identity must agree with the ID. Serial
numbers are case-sensitive. An `opensync:` selector requires a nonempty
serial after the prefix. Older projects with opaque IDs use the saved
serial. OpenSync registrations without a saved serial use the serial in
the discovery ID or, for an opaque ID, the saved port. In the physical
browser workflow, refresh and save the identified device to pin its serial
before applying settings, starting a run, or using Sharpness. The caller can
select `start` and `on_overtrigger` when resolving a project.

OpenCapture supplies the requested clock and pulse dictionaries to the
profile's adapter and records its exchanges. The synchronizer executes
the timing. The capture report also
records each camera’s frame counts, reported events and available device
metadata.

Older A/B YAML files may identify a camera family without specifying
its timing. Set `triggerDelayUs` and `minInterframeUs` in each camera's
`profile` for the actual model, or reference a complete profile file.
Simulation requires the same fields. The bundled `experiment.yaml`
uses 17 µs and 65 µs for the a2A1920-160umBAS.

Review older A/B settings before use. A separation of 60 µs is shorter
than either shipped shutter gap. Very long separations can also place
light outside the exposures. Choose Δt for the selected gap, exposure
and optical duration, then inspect the requested TTL edges.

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
`programmed_ab_spacing_us` later. Stopping retains only edges already due.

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
capture. Physical capture with OpenSync requires the `opensync:<serial>` ID from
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
