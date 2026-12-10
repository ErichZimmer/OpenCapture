# OpenCapture v1 scope and implementation plan

## Objective

OpenCapture is the open-source acquisition application in the OpenPIV suite. A local or remote operator prepares an experiment in the browser or runs it from YAML on the capture host. Both entry points use the same Python acquisition service. The host programs OpenSync, arms one or more Basler cameras, waits for external hardware-triggered exposures, writes a dataset, and reports whether the run completed successfully.

Use the screenshots and generated images supplied to the local Codex harness as the visual reference for the application. The supplied references establish the start and finish screens. During implementation, inventory what they show and use the same layout, controls, and visual language for intermediate states. The output folder chooser may follow the host OS or the suite's standard folder-browsing design. The screenshots were unavailable when this plan was written, so exact screen names, placement, and screenshot comparisons belong to the local implementation.

## Two-step implementation

### Step 1. Minimal Flask application and UI

Start with a small Flask server, the browser UI, and real project loading and saving. Use the screenshots to establish the main workspace, dropdown menus, child windows, and start and finish screens. Use sample data for any screens that will later receive live acquisition or device state.

Use plain JavaScript modules and selected, locally served Arcane components. Keep custom dialogs and reusable UI elements under `src/components/`. Keep browser-side data objects under `src/entities/`, such as the active project, an OpenSync profile, and a synchronizer assignment. Use plain objects where they suffice. Entities hold data and associated rules. View code renders it, a small API module handles HTTP, and Flask validates and persists changes. Fit these source directories into the existing frontend structure if the repository already has one.

| Prototype operation | Behavior |
|---|---|
| Open a project | Flask reads `project.json` and `opensync.json` and returns the workspace data. The browser holds the current project in memory. `project.json` owns assignments by stable IDs. `opensync.json` supplies the device and profile definitions. |
| Devices → Assign Synchronizers | Open an Arcane dialog inside the same browser tab. Populate the form with the loaded profiles and the current selections. Match the screenshot layout and styling. |
| Save an assignment | Send the changed IDs to Flask. Validate that the selected device and profile exist, write the assignment to `project.json`, and return the saved record. Update browser state from the response. |
| Save fails | Open an Arcane error modal above the assignment window. Preserve the draft and return focus to the form when the error is dismissed. |

The Step 1 acceptance test is to open a project, change its synchronizer assignment, save it, reload or restart Flask, and see the saved value. Force a save error and verify that the underlying form stays open with its draft intact. Review the workspace and dialog against the supplied screenshots. Flask is the prototype's persistence layer. Browser storage is optional for future browser-local features.

### Step 2. Full acquisition application

Extend the same Flask UI with the Python acquisition service, YAML validation and CLI, Basler and OpenSync adapters, capture-host folder selection, status and error reporting, and dataset writing. Build and test the acquisition service with simulated adapters before bench testing the hardware. At run start the server resolves the saved project and selected profiles into an effective experiment YAML. The CLI accepts experiment YAML directly. Both entry points submit the same validated run plan to the acquisition service.

## Release scope

| In v1 | Deferred |
|---|---|
| One active run or camera utility per capture host, with one or more Basler cameras selected by serial number | A scheduler for concurrent experiments, multiple capture hosts, cluster dispatch |
| Basler acquisition through pypylon and OpenSync integration through a server-owned adapter | Other camera and synchronizer vendors |
| Single-exposure sequences, double-exposure A/B pairs, and single-exposure double-pulse autocorrelation | PIV correlation, calibration, and other downstream analysis |
| YAML validation, configuration readback where supported, a CLI run path, and browser setup and monitoring | General-purpose device or SCPI consoles |
| App-issued start/stop and the physical OpenSync Run/Stop button | Firmware features beyond the verified command set until their interfaces are available |
| A sharpness utility that uses a dedicated OpenSync sequence and the selected camera and illumination source | Additional utilities without a defined operator workflow |
| Portable TIFF datasets, saved configuration, a frame index, and a final run report | Other archival formats and automatic data cleanup policies |

## Acquisition modes and YAML

The experiment YAML is the source of truth. It describes the cameras, capture mode, sample count, trigger configuration, OpenSync sequence, output destination, start behavior, and the overtrigger policy. The same parser and validation rules apply to the CLI and Flask. Save a resolved snapshot in every run directory. If an imported YAML references an external profile, resolve and freeze its contents for reproducibility.

| Proposed YAML mode | What the camera records per sample | Saved frames per camera for N samples |
|---|---|---:|
| `single_exposure` | One exposure and one image | N |
| `double_exposure_ab` | Two distinct images, exposure A followed by exposure B | 2N |
| `autocorrelation` | One exposure containing two illumination pulses and one image | N |

