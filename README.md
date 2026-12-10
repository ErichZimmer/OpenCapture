# OpenCapture

![OpenCapture workspace showing the project tree, assigned devices, image viewer, and acquisition controls](./assets/opencapture-workspace.png)

OpenCapture coordinates camera exposures and illumination for particle
image velocimetry (PIV). In the local browser workspace, you can check
focus, set the time between exposures, and record images from one or
more cameras.

Each project keeps equipment assignments, acquisition settings, and
images together. A shared library of camera, synchronizer, and laser
profiles lets you reuse the same equipment settings across projects.
Projects use `setupVersion: 2` and keep settings for each assigned camera
in `devices/<slot>.json`. Opening an incompatible project or profile
reports an error and preserves the saved files. The
[experiment YAML guide](./docs/experiment-yaml.md) describes the format
used by the CLI and exported captures.

OpenCapture records single exposures, double-exposure image pairs, and
autocorrelation frames. You can also collect
[calibration images](./docs/calibration.md) from all assigned cameras
and record the plate position with each group. You can review saved
TIFFs in the image viewer even when the equipment is disconnected.

## Default supported hardware

| Equipment | Models |
| --- | --- |
| Cameras | Basler acA2500-60um and Basler a2a1920-160umBAS |
| Synchronizer | OpenSync |
| Lasers | OpenLDS (diode) and EverGreen 200 mJ (flashlamp) |

OpenCapture v3 includes profiles for both Basler cameras and OpenSync.
Neither laser has a bundled preset. You configure laser timing in a
laser profile, and OpenCapture sends the timing signals through the
synchronizer.

## Quick start

```sh
pip install opencapture
```

OpenCapture is not yet published on PyPI, so this command does not
currently install it.

The Meson build selects the Basler USB3 and GigE producers for the
capture host. The repository stores them under
`external/cti/basler/<platform>/` with Basler's license and third-party
notices. The wheel includes the selected bundle. On first use OpenCapture
copies it into `~/.opencapture/adapters/cti/basler/` and indexes the
files in its SHA-256 manifest.

