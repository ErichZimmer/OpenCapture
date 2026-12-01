# OpenCapture V3

OpenCapture records finite Basler and OpenSync experiments from the browser or a YAML file. Both entry points use the capture-host lock, resolve a frozen plan, and write original grayscale TIFFs, a frame index, and a run report. The local workspace also manages projects, reusable equipment profiles, calibration images, and live Sharpness feedback.

## Install the wheel

On the Windows capture host, install the Basler pylon runtime with the GenTL producer for the camera transport. Use a clean Python environment for the application. On Windows hosts with the legacy path limit, run the following commands from a short directory such as `C:\capture` so pip can install the nested local Arcane modules. For the packaged offline handoff, put the OpenCapture wheel and dependency wheels in `wheelhouse`, then run

```powershell
Get-FileHash .\wheelhouse\opencapture-0.3.0-py3-none-any.whl -Algorithm SHA256
py -3.12 -m venv capture-env
.\capture-env\Scripts\python.exe -m pip install --no-index --find-links wheelhouse ".\wheelhouse\opencapture-0.3.0-py3-none-any.whl[hardware]"
.\capture-env\Scripts\python.exe -m opencapture.assets
.\capture-env\Scripts\opencapture.exe serve --port 5107
```

Compare the printed SHA-256 with the handoff digest for the tested wheel. Open http://127.0.0.1:5107 on the capture host. For a simulated browser session, use `serve --demo --projects DEMO_DIRECTORY --port 5107`. The sample project includes assigned equipment. Set **Interframe time (µs)** to 500, **Pair count** to 2, and **Rep. frequency (Hz)** to 5. Check **Save TIFFs** and click **Start Capture**. When the run finishes, choose **Review buffered capture**, then **Close and save TIFFs**. Choose **Open saved TIFF** to inspect the image or download the original.

To run the packaged YAML example, create a destination and extract the sample from the installed package.

```powershell
mkdir captures
.\capture-env\Scripts\python.exe -c "from importlib.resources import files; from pathlib import Path; Path('experiment.yaml').write_bytes(files('opencapture').joinpath('samples/experiment.yaml').read_bytes())"
.\capture-env\Scripts\opencapture.exe validate experiment.yaml --projects captures
.\capture-env\Scripts\opencapture.exe run experiment.yaml --simulate --projects captures
```

For a physical CLI run, set the actual camera serial, OpenSync discovery ID and output mapping in the YAML, then omit `--simulate`. The hardware qualification procedure covers device identification, pulse command acknowledgements, stopping, and inspecting the original image. [Bench procedure](docs/bench-qualification.md)

## Run locally

