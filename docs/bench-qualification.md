# OpenCapture V3 bench qualification

Simulation covers the three image modes. Physical qualification requires the operator's camera, flashed Pico 2, illumination source and wiring. Record the wheel SHA-256, operating system and test date with the following results.

| Physical check | Procedure and evidence to retain | Current evidence |
| --- | --- | --- |
| Basler discovery | Unplug the Pico. Open **Devices → Assign Cameras → Refresh**. Record the model, serial, pylon version, CTI path and transport. Select the profile and a slot from cam0 through cam7, save, then reopen the assignment. | Awaiting bench |
| OpenSync identification | Connect the Pico. Use **Devices → Assign Synchronizers → Refresh**. Record its port and complete `*IDN?` reply. Register it and save. Reconnect on another port and refresh. Check that the same serial remains selected and the rig stays idle. | Awaiting bench |
| Wiring and capabilities | Record each camera input and edge, its wired OpenSync output, the illumination outputs, and the supported signal voltage. The built-in acquisition mapping uses LVTTL and a 1 µs camera trigger pulse. Verify these against the connected devices. Confirm unpacked monochrome pixels, FrameStart triggering, FrameTriggerWait readiness and an active Counter1 counting the wired edge with CounterValue frame chunks. | Awaiting bench |
| Apply while idle | Assign the camera, synchronizer, outputs and laser profile. Select free run, 5 Hz, two samples, and an exposure supported by the camera. Click **Apply to OpenSync**. Retain the firmware and command versions, clock burst count, output buffers, queried settings and raw replies. At 5 Hz the requested period is 200000 µs and the expected `:PULS0:PER?` reply in seconds is 0.2. Check the actual comparison and final idle status. | Awaiting bench |
| Browser stop and image | Select **Single exposure**, **Save TIFFs** and 100 samples. Click **Start Capture**, wait for the first indexed frame, and choose **Stop Capture**. Record the terminal device status, abort source, counts and run folder. Open **Open saved TIFF**, download the original, and compare its pixels and ImageDescription to its CSV row. | Awaiting bench |
| Software completion | Select two samples. Verify success, final IDLE and exact counts on each camera. Reopen the project and locate the run under **images**. | Awaiting bench |
| Physical Run/Stop | Select **Physical button**. Click **Start Capture**, wait for **Armed**, then press the device Run button within the start deadline. Press its Stop button during a longer run. Inspect the reported transition and saved partial images. | Awaiting bench |
| Single exposure timing | Measure one camera edge and one illumination pulse per sample, with illumination inside the open shutter. Record the traces and TIFF count. | Awaiting bench |
| Double Exposure timing | Set an interframe time that allows camera recovery. Measure distinct A and B triggers and lighting pulses. Check two indexed, correctly ordered TIFFs per camera per pair. | Awaiting bench |
| Autocorrelation timing | Choose a separation shorter than the exposure, allowing time for both pulses. Measure both lighting pulses inside one shutter interval and check one indexed TIFF per camera per sample. | Awaiting bench |
| Sharpness | Open **Utilities → Sharpness**, select the assigned camera, and verify the indicated illumination. Adjust focus while watching the preview and gradient score. Close, confirm stop, then start a fresh experiment. | Awaiting bench |
| Calibration | Use the measured wiring with `--calibration-hardware`. Exercise timed and triggered capture, inspect a saved group and confirm stop and exposure restoration on exit. | Awaiting bench |

Retain the effective YAML, run report, frame index and an original image for each mode tested. The report identifies the capture source, applied SCPI transcript, camera setting readbacks, overtrigger-event support, timestamps and terminal status. Programmed timing is recorded in microseconds. Attach the measured timings to the bench record.

The calibration guide gives the wiring-file fields, counter requirements and procedure for a qualified software trigger. [Calibration guide](calibration.md)
