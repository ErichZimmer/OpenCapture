# OpenCapture V3 bench qualification

Simulation covers the three image modes. Physical qualification requires the operator's camera, flashed Pico 2, illumination source and wiring. Record the wheel SHA-256, operating system and test date with the following results.

## Tested wheel

The Windows offline installation used Python 3.12.14 and
`opencapture-0.3.0-py3-none-any.whl` with SHA-256
`9480cf28b9b6333144cd1b2c9f21fc8b229455ac79f5f73faef8f9b5c3d648a5`.
The offline verifier installed this wheel with the hardware extra and
copied the same bytes to `.venv/verified-wheel/` in the implementation
worktree.

The clean-install check used the following commands on Windows from the
implementation worktree. The temporary environment can be recreated.
The simulation output under `.venv/verified-wheel/four-camera` is retained.

```powershell
$check = Join-Path $PWD '.venv\i-n5c9ipal'
$envDir = Join-Path $check 'e'
$py = Join-Path $envDir 'Scripts\python.exe'
$cli = Join-Path $envDir 'Scripts\opencapture.exe'
$wheel = Join-Path $PWD '.venv\verified-wheel\opencapture-0.3.0-py3-none-any.whl'
$wheelhouse = Join-Path $PWD '.venv\wheelhouse'
$env:OPENCAPTURE_PROFILE_ROOT = Join-Path $check 'profiles'
$env:OPENCAPTURE_HOST_LOCK = Join-Path $check 'host.lock'
.\.venv\python.exe -I -B -m venv $envDir
& $py -I -m pip --isolated --disable-pip-version-check install --no-index --find-links $wheelhouse "${wheel}[hardware]"
& $py -I -B -m opencapture.assets
$outputDir = Join-Path $PWD '.venv\verified-wheel\four-camera'
$plan = Join-Path $outputDir 'run_42884a18fdb84b56b6901805d40c45d8\experiment.yaml'
& $cli validate $plan --projects $outputDir
& $cli run $plan --simulate --projects $outputDir
& $py -I -B -m opencapture serve --demo --projects (Join-Path $check 'demo') --port 5107
```

The installed CLI produced 2 single-exposure, 16 A/B and 2
autocorrelation TIFFs in the three mode checks. A separate four-camera
run confirmed every TIFF's pixels, bit depth and ImageDescription
against its CSV row. Run `d834c555-5b57-4e41-8e75-49ba1037d0f2`
saved two pairs per camera using Mono8, Mono10, Mono12 and Mono16.
The original `images/cam3/pair_000002_b.tif` contained the 16-bit
pixels `[[3, 2], [4, 65535]]`. The retained dataset is
`.venv/verified-wheel/four-camera/run_ba22497c8073466da9224e97fff3619a`.

Eight installed Flask workflow tests passed. They covered CLI replay of
the browser plan, physical-start waiting, waveform rejection, stop and
reconnect during a stalled image read, original TIFF downloads across
confirmation, Sharpness feedback, and camera recovery time. The installed
server printed its Flask startup banner. Windows denied the loopback HTTP
request with error 10013. Live browser regressions remain pending on a host
with Playwright and loopback access.

## Physical qualification

For the shortest bench run, launch the installed app with `serve --port
5107` and open a capture project on the host.

1. Unplug the Pico. Refresh **Assign Cameras**, select the Basler by
   serial, and save its camera profile, wired trigger input and slot.
2. Connect the Pico. Refresh **Assign Synchronizers**, check the raw
   identity, and save the synchronizer, illumination and output assignments.
3. Choose **Single exposure**, software start, 5 Hz and a supported exposure.
   Apply the settings and compare the requested 200000 µs period with the
   raw reply in seconds. Continue when the application reports verified ready.
4. Select **Save TIFFs**, choose 100 samples, and click **Start Capture**.
   After the first TIFF appears, stop, check the terminal status and open
   the original image. Repeat with two samples and allow normal completion.

The fixture suite ran 293 tests in 397.277 seconds with 10 skips. The
physical checks below require the operator's devices.