In the UI, **Double Exposure** selects `double_exposure_ab` and uses **Pair count**. The other modes are **Single exposure** and **Autocorrelation**. The camera control is labeled **Interframe time (µs)** in all three modes. An autocorrelation image contains both illuminated particle positions in one frame. Record the programmed inter-pulse time in the effective sequence metadata and expose it to downstream analysis. For A/B, record the programmed A-to-B timing. Identify these metadata values as programmed and include their units. Measured timing can be reported separately when available.

The first schema should cover these fields. The names below are proposed contracts for the harness to align with the existing project, if there is one.

- `schema_version`, an experiment name, and a destination identified by server root plus relative folder.
- `capture.mode`, `capture.samples`, `capture.start` (`software` or `physical`), and `capture.on_overtrigger` (`stop` or `continue`). The suggested initial setting is `stop`.
- `cameras[]` with a stable camera alias, Basler serial number, pixel format, exposure settings, hardware trigger input and activation edge, and association to an OpenSync output. The camera input and the synchronizer output are distinct settings.
- `opensync` with device selector, versioned sequence profile, and the profile parameters used to program the device, including the applicable camera and illumination channel assignments.
- The resolved plan with the expected frame count per camera, the intended ordering and exposure labels, a full sequence configuration, and any timing needed to interpret the images.

Validate duplicate serials and camera aliases, modes and positive sample counts, channel assignments, device ranges, and destination access. A sequence profile must generate the intended number of camera trigger edges per sample. Prove that for each supported profile using known fixtures and then on hardware. Reject configurations whose camera trigger count or mode cannot be validated. Reuse OpenSync's configuration interface wherever practical. Keep device-specific command formatting and sequence translation out of Flask routes and JavaScript.

## Architecture and interfaces

| Layer | Responsibility |
|---|---|
| Configuration and run planner | Parse YAML with safe loading, validate and resolve it, freeze the run plan, and derive expected counts. |
| Acquisition service | Own hardware sessions, state transitions, run IDs, cancellation, status snapshots, and cleanup. Use the same service for CLI, GUI, and simulator tests. |
| Basler adapter | Discover by serial, query camera capabilities, apply supported GenICam settings, arm hardware triggers, acquire frames and supported event metadata, drain, and release resources. |
| OpenSync adapter | Own a single serialized serial connection, identify firmware, program and read back supported values, query status, and map start and stop intents to commands. |
| Dataset writer | Own bounded write queues, lossless TIFF, frame indexing, counts, run reports, and interrupted-run recovery. |
| Flask and browser | Load and save projects and profiles, validate the effective experiment configuration, browse capture-host folders, arm/start/stop a run, display progress, and show the output and final outcome. Browser requests for active captures act on run IDs. |

Suggested CLI entry points are `opencapture validate experiment.yaml --projects DIRECTORY`, `opencapture devices`, `opencapture run experiment.yaml --projects DIRECTORY`, and `opencapture serve`. Validation and discovery are read-only with respect to acquisition. The run command prints the run ID, progress, and output directory. It exits zero only for a successful finalized run. A CLI run and web run contend for the same capture-host lock. The suggested initial deployment has one capture controller process per host. Multiple Flask worker processes must delegate to that controller if deployment later requires them.

Use a small same-origin API. Suggested operations are creating and validating a staged configuration, listing devices and folders, creating or arming a run, starting or stopping the current run, polling a run by ID, and starting or stopping the sharpness utility. Make start and stop actions idempotent per run ID. Serialize mutations with status polling at the hardware adapter. A browser closing or timing out leaves the server-owned run in control. A browser reconnect reads the current run and its saved status.

The main workspace displays the saved image selected under the project's `images` or `calibration` directory. Sharpness and calibration acquisition provide camera previews inside their own windows.

Start with Flask/Jinja, shared suite CSS, native JavaScript, and the selected Arcane modal and the modules it imports. Serve them as checked-in browser assets with their licenses. Verify a SHA-256 file manifest in packaging and include the assets in the Python distribution. Browser assets should load from the local checkout with Python dependencies installed. Keep any optional JavaScript test runner outside runtime packaging. Existing screenshot styles should drive any further component selection.

### Capture-host folder chooser

The browser shows approved server roots and their subfolders, using an OS-style folder list or the native host chooser if the local deployment already has an appropriate bridge. A browser-native local picker selects from the browser user's computer. For a remote OpenCapture session, use the Flask-backed chooser so the destination belongs to the capture host. Return a root ID and relative directory, authorize and resolve the choice on the server for both listing and writing, and create a fresh child directory for each run. A normal run preserves existing directories even if its name collides. Keep file reading and starting hardware behind the application's operator access controls when serving beyond localhost.

## Run lifecycle and success

`Preparing → Armed → Acquiring → Draining → Finalized`