| Build target | Bundled Basler producer source |
| --- | --- |
| Windows x86-64 | [pylon 26.01 Windows x64 runtime](https://www.baslerweb.com/en/software/pylon/) |
| Linux x86-64 | [pylon 7.5.0.15658 Linux SDK](https://downloads-ctf.baslerweb.com/dg51pdwahxgw/16EbjATpV78LtOFUQ1VpJM/ab3db40227afb59df3eb1cccf0c5addc/pylon-7.5.0.15658-linux-x86_64_debs.tar.gz) |
| macOS Intel or Apple Silicon | [pylon framework from the official pypylon 26.10 wheels](https://pypi.org/project/pypylon/26.10/#files) |

Install compatible Basler runtime libraries and transport drivers on
the host. On macOS the producers load the pylon framework's
`libgxapi.16.dylib` and `libuxapi.15.dylib`. Make the framework's
`Libraries` directory available to the dynamic loader.

Build a source distribution and a wheel from a committed checkout with
`python -m build`. For reproducible wheel timestamps, set
`SOURCE_DATE_EPOCH` to a fixed Unix timestamp before building.

Use `install-cti` to register additional vendor bundles:

```sh
opencapture install-cti vendor path/to/producer.cti
opencapture devices
```

Run `opencapture` to open the workspace. Run `opencapture serve --demo`
to work with simulated equipment.

The GenICam adapter uses Harvester 1.4.3 for acquisition. OpenCapture
verifies the bundles under `~/.opencapture/adapters/cti/<vendor>/`.
Install any transport driver required by the vendor. In **Devices →
Assign Cameras**, refresh the inventory, choose a camera and save its
profile and slot. Use **Calibration Images → Software Trigger** to check
the camera and its assigned settings with a single exposure.

## Creating and loading projects

On first launch, the workspace shows **No project open**. OpenCapture keeps
its project registry at `~/.opencapture/projects/locations.json` and its
registry lock at `~/.opencapture/projects/locks/registry.lock`. Startup
prepares this app data. Project folders appear when you create a project or
copy one yourself. The same behavior applies to `opencapture serve --demo`,
which uses simulated equipment.

- **Projects → Create Project…** suggests `PIV Experiments` in the capture
  host user's home directory. Keep that parent, enter a different existing
  directory, or choose **Browse…**. Browse opens at the host user's home
  even if the suggested parent does not yet exist. Check **Project path**
  before clicking **Create Project**. Confirming creates the suggested
  parent if needed and saves the new project in its own named folder.
- **Projects → Load Project…** opens a folder picker on the capture host.
  Select the folder containing `project.json`. OpenCapture validates the
  project and records its location. Use this command for existing projects,
  including projects in the former `OpenCapture Projects` directory. If
  you move or copy a registered project, loading that folder updates the
  location for the same project ID.
- **Projects → Remove Projects…** lists registered project names and
  directories. Select the projects, click **Remove**, and confirm with
  **OK**. By default their folders are kept and can be loaded again.
  Select **Remove data** to permanently delete those folders and their
  contents. **Cancel** returns to the list with your selection intact.
- Different project IDs need distinct names. OpenCapture compares names
  without regard to case. If a name conflicts, dismiss the error with **OK**.
  During Create, the form keeps your entries so you can change the name
  and try again. During Load, the workspace keeps its current selection.

To suggest a different parent at launch, pass `--projects DIRECTORY` to
`opencapture serve` or set `OPENCAPTURE_PROJECT_ROOT`. The command-line
option takes precedence. For a YAML capture, `validate` and `run` require
an explicitly selected, existing destination root. See the
[experiment YAML guide](./docs/experiment-yaml.md#destinations-and-saved-projects).

### Files written by the capture host

| Action | Files and directories |
| --- | --- |
| Install the wheel | Python installs OpenCapture, including the examples, in the selected Python environment. |
| Start the server for the first time | The host creates `~/.opencapture/` with `manifest.json`, `profiles/`, `adapters/`, the bundled `adapters/cti/basler/` files, and the project registry and lock listed above. CTI installation uses a temporary directory under `adapters/cti/`. |
| Start again | The host verifies the managed files and reuses the registry. State operations use `opencapture-state-<hash>.lock` in the operating system's temporary directory. Managed file replacements are staged as `.opencapture-temporary-*` inside app data. |
| Open or cancel the project picker | Browsing leaves the registry and the selected parent directory unchanged. |
| Create Project | The host stages the new project in a temporary `.create-*` directory under the selected parent, publishes the named project there, then returns it in the workspace. The registry and its SHA-256 manifest are updated during creation. |
| Load Project | The host reads the selected project and updates the registry and manifest if its location or registered name has changed. |
| Remove Projects | Confirmation removes the selected registrations and updates the manifest. If **Remove data** is checked, the host also deletes each selected project folder. A deletion error leaves that project registered. |

The project registry lock coordinates OpenCapture processes using the same
user state. Device access uses a separate host lock, normally
`opencapture-acquisition.lock` in the operating system's temporary directory.
Web captures and project removal also use `opencapture-project-<hash>.lock`
in that directory, keyed by the project folder. A capture holds this lock
until frame review and cleanup finish. Windows keeps the empty lock file
for reuse. The operating system releases ownership when the server exits.

### Trying an example project

The package includes `jet-experiment` and `wake-experiment` under
`opencapture/samples/`. To find the samples in your installed copy, run
this command in the Python environment where you installed OpenCapture.

```sh
python -c "from pathlib import Path; import opencapture; print(Path(opencapture.__file__).parent / 'samples')"
```

In your file manager, copy either whole example folder and paste it into
a writable location on the capture host. Start `opencapture serve --demo`,
choose **Projects → Load Project…**, and select the pasted folder. Your
settings and captures will be saved in that copy.