| Physical check | Procedure and evidence to retain | Current evidence |
| --- | --- | --- |
| Basler discovery | Unplug the Pico. Open **Devices → Assign Cameras → Refresh**. Record the model, serial, pylon version, CTI path and transport. Select the profile and a slot from cam0 through cam7, save, then reopen the assignment. | Awaiting bench |
| OpenSync identification | Connect the Pico. Use **Devices → Assign Synchronizers → Refresh**. Record its port and complete `*IDN?` reply. Register it and save. Reconnect on another port and refresh. Check that the same serial remains selected and the rig stays idle. | Awaiting bench |
| Wiring and capabilities | Set **Profiles → Camera Profiles → Trigger input** to the wired camera input number (0–7) and save the assignment. Record each camera input and edge, its wired OpenSync output, the illumination outputs, and the supported signal voltage. The built-in acquisition mapping uses LVTTL and a 1 µs camera trigger pulse. Verify these against the connected devices. Confirm unpacked monochrome pixels, FrameStart triggering and FrameTriggerWait readiness. Record the available Counter1 sources, readable chunks and overtrigger-event support. For Double Exposure, also record the input-edge counter, device timestamp frequency and measured trigger jitter. | Awaiting bench |
| Apply while idle | Assign the camera, synchronizer, outputs and laser profile. Select free run, 5 Hz, two samples, and an exposure supported by the camera. Click **Apply to OpenSync**. Retain the firmware and command versions, clock burst count, output buffers, queried settings and raw replies. At 5 Hz the requested period is 200000 µs and the expected `:PULS0:PER?` reply in seconds is 0.2. Check the actual comparison and final idle status. For externally triggered timing, measure from the external trigger to the camera's selected edge. The requested delay must accommodate both the flashlamp lead and the falling-edge pulse width when applicable. | Awaiting bench |
| Browser stop and image | Select **Single exposure**, **Save TIFFs** and 100 samples. Click **Start Capture**, wait for the first indexed frame, and choose **Stop Capture**. Record the terminal device status, abort source, counts and run folder. Open **Open saved TIFF**, download the original, and compare its pixels and ImageDescription to its CSV row. | Awaiting bench |
| Software completion | Select two samples. Verify success, final IDLE and exact counts on each camera. Reopen the project and locate the run under **images**. | Awaiting bench |
| Physical Run/Stop | Select **Physical button**. Click **Start Capture**, wait for **Armed**, then press the device Run button within the start deadline. Press its Stop button during a longer run. Inspect the reported transition and saved partial images. | Awaiting bench |
| Single exposure timing | Measure one camera edge and one illumination pulse per sample, with illumination inside the open shutter. Record the traces and TIFF count. | Awaiting bench |
| Double Exposure timing | Set an interframe time that allows camera recovery. Measure distinct A and B triggers and lighting pulses. Check two indexed, correctly ordered TIFFs per camera per pair. | Awaiting bench |
| Autocorrelation timing | Choose a separation shorter than the exposure, allowing time for both pulses. Measure both lighting pulses inside one shutter interval and check one indexed TIFF per camera per sample. | Awaiting bench |
| Sharpness | Open **Utilities → Sharpness**, select the assigned camera, and verify the indicated illumination. Adjust focus while watching the preview and gradient score. Close, confirm stop, then start a fresh experiment. | Awaiting bench |
| Calibration | Use the measured wiring with `--calibration-hardware`. Exercise timed and triggered capture, inspect a saved group and confirm stop and exposure restoration on exit. | Awaiting bench |

The supplied acA2500-60um capability fixture (serial 40190752) exposes Line1 for triggering and FrameStart as its only counter source. For this configuration, qualify Single exposure first. The app requires FrameStartOvertrigger events and CounterValue chunks. During capture, the frame index points to unpaired originals. For Single exposure, a clean finite completion with contiguous chunks and exact counts on every camera confirms the sample numbers. An abort, gap or overtrigger leaves the images unpaired. Allow space for a second copy of the images during confirmation. For Double Exposure on a capable model, enter the qualified trigger jitter in its camera profile and verify the reported timestamp tick frequency. Choose distinct A-to-B and between-pair intervals. The timestamps on each camera must corroborate the programmed spacing before the app publishes A/B roles. Disconnect one camera input for an edge on a controlled bench run and check that the interrupted sequence leaves every image unpaired. Calibration has its own counter and timing requirements.

Retain the effective YAML, run report, frame index and an original image for each mode tested. The report identifies the capture source, applied SCPI transcript, camera setting readbacks, overtrigger-event support, timestamps and terminal status. Programmed timing is recorded in microseconds. Attach the measured timings to the bench record.

The calibration guide gives the wiring-file fields, counter requirements and procedure for a qualified software trigger. [Calibration guide](calibration.md)