1. Acquire the host lock, validate the YAML and destination, create the run directory, and save the effective configuration and initial report. Identify OpenSync, discover enabled cameras by serial, and verify that acquisition can begin from a known quiescent state.
2. Program OpenSync while it is quiescent. Configure the cameras for external hardware triggers, register supported diagnostics, start grabbing with a strategy that retains every image, and check each camera is ready. Publish **Armed** only after all camera sessions and the writer are ready.
3. In software-start mode, issue the OpenSync start command only after arming. In physical-start mode, tell the operator when to press Run on the synchronizer. Poll OpenSync from the server and expose those snapshots to the UI. Treat `ARMING`, `RUNNING`, and `DISARMING` as active transitions. Mark the run as started using an observed active status or attributable post-arm frames from the exclusive session. Initial `IDLE` and a successful command write alone are insufficient. For extremely short runs, verify this fallback on the actual firmware and use a bounded start deadline if execution evidence is missing.
4. After the synchronizer reaches a terminal state, drain camera and writer queues within explicit deadlines. Freeze counts and events. A run is successful only if it started, reached OpenSync `IDLE`, saved exactly the required number of valid frames from every camera, and had no overtrigger, unresolved pairing fault, or other acquisition/write failure. The final outcome is saved after the writer has completed.
5. Retain all recoverable frames for aborted, failed, or interrupted runs. Close camera handles and the serial connection on every exit. On controller restart, reconcile incomplete outputs and record interruption. Require a fresh hardware status check before permitting another run when the previous device state was unknown.

| Condition | Required behavior |
|---|---|
| Operator stop or OpenSync `ABORTED` | Record the abort and source when known. Drain and preserve frames. A stop request remains recorded if the synchronizer reaches `IDLE` before handling it. |
| Basler frame overtrigger | Record the camera and event and mark the run unsuccessful. With `stop`, send one stop request and observe the result. With `continue`, keep collecting until OpenSync finishes. In either mode, preserve frames and any pairing uncertainty. |
| Missing or extra frame, camera disconnect, writer overflow, disk full, or TIFF write failure | Mark failure with the cause and counts. Stop the sequence when continued capture is impossible, then preserve any data that can still be written. |
| Firmware reports program failure, or status cannot be confirmed within a bounded recovery window | Record the device state and fault. Do not start again while quiescence remains unverified. |

The physical Run/Stop button acts at the synchronizer. OpenCapture observes it through device status and captured frames. Its ability to prevent an unarmed physical start depends on the bench setup and firmware. Confirm the operating procedure and behavior during hardware qualification. The sharpness utility uses the same device lock and external camera-trigger path with a separate finite OpenSync sequence. It releases resources and leaves the next experiment to reapply its own YAML configuration.

### Current OpenSync contract

