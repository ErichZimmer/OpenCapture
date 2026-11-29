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

Compare the printed SHA-256 with the handoff digest for the tested wheel. Open http://127.0.0.1:5107 on the capture host. For a simulated browser session, use `serve --demo --projects DEMO_DIRECTORY --port 5107`. The sample project includes assigned equipment. Set **Interframe time (µs)** to 500, **Pair count** to 2, and **Rep. frequency (Hz)** to 5. Check **Save TIFFs** and click **Start Capture**. When the status reaches success, choose **Open saved TIFF** to inspect the image or download the original.

To run the packaged YAML example, create a destination and extract the sample from the installed package.

```powershell
mkdir captures
.\capture-env\Scripts\python.exe -c "from importlib.resources import files; from pathlib import Path; Path('experiment.yaml').write_bytes(files('opencapture').joinpath('samples/experiment.yaml').read_bytes())"
.\capture-env\Scripts\opencapture.exe validate experiment.yaml --projects captures
.\capture-env\Scripts\opencapture.exe run experiment.yaml --simulate --projects captures
```

For a physical CLI run, set the actual camera serial, OpenSync discovery ID and output mapping in the YAML, then omit `--simulate`. The hardware qualification procedure covers device identification, timing readback, stopping, and inspecting the original image. [Bench procedure](docs/bench-qualification.md)

## Run locally

Use Python 3.11 or later. In PowerShell, run

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\python -m opencapture --port 5107
```

On Linux, use `python3 -m venv .venv` and `.venv/bin/python`. Open [OpenCapture](http://127.0.0.1:5107). The server binds to loopback. Run with `--demo` and a separate `--projects DIRECTORY` to open the v1 sample projects, simulated cameras and capture preview.

## Projects

In **Projects → Create Project**, **Browse...** opens the capture host’s system folder picker at the user’s home directory. Select the parent directory or paste its path into **Parent folder**. OpenCapture creates a folder with the project name inside it. The default parent is `~/OpenCapture Projects/`. Use `--projects DIRECTORY` or `OPENCAPTURE_PROJECT_ROOT` to use an existing project root outside the app-data directory.

**Projects → Load Project…** also starts in the user’s home directory. Select the OpenCapture project directory containing `project.json`. OpenCapture remembers projects opened outside the default directory across restarts. If the directory lacks a valid OpenCapture project, a modal identifies the selected directory and the current project stays open.

**Project Settings** and the **project.json** tree entry edit the project's properties and notes. **Image layout** is chosen at creation. The sidebar lists real image directories and downloadable TIFFs under **images** and **calibration**. A new project's **devices** folder starts empty. Saving a synchronizer assignment adds a shortcut named for the assigned device. It stays visible while the device is offline and disappears when the assignment is removed. Device and notes shortcuts edit records in `project.json`. Saves check the project revision and replace that file atomically. Cancel discards the open draft. A failed save leaves it available for correction.

**Send** saves the acquisition settings to the open project. **Send live** stays disabled. **Apply to OpenSync** saves the draft, programs the selected idle device, and displays the SCPI exchanges and setting comparisons. The clock stays disabled until all cameras are armed. A run repeats the programming and readbacks under its own lock.

With **Save TIFFs** selected, click **Start Capture**. For **Physical button** start, wait for **Armed** before pressing Run. The progress panel shows the device state, complete sample count, faults and output folder. **Stop Capture** requests an orderly stop. Reopening the project in the same server session restores the run status. The TIFFs also appear in the project's **images** tree.

**Utilities → Sharpness** uses one assigned camera and the project's selected illumination profile for a finite 60-frame single-exposure sequence. The live image and mean squared gradient update as frames arrive. Close requests a stop, waits for cleanup, and removes the utility's temporary images.

## Shared profiles

Open **Profiles** to create, edit or delete camera, synchronizer and laser profiles. Each profile has its own JSON file in `~/.opencapture/profiles/` with a `type` of `camera`, `synchronizer` or `laser`. The library is shared across projects for that user. The optional `OPENCAPTURE_PROFILE_ROOT` points to a separate profile directory outside app-data with its own `profiles-manifest.json`. **Laser Profiles** opens blank. Selecting a profile loads its Flashlamp or Diode fields. Deleting requires confirmation.

Each project retains the definitions used for its saved assignments. Edits to the library are available throughout setup. If a shared profile is deleted, a project already using it can still resolve its assignment from the saved copy. Changing a synchronizer's channel counts takes effect in the routing editor when its assignment is saved.

## Capture-host data

The packaged starter tree has the layout of `~/.opencapture/`. OpenCapture copies its indexed files on the first run. You can also copy the [starter tree from a clean repository checkout](opencapture/defaults/) to `~/.opencapture/` before the first run.

OpenCapture stores project settings, TIFFs and calibration data in the respective project directories, outside the app-data folder.

The root `manifest.json` indexes profiles and adapters by ID and records the SHA-256 of every file in `~/.opencapture/` except the manifest itself. Profile and adapter changes update the manifest automatically. Run `opencapture --verify-state` to check for missing, added or modified files. Back up the manifest along with the files it indexes.

## Devices and adapters

**Profiles → Camera Profiles → Trigger input** selects the camera-side input from 0 through 7. Choose the number wired to the synchronizer and save the camera assignment. A selection of 3 freezes as `Line3` in the effective YAML. Older profiles can still be opened and edited. Physical browser capture prompts for the missing input.

**Devices → Assign Cameras** discovers cameras by serial number. Select a camera profile and an available slot from **cam0** through **cam7**, then save. The v2 project configuration supports at most eight distinct camera slots; discovery may report more physical cameras. Synchronizer camera output choices use the same cam0–cam7 range. Choose **Unassigned** to release the slot. A matching model name preselects a profile. **Assign Synchronizers** registers an identified OpenSync with its profile, selects the active device and saves its channel routing and laser profile. **Unregister** followed by **Save Assignment** removes a registration. A saved device that has been unplugged appears as **Offline** and can still be unassigned. **Refresh** rescans the host while keeping the open draft.

- **OpenSync** uses the PWA's USB serial filter, 19,200 baud and CRLF framing with an appended error query. Setup sends `*IDN?` to matching candidates and verifies the OpenPIV/OpenSync identity. Registration uses the serial number so changing COM ports preserves the assignment. [Upstream PWA transport](https://github.com/ErichZimmer/OpenSync/blob/92da88892d089379d3a3742a3151689e18cf5eec/software/pwa/modules/connectionManager.mjs)
- **GenICam** loads the installed Basler USB3 and GigE GenTL producers (`ProducerU3V.cti` and `ProducerGEV.cti`) in place. It searches the matching `GENICAM_GENTL64_PATH` or `GENICAM_GENTL32_PATH` and standard pylon runtime locations. To select specific producers, set `OPENCAPTURE_GENTL_CTI` to an OS-path-separated list of absolute CTI filenames. The **Adapters** menu shows detected devices, producer paths and driver errors.

The adapter entry points live in `~/.opencapture/adapters/`. To install a trusted local replacement and update the manifest, run `opencapture --install-adapter genicam path/to/genicam.py` or `opencapture --install-adapter opensync path/to/opensync.py`. The adapter source declares `scan()` and the corresponding rig factory (`camera_adapter` or `synchronizer_adapter`). GenICam also declares `producer_paths()`. Refresh device discovery to load an updated adapter. Restart a running hardware calibration server to use the new rig factory.

The calibration utility retains its separate fixture and hardware backends. See the [calibration guide](docs/calibration.md) for its existing workflow.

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