Use Python 3.11 or later. In PowerShell, run

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\python -m opencapture --port 5107
```

On Linux, use `python3 -m venv .venv` and `.venv/bin/python`. Open [OpenCapture](http://127.0.0.1:5107). The server binds to loopback. Run with `--demo` and a separate `--projects DIRECTORY` to open the sample projects and use simulated cameras.

## Projects

In **Projects → Create Project**, **Browse...** opens the capture host’s system folder picker at the user’s home directory. Select the parent directory or paste its path into **Parent folder**. OpenCapture creates a folder with the project name inside it. The default parent is `~/OpenCapture Projects/`. Use `--projects DIRECTORY` or `OPENCAPTURE_PROJECT_ROOT` to use an existing project root outside the app-data directory.

**Projects → Load Project…** also starts in the user’s home directory. Select the OpenCapture project directory containing `project.json`. OpenCapture remembers projects opened outside the default directory across restarts. If the directory lacks a valid OpenCapture project, a modal identifies the selected directory and the current project stays open.

Select a TIFF under **images** or **calibration** in the project tree to open it in the main **Image Viewer**. You can browse saved images with all equipment disconnected. **Download original TIFF** retrieves the selected file at its original resolution and bit depth.

**Project Settings** and the **project.json** tree entry edit the project's properties and notes. **Image layout** is chosen at creation. A new project's **devices** folder starts empty. Saving a synchronizer assignment adds a shortcut named for the assigned device. It stays visible while the device is offline and disappears when the assignment is removed. Device and notes shortcuts edit records in `project.json`. Saves check the project revision and replace that file atomically. Cancel discards the open draft. A failed save leaves it available for correction.

**Save/Send** saves the acquisition settings to the open project. With a
synchronizer assigned, it also writes the requested timing to
`synchronizer-timing.json` in the project directory, then sends it to the
adapter selected in the synchronizer profile. The dialog shows the device
exchanges and any error. The acquisition settings stay saved if sending
fails. **Start Capture** arms the cameras and starts the sequence.

With **Save TIFFs** selected, click **Start Capture**. For **Physical button** start, wait for **Armed** before pressing Run. The progress panel shows the device state, complete sample count, faults and output folder. **Stop Capture** requests an orderly stop. Free Run and Triggered both collect frames in RAM and check each camera's count before saving. In **Review buffered capture**, you can remove a sample from all cameras before choosing **Close and save TIFFs**. Enable **Preferences → Keep images from incomplete captures** to review and save frames after a failed count check or an early stop. Reopening the project in the same server session restores the run status. Saved TIFFs appear in the project's **images** tree.

**Utilities → Sharpness** uses one assigned camera and the project's selected illumination profile for a finite 60-frame single-exposure sequence. The live image and mean squared gradient update as frames arrive. Close requests a stop, waits for cleanup, and removes the utility's temporary images.

## Shared profiles

A fresh library includes the Basler acA2500-60um and a2a1920-160umBAS
camera profiles and the OpenSync synchronizer profile. Both cameras have a
17 µs trigger-to-exposure delay. Their minimum interframe times are 95 µs
and 65 µs, respectively. Create a laser profile for your own illumination
hardware. The sample experiments carry their own simulated illumination.

Open **Profiles** to create, edit or delete camera, synchronizer and laser profiles. Each profile has its own JSON file in `~/.opencapture/profiles/` with a `type` of `camera`, `synchronizer` or `laser`. The library is shared across projects for that user. The optional `OPENCAPTURE_PROFILE_ROOT` points to a separate profile directory outside app-data with its own `profiles-manifest.json`. **Laser Profiles** opens blank. Selecting a profile loads its Flashlamp or Diode fields. Deleting requires confirmation.

Each project retains the definitions used for its saved assignments. Edits to the library are available throughout setup. If a shared profile is deleted, a project already using it can still resolve its assignment from the saved copy. Changing a synchronizer's channel counts takes effect in the routing editor when its assignment is saved.

## Capture-host data

The packaged starter tree has the layout of `~/.opencapture/`. OpenCapture copies its indexed files on the first run. You can also copy the [starter tree from a clean repository checkout](opencapture/defaults/) to `~/.opencapture/` before the first run.

OpenCapture stores project settings, TIFFs and calibration data in the respective project directories, outside the app-data folder.

The root `manifest.json` indexes profiles and adapters by ID and records the SHA-256 of every file in `~/.opencapture/` except the manifest itself. Profile and adapter changes update the manifest automatically. Run `opencapture --verify-state` to check for missing, added or modified files. Back up the manifest along with the files it indexes.

## Devices and adapters

The **Adapters** menu lists the installed adapters by name. Select a name to open that adapter's settings. To add an adapter, open **Manage Adapters…**, click **New Adapter**, enter its name, and use **Browse...** to select a Python file from the capture host. **Save Changes** copies the file into `~/.opencapture/adapters/` and updates the manifest and menu.

**Profiles → Camera Profiles → Trigger input** selects the camera-side input from 0 through 7. Choose the number wired to the synchronizer and save the camera assignment. A selection of 3 freezes as `Line3` in the effective YAML. Older profiles can still be opened and edited. Physical browser capture prompts for the missing input.

**Devices → Assign Cameras** discovers cameras by serial number. Select a camera profile and an available slot from **cam0** through **cam7**, then save. The v2 project configuration supports at most eight distinct camera slots; discovery may report more physical cameras. Synchronizer camera output choices use the same cam0–cam7 range. Choose **Unassigned** to release the slot. A matching model name preselects a profile. **Assign Synchronizers** registers a discovered synchronizer with its profile, selects the active device and saves its channel routing and laser profile. **Unregister** followed by **Save Assignment** removes a registration. A saved device that has been unplugged appears as **Offline** and can still be unassigned. **Refresh** rescans the host while keeping the open draft.

- **OpenSync** uses the PWA's USB serial filter, 19,200 baud and CRLF framing with an appended error query. Setup sends `*IDN?` to matching candidates and verifies the OpenPIV/OpenSync identity. Registration uses the serial number so changing COM ports preserves the assignment. [Upstream PWA transport](https://github.com/ErichZimmer/OpenSync/blob/92da88892d089379d3a3742a3151689e18cf5eec/software/pwa/modules/connectionManager.mjs)
- **GenICam** discovers cameras through the CTIs in `~/.opencapture/adapters/cti/`. It tries all managed producers and reports errors per producer. When the managed library is empty, it searches the matching `GENICAM_GENTL64_PATH` or `GENICAM_GENTL32_PATH` and pylon runtime locations for `ProducerU3V.cti` and `ProducerGEV.cti`. Set `OPENCAPTURE_GENTL_CTI` to an OS-path-separated list of absolute CTI filenames to choose producers explicitly. **Devices → Discovery Details…** shows detected devices, producer paths, and driver errors.

To add vendor runtime resources, run `opencapture install-cti VENDOR FILE [FILE ...]` with the vendor's CTIs, matching runtime libraries, and license files. For Basler, use `basler` as the vendor name. The command copies the supplied files to `~/.opencapture/adapters/cti/basler/` and updates the shared SHA-256 manifest. Use the vendor's install procedure for any required transport drivers.

Adapter scripts can use `Path(__file__).parent` to locate resources under `~/.opencapture/adapters/`, including the `cti/` folder.

**Camera Profiles** and **Synchronizer Profiles** both list every installed
adapter by name. Select the adapter for the device. The profile stores its
registry ID, so renaming the adapter preserves the selection.

Basler image capture uses `pypylon`. If GenTL detects a Basler camera and
`pypylon` cannot load, **Assign Cameras** and **Discovery Details…** show
the cause. You can still assign the camera to a project slot.

### Camera adapter API

Subclass `CameraAdapter` from `opencapture.adapters.camera` and export
the class as `camera_adapter = MyCameraAdapter` in your Python file.
Import the file in **Manage Adapters**, select its name in **Camera
Profiles**, then assign that profile to a slot in **Assign Cameras**.
Each slot uses its own adapter instance. Browser capture, CLI capture,
Sharpness and calibration all use that selection.

| Method | What the adapter supplies |
| --- | --- |
| `scan()` | Class method returning `(devices, issues)`. Each device has a stable, globally unique `id`, a `vendor`, `model`, display `name`, `serial`, `connection` and `port`. Discovery leaves cameras idle. |
| `create_stream(assignment, roles, cancelled=None)` | Return an unopened stream for one slot. The assignment contains `alias`, `serial`, `profile`, `exposure_us`, `pixel_format`, `trigger_input` and `trigger_edge`. Discovered cameras also supply their native `device_id`. Serial-only YAML remains supported. |
| `connect(assignment)`, `close()` | For calibration, open one session for preview and triggered streams. The host uses `with adapter.open(assignment)`. Close restores the original settings, releases the handle and supports retries after a disconnect. |
| `preview()`, `set_exposure(us)` | For calibration, return an owned grayscale Pillow image and set the temporary exposure. Expose the current `exposure_us`, `exposure_limits` in µs and `pixel_format` as properties. Streams created during calibration borrow the open session until they close. |

A capture stream exposes its `slot` and `serial`. Implement `arm()`,
`frame_size_bytes()`, `read_event()`, `read()`, `finish()` and
`close()` as specified by `CameraStream` in the same module.
`arm()` opens and configures the device. Check the optional
`cancelled` event during lengthy setup. `read()` returns an owned
NumPy array in a `Frame`, with a one-based sample number and the role
from the supplied sequence, or `None` while waiting. Return
`StreamEvent.DRAINED` after the last buffered frame. A stream can
provide `verify_ready()` for the final readiness check before start.

For multi-camera calibration, set `identifies_trigger_edges` to true
only when the stream can identify frames from the common trigger.
The host assembles one verified frame per participating slot. The
bundled `GenICamAdapter` discovers through GenTL producers and uses
pypylon for Basler streams. Other camera adapters can use their own SDK.
An adapter that uses GenTL can also implement the class method
`producer_paths(state)`. Discovery lists those paths in the UI and
passes them to `scan(producers)`.

### Synchronizer adapter API

Import `SynchronizerAdapter` from `opencapture.adapters.synchronizer`.
Implement the methods below and export the class from your adapter file,
for example `synchronizer_adapter = MyTimerAdapter`. Import that Python
file in **Manage Adapters**, or install it with
`opencapture --install-adapter ADAPTER_ID path/to/adapter.py`.
Then select it in a synchronizer profile.
Capture, Sharpness and calibration use the assigned profile.

| Method | Contract |
| --- | --- |
| `scan()` | Class method returning `(devices, issues)`. Each record has a stable, globally unique `id`, a `name`, a `serial` and a `port` or address in the `port` field. Probe identity and leave acquisition idle. |
| `connect(device_id)`, `close()` | Open the selected device and release it on exit. The base class provides `with adapter.open(device_id)` and calls `close()` even after a partial connection or failed load. Repeated cleanup must be safe. Raise if an owned sequence cannot be confirmed stopped. |
| `load(clock_params, pulse_params)` | Translate the two dictionaries, check device acknowledgement and return on acceptance. Leave the master idle. Raise an exception with the device's reason on rejection. |
| `arm()`, `start()` | Arm after the cameras are ready. Software start calls `start()`. Device-button start waits for the operator after `arm()`. |
| `status()` | Report a normalized state. Use `IDLE`, `ARMING`, `RUNNING`, `DISARMING`, `ABORT_REQUESTED`, `ABORTING` or `ABORTED`. |
| `stop()` | Stop and disarm the owned sequence, wait for confirmation, and return its terminal state. Raise when confirmation fails so the host can retain ownership and retry. |
| `capabilities(wiring=None)`, `trigger()` | Return `SynchronizerCapabilities` for the connected device. The defaults support software start. Advertise `physical` start or `software_trigger` only when supported. A software trigger emits one event. |

The master clock dictionary contains `state`, `divider`, `period` in
seconds, `bcounter`, `pcounter`, `ocounter`, `trigger_mode`,
`trigger_edge`, `gate_mode` and `gate_level`. An enabled input beyond
input 1 adds `trigger_inputs` or `gate_inputs` in profile channel order.

The pulse dictionary is keyed by `channel_1`, `channel_2` and so on.
Each output has `state`, `divider`, `data`, `wcounter`, `bcounter`,
`pcounter`, `ocounter`, `sync` and `output_level`. The `data` list holds
absolute rising and falling edge times in seconds from the beginning of
the sample. For example, `[0.000010, 0.000012]` requests a pulse starting
at 10 µs and ending at 12 µs. Disabled channels have an empty list.
Runs archive the dictionaries in the sequence section of their effective
experiment YAML.

Adapters can append a record to `self.transcript` for each exchange.
Use `command` for the operation and `raw` for the list of reply lines.
An optional `request` records the complete wire command and `error`
records a device or transport error. Append as commands run so partial
results are available on failure. During a long load, check the optional
`self.cancelled` event between commands.

The bundled `OpenSyncAdapter` implements this contract using SCPI.

The calibration utility retains its separate fixture and hardware backends. See the [calibration guide](docs/calibration.md) for its existing workflow.

## Python package layout

| Package | Responsibility |
| --- | --- |
| `opencapture.adapters` | Camera and synchronizer interfaces, device discovery, registry and vendor implementations |
| `opencapture.profiles` | Profile definitions, validation and the shared profile library |
| `opencapture.projects` | Project storage, device assignments and directory selection |
| `opencapture.acquisition` | Capture controller, timing sequences, frame buffering, simulation and Sharpness |
| `opencapture.calibration` | Calibration sessions, camera and synchronizer setup, and capture groups |

`opencapture.app` creates the Flask application. The public modules
`opencapture.experiment` and `opencapture.dataset` provide access to
experiment YAML and saved runs. Previously installed adapter scripts can
continue using their original import paths.

## Verification

Run the server checks, verify the offline Arcane dependencies, and build a wheel from the checkout.

```powershell
.\.venv\Scripts\python -m unittest discover -s tests
.\.venv\Scripts\python -m opencapture.assets
.\.venv\Scripts\python -m pip wheel --no-deps . --wheel-dir dist
```

The build verifies the Arcane dependencies, their licenses, and the OpenCapture starter tree against their SHA-256 manifests. Python installation may require internet access for the Python dependencies and build tools. An existing wheelhouse can be used with pip's `--no-index --find-links DIRECTORY` options.

For the optional browser acceptance check, activate the Python environment and run the following commands with Node.js 22 or later.

```powershell
.\.venv\Scripts\Activate.ps1
npm install
npx playwright install chromium
npm run test:browser
```

The browser check launches disposable Flask instances, saves and reloads assignments across a server restart, and forces a conflicting save in a second session. It checks the error dialog, draft values, returned focus and project files. It also exercises the project chooser, settings, camera assignments and profile editors. Set `OPENCAPTURE_BROWSER_EXECUTABLE` to use an installed Chromium-based browser, or `OPENCAPTURE_PYTHON` to select a Python interpreter. Set `OPENCAPTURE_SCREENSHOTS` to a directory to keep visual evidence.

The bundled Arcane OS code is AGPL-3.0-only and its bundled MIT dependencies retain their licenses. See [vendor provenance and notices](opencapture/static/vendor/PROVENANCE.md).
