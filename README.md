# OpenCapture

OpenCapture is a local Flask workspace for OpenPIV projects, reusable equipment profiles and capture-host device assignments. The normal setup workspace runs with an empty inventory when no supported hardware is connected.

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

**Send** and **Start Capture** save the main acquisition fields and output preferences to the open project. Reopening the project restores these settings. In the demo, clicking **Start Capture** also previews the sample result when a sample camera is assigned. Start Capture requires a click or tap.

## Shared profiles

Open **Profiles** to create, edit or delete camera, synchronizer and laser profiles. Each profile has its own JSON file in `~/.opencapture/profiles/` with a `type` of `camera`, `synchronizer` or `laser`. The library is shared across projects for that user. The optional `OPENCAPTURE_PROFILE_ROOT` points to a separate profile directory outside app-data with its own `profiles-manifest.json`. An existing override inside app-data migrates into the shared library on upgrade. **Laser Profiles** opens blank. Selecting a profile loads its Flashlamp or Diode fields. Deleting requires confirmation.

Each project retains the definitions used for its saved assignments. Edits to the library are available throughout setup. If a shared profile is deleted, a project already using it can still resolve its assignment from the saved copy. Changing a synchronizer's channel counts takes effect in the routing editor when its assignment is saved.

## Capture-host data

The packaged starter tree has the layout of `~/.opencapture/`. OpenCapture copies its indexed files on the first run. You can also copy the [starter tree from a clean repository checkout](opencapture/defaults/) to `~/.opencapture/` before the first run. Existing installations with a `profiles/catalog.json` migrate on startup. Profile IDs and the library revision carry over. The original catalog remains on disk as a migration backup.

Stop the previous OpenCapture instance before upgrading. On the first launch, OpenCapture moves the former `~/.opencapture/projects/` directory to `~/OpenCapture Projects/` if that destination is available. If both folders already exist, move the older project folders to a separate project location so their contents stay intact. OpenCapture stores project settings, TIFFs and calibration data in the respective project directories.

The root `manifest.json` indexes profiles and adapters by ID and records the SHA-256 of every file in `~/.opencapture/` except the manifest itself. Profile and adapter changes update the manifest automatically. Run `opencapture --verify-state` to check for missing, added or modified files. Back up the manifest along with the files it indexes.

## Devices and adapters

**Devices → Assign Cameras** discovers cameras by serial number. Select a camera profile and an available slot from **cam0** through **cam11**, then save. Choose **Unassigned** to release the slot. A matching model name preselects a profile. **Assign Synchronizers** registers an identified OpenSync with its profile, selects the active device and saves its channel routing and laser profile. **Unregister** followed by **Save Assignment** removes a registration. A saved device that has been unplugged appears as **Offline** and can still be unassigned. **Refresh** rescans the host while keeping the open draft.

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
