# OpenCapture V3 bench qualification

Simulation covers the three image modes. Physical qualification requires the operator's camera, flashed Pico 2, illumination source and wiring. Record the wheel SHA-256, operating system and test date with the following results.

## Tested wheel

The Windows offline installation used Python 3.12.14 and
`opencapture-0.3.0-py3-none-any.whl` with SHA-256
`4c92c7e9caf8f212ad377e8e7b8c7bc0dc9c0a26c229eab8922542b6f2fb58e1`.
The offline verifier installed this wheel with the hardware extra and
copied the same bytes to `.venv/verified-wheel/` in the implementation
worktree.

The clean-install check used the following commands on Windows from the
implementation worktree, with an isolated temporary Windows profile.
Use a fresh PowerShell session to recreate the temporary environment.
The simulation output under `.venv/verified-wheel/four-camera` is retained.

```powershell
$check = Join-Path $PWD '.venv\i-5b7guqv6'
New-Item -ItemType Directory -Force $check | Out-Null
$env:USERPROFILE = $check
$envDir = Join-Path $check 'e'
$py = Join-Path $envDir 'Scripts\python.exe'
$cli = Join-Path $envDir 'Scripts\opencapture.exe'
$wheel = Join-Path $PWD '.venv\verified-wheel\opencapture-0.3.0-py3-none-any.whl'
$wheelhouse = Join-Path $PWD '.venv\wheelhouse'
$env:OPENCAPTURE_PROFILE_ROOT = Join-Path $check 'profiles'
$env:OPENCAPTURE_HOST_LOCK = Join-Path $check 'host.lock'
.\.venv\python.exe -I -B -m venv $envDir
& $py -I -B -m pip --isolated --disable-pip-version-check install --no-index --find-links $wheelhouse "${wheel}[hardware]"
& $py -I -B -m opencapture.assets
$outputDir = Join-Path $PWD '.venv\verified-wheel\four-camera'
$plan = Join-Path $outputDir 'run_ba22497c8073466da9224e97fff3619a\experiment.yaml'
& $cli validate $plan --projects $outputDir
& $cli run $plan --simulate --projects $outputDir
& $py -I -B -m opencapture serve --demo --projects (Join-Path $check 'demo') --port 5107
```

The installed CLI produced 2 single-exposure, 16 A/B and 2
autocorrelation TIFFs in the three mode checks. A separate four-camera
run confirmed every TIFF's pixels, bit depth and ImageDescription
against its CSV row. Run `562523fb-e062-419b-893d-74fb6276c7bd`
saved two pairs per camera using Mono8, Mono10, Mono12 and Mono16.
The original `images/cam3/pair_000002_b.tif` contained the 16-bit
pixels `[[3, 2], [4, 65535]]`. The retained dataset is
`.venv/verified-wheel/four-camera/run_8ac88e747ce94702bf3ade3e1e701c91`.

The installed project, capture and calibration suites ran 51 tests in
54.652 seconds. There were 50 passes and one skip. Flask's test client
exercised the workspace routes, including replaying a browser plan through
the installed CLI and comparing the resulting TIFFs and index.

The installed server started at `http://127.0.0.1:5107/`. Windows denied
the loopback HTTP request with error 10013. The current Playwright tests
could not start because the package was unavailable. The previous wheel
at commit `b4ecbbd78c8858eb1c5e956098f5195840c1bf08` has separate
operator evidence for the installed Edge scenario and five browser
regressions. A live browser run on this wheel remains open.

The source fixture suite ran 311 tests in 393.442 seconds with 10 skips.
The asset manifests verified 21 vendor files and nine starter files.
All 94 packaged application files matched the worktree byte for byte.
Node parsed the three changed JavaScript modules and both browser test
files. A component check held the Sharpness close response open and
confirmed that Start stayed disabled. Another check lost the start
response, received HTTP 404, and confirmed that closing still stopped
the original UUID. Ruff was unavailable for the format and lint checks.

## Physical qualification

For the shortest bench run, launch the installed app with `serve --port
5107` and open a capture project on the host.

1. Unplug the Pico. Refresh **Assign Cameras**, select the Basler by
   serial, and save its camera profile, wired trigger input and slot.
   Enter the measured trigger delay and jitter in the assigned profile
   for timestamp alignment in all three modes.
2. Connect the Pico. Refresh **Assign Synchronizers**, check the raw
   identity, and save the synchronizer, illumination and output assignments.
3. Choose **Single exposure**, software start, 5 Hz and a supported exposure.
   Apply the settings and compare the requested 200000 µs period with the
   raw reply in seconds. Continue when the application reports verified ready.
4. Select **Save TIFFs**, choose 100 samples, and click **Start Capture**.
   After the first TIFF appears, stop, check the terminal status and open
   the original image. Repeat with two samples and allow normal completion.

The installed `devices` command listed Basler's `ProducerU3V.cti` and
`ProducerGEV.cti` and found zero cameras and synchronizers. Earlier operator
evidence for commit `a3e40cdb5fbb94a8a15d5ffc0aacda40e9b1fe31` records a
Basler USB3 acA2500-60um, serial 40190752, assigned to cam0 on Line1
with the Pico disconnected. The following checks remain open for this wheel.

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

The acA2500-60um fixture for serial 40190752 exposes Line1 for triggering
and FrameStart as its only counter source. Qualify Single exposure first.
The app requires FrameStartOvertrigger events and CounterValue chunks.
The idle node scan found TimestampLatch and TimestampLatchValue. Triggered
timestamp readings and their uncertainty still require bench measurement.

For each camera and capture mode, measure trigger delay and jitter
relative to the exposure-start timestamp. Enter both in the camera profile.
Measure the largest host-relative period error over the intended run
duration and enter the qualified bound in the assigned synchronizer
profile. Check alignment across all wired cameras.
OpenCapture confirms samples using common trigger windows, the free-run
cadence when applicable, and final frame counts. The index points to
unpaired originals until confirmation. An abort, gap or overtrigger
leaves them unpaired. Allow space for a second copy during confirmation.

For Double Exposure on a capable model, verify the input-edge counter,
timestamp tick frequency, and trigger jitter. Choose distinct A-to-B
and between-pair intervals. Verify that each A and each B exposure
agrees across cameras on the host clock. Disconnect one camera input for
an edge on a controlled bench run. Check that the timing conflict stops the
sequence and that the affected TIFFs remain unpaired.

Retain the effective YAML, run report, frame index and an original image for each mode tested. The report identifies the capture source, applied SCPI transcript, camera setting readbacks, overtrigger-event support, timestamps and terminal status. Programmed timing is recorded in microseconds. Attach the measured timings to the bench record.

The calibration guide gives the wiring-file fields, counter requirements and procedure for a qualified software trigger. [Calibration guide](calibration.md)
