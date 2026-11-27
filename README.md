# OpenCapture

OpenCapture is a local Flask workspace for setting up OpenPIV acquisition projects. It saves project settings and device assignments on the capture host. The main acquisition screen uses sample data. The calibration utility includes a fixture source and a separately selectable Basler/OpenSync backend.

The [project scope and implementation plan](docs/scope-and-sdlc.md) describes both stages and their separate verification gates.

## Run locally

From the checkout, use Python 3.11 or later. In PowerShell, run

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\python -m opencapture
```

On Linux or macOS, use `python3 -m venv .venv` and `.venv/bin/python` for the install and launch commands. Open [the workspace on port 5000](http://127.0.0.1:5000). The server binds to loopback. All browser scripts, styles and sample assets ship in the package.

## Projects and persistence

The initial workspace contains **Jet experiment** and **Wake experiment**. Use **Projects → Load Project** to switch between them, or **Create Project** to start another. Open **Devices → Assign Synchronizers**, change the assignment, and save. The saved selection appears when you reopen the project or restart the server.

In **Assign Synchronizer**, click **Unregister** beside a device and then **Save Assignment**. Removing the active synchronizer leaves the project unassigned and keeps its routing settings for reuse. The device appears under **Unregistered Devices**, ready to register again. Cameras can be released by selecting **Unassigned** under **Project slot** in **Assign Cameras**.

The capture root defaults to `.opencapture/projects/` under the directory where the server starts. Supply `--projects DIRECTORY` or set `OPENCAPTURE_PROJECT_ROOT` to select a different local root. Each project folder contains two records.

- `project.json` holds editable properties, notes, a revision and assignments by device and profile ID. A project's folder ID stays the same when its display name changes.
- `opensync.json` holds the sample device catalog, stable profile IDs, channel functions and profile parameters for that project.

Choose **Single folder** or **Per camera** under **Image layout** in **Create Project**. **Project Settings** displays the saved layout as read-only.

The sidebar presents a sample project tree. The camera and notes entries open the corresponding editors for data in `project.json`. Device connection and detection labels describe the sample inventory. **Send** applies the current settings to the sample preview. **Start Capture** displays the expected frame counts. **Double Exposure** represents two separate exposures, A and B, for each pair.

The prototype editor supports up to 256 outputs, 256 triggers and 256 gates per profile. Each assignment stores the output function IDs in channel order. A single trigger or gate uses one function ID. Zero or multiple inputs use an array in channel order. Older scalar assignments remain readable when a profile's channel count changes.

The server validates each save against the project's catalog under a capture-root file lock, checks the revision, and replaces `project.json` atomically. A stale edit or storage failure leaves the draft in the open assignment dialog. For a stale edit, copy any desired changes before reopening the project to load its newer revision.

Each Create Project window keeps one creation ID. If a response is lost, retrying with the same settings opens the project already saved by the host. A retry with changed settings reports a conflict and preserves the draft. A new Create Project window starts a separate creation.

## Calibration images

Open **Utilities → Capture Calibration Images** to preview the selected camera, capture timed or triggered groups, and review the TIFF from each assigned camera. The fixture requires no equipment. See the [calibration guide](docs/calibration.md) for the operator workflow, dataset index and physical adapter setup.

## Verification

Run the server checks, verify the offline Arcane dependencies, and build a wheel from the checkout.

```powershell
.\.venv\Scripts\python -m unittest discover -s tests
.\.venv\Scripts\python -m opencapture.assets
.\.venv\Scripts\python -m pip wheel --no-deps . --wheel-dir dist
```

The build verifies the SHA-256 manifest for the selected Arcane files and their licenses. Python installation may require internet access for Flask, filelock and the build tools. An existing wheelhouse can be used with pip's `--no-index --find-links DIRECTORY` options.

For the optional browser acceptance check, activate the Python environment and run the following commands with Node.js 22 or later.

```powershell
.\.venv\Scripts\Activate.ps1
npm install
npx playwright install chromium
npm run test:browser
```

The browser check launches disposable Flask instances, saves and reloads assignments across a server restart, and forces a conflicting save in a second session. It checks the error dialog, draft values, returned focus and project files. It also exercises the project chooser, settings, camera assignments and profile inspectors. Set `OPENCAPTURE_BROWSER_EXECUTABLE` to use an installed Chromium-based browser, or `OPENCAPTURE_PYTHON` to select a Python interpreter. Set `OPENCAPTURE_SCREENSHOTS` to a directory to keep visual evidence.

The profile inspectors display the sample definitions in `opensync.json`. The capture preview shows expected counts for the selected mode. The bundled Arcane OS code is AGPL-3.0-only and its bundled MIT dependencies retain their licenses. See [vendor provenance and notices](opencapture/static/vendor/PROVENANCE.md).
