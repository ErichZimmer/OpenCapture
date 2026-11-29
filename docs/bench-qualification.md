# OpenCapture V3 bench qualification

Simulation covers the three image modes. Physical qualification requires the operator's camera, flashed Pico 2, illumination source and wiring. Record the wheel SHA-256, operating system and test date with the following results.

## Tested wheel

The Windows offline installation used Python 3.12.14 and
`opencapture-0.3.0-py3-none-any.whl` with SHA-256
`3af795576a3fcb5fc4474d2bd9f16af1aae54fe02f71cdf70a2f54262b36edfa`.
An independent build produced identical bytes. The tested wheel is in
`.venv/verified-wheel/` in the implementation worktree.

To repeat the clean installation from that worktree, use a fresh short
environment path in place of `C:\oc\e`. The installed launch command
below selects the demo project and simulated devices.

```powershell
.\.venv\python.exe -I -B -m venv C:\oc\e
C:\oc\e\Scripts\python.exe -I -m pip --isolated --disable-pip-version-check install --no-index --find-links .\.venv\wheelhouse ".\.venv\verified-wheel\opencapture-0.3.0-py3-none-any.whl[hardware]"
C:\oc\e\Scripts\python.exe -I -B -m opencapture.assets
C:\oc\e\Scripts\opencapture.exe serve --demo --projects C:\oc\demo --port 5107
```

The installed CLI produced 2 single-exposure, 16 A/B and 2
autocorrelation TIFFs in the three mode checks. A separate four-camera
run confirmed every TIFF's pixels, bit depth and ImageDescription
against its CSV row. Run `fa75fb0d-72d1-46ea-bca6-1ec70902a1b5`
saved two pairs per camera using Mono8, Mono10, Mono12 and Mono16.
The original `images/cam3/pair_000002_b.tif` contained the 16-bit
pixels `[[3, 2], [4, 65535]]`. The retained dataset is
`.venv/verified-wheel/four-camera/run_42884a18fdb84b56b6901805d40c45d8`.

Five installed Flask workflow tests exercised the project API, including
CLI replay of the effective YAML, physical-start waiting, stop, reconnect,
original TIFF downloads and Sharpness. The installed server announced
its loopback listener. The test environment blocked loopback connections
and lacked Playwright, so the live browser checks remain pending.

## Physical qualification

| Physical check | Procedure and evidence to retain | Current evidence |
| --- | --- | --- |
| Basler discovery | Unplug the Pico. Open **Devices → Assign Cameras → Refresh**. Record the model, serial, pylon version, CTI path and transport. Select the profile and a slot from cam0 through cam7, save, then reopen the assignment. | Awaiting bench |
| OpenSync identification | Connect the Pico. Use **Devices → Assign Synchronizers → Refresh**. Record its port and complete `*IDN?` reply. Register it and save. Reconnect on another port and refresh. Check that the same serial remains selected and the rig stays idle. | Awaiting bench |
| Wiring and capabilities | Set **Profiles → Camera Profiles → Trigger input** to the wired camera input number (0–7) and save the assignment. Record each camera input and edge, its wired OpenSync output, the illumination outputs, and the supported signal voltage. The built-in acquisition mapping uses LVTTL and a 1 µs camera trigger pulse. Verify these against the connected devices. Confirm unpacked monochrome pixels, FrameStart triggering and FrameTriggerWait readiness. Record the available Counter1 sources, readable chunks and overtrigger-event support. Double Exposure requires a counter on the wired input. | Awaiting bench |
| Apply while idle | Assign the camera, synchronizer, outputs and laser profile. Select free run, 5 Hz, two samples, and an exposure supported by the camera. Click **Apply to OpenSync**. Retain the firmware and command versions, clock burst count, output buffers, queried settings and raw replies. At 5 Hz the requested period is 200000 µs and the expected `:PULS0:PER?` reply in seconds is 0.2. Check the actual comparison and final idle status. For externally triggered timing, measure from the external trigger to the camera's selected edge. The requested delay must accommodate both the flashlamp lead and the falling-edge pulse width when applicable. | Awaiting bench |
| Browser stop and image | Select **Single exposure**, **Save TIFFs** and 100 samples. Click **Start Capture**, wait for the first indexed frame, and choose **Stop Capture**. Record the terminal device status, abort source, counts and run folder. Open **Open saved TIFF**, download the original, and compare its pixels and ImageDescription to its CSV row. | Awaiting bench |
| Software completion | Select two samples. Verify success, final IDLE and exact counts on each camera. Reopen the project and locate the run under **images**. | Awaiting bench |
| Physical Run/Stop | Select **Physical button**. Click **Start Capture**, wait for **Armed**, then press the device Run button within the start deadline. Press its Stop button during a longer run. Inspect the reported transition and saved partial images. | Awaiting bench |
| Single exposure timing | Measure one camera edge and one illumination pulse per sample, with illumination inside the open shutter. Record the traces and TIFF count. | Awaiting bench |
| Double Exposure timing | Set an interframe time that allows camera recovery. Measure distinct A and B triggers and lighting pulses. Check two indexed, correctly ordered TIFFs per camera per pair. | Awaiting bench |
| Autocorrelation timing | Choose a separation shorter than the exposure, allowing time for both pulses. Measure both lighting pulses inside one shutter interval and check one indexed TIFF per camera per sample. | Awaiting bench |
| Sharpness | Open **Utilities → Sharpness**, select the assigned camera, and verify the indicated illumination. Adjust focus while watching the preview and gradient score. Close, confirm stop, then start a fresh experiment. | Awaiting bench |
| Calibration | Use the measured wiring with `--calibration-hardware`. Exercise timed and triggered capture, inspect a saved group and confirm stop and exposure restoration on exit. | Awaiting bench |

The supplied acA2500-60um capability fixture (serial 40190752) exposes Line1 for triggering and FrameStart as its only counter source. For this configuration, qualify Single exposure first. The app requires FrameStartOvertrigger events and CounterValue chunks. During capture, the frame index points to unpaired originals. After a clean finite completion with contiguous chunks and exact counts on every camera, the app confirms the sample numbers. An abort, gap or overtrigger leaves the images unpaired. Allow space for a second copy of the images during confirmation. Double Exposure requires a counter on the wired input. Every Basler sequence retains provisional TIFFs until all cameras meet the finite frame and continuity checks. Disconnect one camera input for an edge on a controlled bench run and check that the interrupted sequence leaves every image unpaired. Calibration has its own counter and timing requirements.

Retain the effective YAML, run report, frame index and an original image for each mode tested. The report identifies the capture source, applied SCPI transcript, camera setting readbacks, overtrigger-event support, timestamps and terminal status. Programmed timing is recorded in microseconds. Attach the measured timings to the bench record.

The calibration guide gives the wiring-file fields, counter requirements and procedure for a qualified software trigger. [Calibration guide](calibration.md)
