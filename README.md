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
