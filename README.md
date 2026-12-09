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

Install the wheel on the capture host, then register each vendor's GenTL
producer and its companion files together. A Basler bundle can contain
both USB3 and GigE producers.

```sh
opencapture install-cti basler path/to/ProducerU3V.cti path/to/ProducerGEV.cti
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