- The reviewed command table registers `:DEVICE:STATUS?`, `:DEVICE:START`, and `:DEVICE:STOP`. The stop handler requests an abort. Use `STOP` for the current firmware's software stop and overtrigger-stop paths. Treat `:DEVICE:ABORT` and `*TRG` as future adapter mappings pending implementation and bench verification. [Command table](https://github.com/ErichZimmer/OpenSync/blob/main/firmware/opensync/src/serial/scpi_device.h#L6-L14) · [Start and stop handlers](https://github.com/ErichZimmer/OpenSync/blob/main/firmware/opensync/src/serial/scpi_device.c#L148-L205)
- Firmware status includes `ABORT_REQUESTED`, `ABORTING`, `ABORTED`, and `PROGRAM FAILURE` in addition to normal operating states. Preserve the raw status and expose its normalized application meaning. The upstream Python transport appends `:SYST:ERR?` and uses CRLF. Verify accepted statuses, transport timeouts, and behavior for short runs against the connected firmware. [Status implementation](https://github.com/ErichZimmer/OpenSync/blob/main/firmware/opensync/src/status/sequencer_status.c) · [Python serial transport](https://github.com/ErichZimmer/OpenSync/blob/main/software/opensync/_communication/_io.py)
- `BCOUNTER?` reads the configured burst value. A burst and a saved camera image are different units. Reconcile capture counts using the resolved YAML plan and writer records. [OpenSync burst counter](https://github.com/ErichZimmer/OpenSync/blob/main/documents/docs/src/scpi_commands/scpi_commands_pulse.rst#L110-L142)

## Dataset contract

One uniquely named run directory contains `experiment.yaml` (effective run configuration), `run.yaml` (versioned run report), `frames.csv` (one row per saved frame), and `images/<camera-alias>/`. Use portable relative paths in the records. Each directory contains the filenames for that run's selected capture mode.

| Mode | Example under `images/cam01/` |
|---|---|
| Single exposure | `frame_000001.tif` |
| Double exposure (A/B) | `pair_000001_a.tif`, `pair_000001_b.tif` |
| Autocorrelation | `frame_000001.tif`, with `autocorrelation` and the two programmed illumination pulses recorded in the run configuration |

The run report records the final outcome, camera serials, expected/received/saved counts, first and last known synchronizer state, abort or failure causes, event counts, timestamps, and links to the snapshot and frame index. The CSV records camera alias, saved relative path, intended sample and A/B label when known, acquisition order, available device frame ID and timestamp, and pairing validity. Keep device timestamps and host timestamps distinguishable. Count only successfully written final files as saved.

Use uncompressed grayscale TIFF for v1. Preserve Mono8 as 8-bit and higher-bit-depth monochrome samples in a 16-bit container. Check the encoder and readers against known 8-bit and higher-bit-depth sample values. RGB and camera model-specific modes require separate qualification if selected later. Create each PIV TIFF exclusively at its final path and close it before appending its index record. The interruptible Sharpness writer stages its TIFF in a temporary sibling before publishing it. Account for interrupted writes and reconcile a file committed just before a process interruption. A final report is published atomically and only after metadata and frame writes have completed.

Associate A/B frames by verified trigger/sample order or qualified camera metadata. A dropped trigger can invalidate the phase of subsequent frames. Preserve affected images using an acquisition-order filename such as `unpaired_000123.tif` if their exposure role cannot be proven. Expose only confirmed pairs to processing. Camera frame IDs alone do not establish which trigger was missed. Report event support per camera separately from receipt of zero events. [Basler event notification](https://docs.baslerweb.com/event-notification) · [Basler data chunks](https://docs.baslerweb.com/data-chunks) · [OpenPIV C++ TIFF support](https://github.com/ErichZimmer/openpiv-cxx#image-loaders) · [OpenPIV Python pair loading](https://openpiv.readthedocs.io/en/latest/src/generated/openpiv.tools.Multiprocesser.html)

## SDLC verification and release gates

| Gate | Work for local Codex | Exit evidence |
|---|---|---|
| Step 1. UI prototype | Read repository instructions and inventory the references. Build the workspace and dialogs on Flask and Arcane. Connect the assignment form to server-side JSON persistence. | Screenshot review, successful save and reload, and a failed save that preserves the open form and draft. The prototype launches independently of camera hardware. |
| Step 2. Configuration and simulated acquisition | Implement canonical YAML validation, resolved plans, the acquisition state machine, hardware interfaces, simulated adapters, and the CLI. | A CLI test runs each capture mode and checks the N, 2N, and N expectations. Tests cover physical-start waiting, start timeout, both overtrigger policies, and stop during a run. |
| Step 2. Dataset and failure handling | Implement TIFF writes, the frame index, run summaries, bounded queues, writer draining, and interruption recovery. | Round-trip pixel tests, multi-camera data fixtures, valid A/B and ambiguous-pair fixtures, and injected missing-frame, disk-failure, and interruption tests. |
| Step 2. Hardware adapters | Identify the target camera models, OSes, firmware builds, and trigger wiring. Integrate pypylon and OpenSync. Implement capability reporting, readiness checks, diagnostics, and configuration readback where available. | Bench logs show selected cameras and firmware, external-trigger operation, physical and software control, normal completion, and observed fault behavior. Timing measurements confirm the mode profiles, including both illumination pulses inside the single autocorrelation exposure. |
| Step 2. Live UI and utilities | Add the server folder chooser, live status, finish summary, and sharpness utility to the prototype. Connect every capture operation to the same controller used by the CLI. | Browser tests cover folder selection, a reconnect during an active run, success and failure views, and utility cleanup. GUI and CLI produce equivalent metadata for the same input. |
| Step 2. Qualification and release | Package offline GUI assets, document configuration and bench setup, and qualify output in OpenView and OpenPIV. Record supported camera and firmware combinations and measured sustained write throughput. | Fresh checkout and Python package launch with vendored assets, verified dependency hashes, real-hardware datasets for all three modes, successful import, and completed failure tests. |

Track simulator and bench test results separately. Re-run the hardware checks when camera models, camera configuration profiles, image encoders, or OpenSync firmware change. Keep v1 schema changes explicit and version the schema if a change affects existing datasets.

### Handoff to the local harness

Pair this plan with the supplied screenshot assets. Deliver the Flask UI and the project assignment save/reopen cycle first. Use that prototype as the browser front end for Step 2. The decisions assumed in this draft are the initial `stop` default, the TIFF storage layout, and one active capture controller per host. The actual Basler models, OS targets, firmware build, timing profiles, and visual match remain to be verified.

## V3 qualification boundary

Controlled stop and in-process cleanup preserve completed TIFFs. Crash, power-loss and controller-restart recovery are deferred for this release. Browser reconnects read the active controller's run state. Simulation and adapter fixtures cover the application lifecycle. Physical qualification is recorded per camera, firmware and wiring combination. [Bench record](bench-qualification.md)
