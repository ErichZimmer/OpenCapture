# OpenCapture

![OpenCapture workspace showing the project tree, assigned devices, image viewer, and acquisition controls](./assets/opencapture-workspace.png)

OpenCapture coordinates camera exposures and illumination for particle
image velocimetry (PIV). In the local browser workspace, you can check
focus, set the time between exposures, and record images from one or
more cameras.

Each project keeps equipment assignments, acquisition settings, and
images together. A shared library of camera, synchronizer, and laser
profiles lets you reuse the same equipment settings across projects.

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
