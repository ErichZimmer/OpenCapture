# OpenCapture V3 bench qualification

Simulation covers the three image modes. Physical qualification requires the operator's camera, flashed Pico 2, illumination source and wiring. Record the wheel SHA-256, operating system and test date with the following results.

## Tested wheel

The Windows offline installation on November 29, 2026 used Python 3.12.14 and
`opencapture-0.3.0-py3-none-any.whl` with SHA-256
`220b7931ec1a77ae836a4db7846ad960fefca016b81a782e8b634e3915903a48`.
The offline verifier installed this wheel with the hardware extra and
copied the same bytes to `.venv/verified-wheel/` in the implementation
worktree.

The clean-install check used the following commands on Windows from the
implementation worktree, with an isolated temporary Windows profile.
Use a fresh PowerShell session to recreate the temporary environment.
The simulation output under `.venv/verified-wheel/four-camera` is retained.

```powershell
$bootstrap = Join-Path $PWD '.venv\python.exe'
$check = Join-Path $PWD '.venv\w-1irrFa'
New-Item -ItemType Directory -Force $check | Out-Null
$env:USERPROFILE = $check
$envDir = Join-Path $check 'e'
$py = Join-Path $envDir 'Scripts\python.exe'
$cli = Join-Path $envDir 'Scripts\opencapture.exe'
$wheel = Join-Path $PWD '.venv\verified-wheel\opencapture-0.3.0-py3-none-any.whl'
$wheelhouse = Join-Path $PWD '.venv\wheelhouse'
$env:OPENCAPTURE_PROFILE_ROOT = Join-Path $check 'profiles'
$env:OPENCAPTURE_HOST_LOCK = Join-Path $check 'host.lock'
$outputDir = Join-Path $PWD '.venv\verified-wheel\four-camera'
$plan = Join-Path $outputDir 'run_f3a9ee1082de485580fdc0fc8961adbd\experiment.yaml'
Set-Location $check
& $bootstrap -I -B -m venv $envDir
& $py -I -B -m pip --isolated --disable-pip-version-check --no-cache-dir install --no-index --find-links $wheelhouse "${wheel}[hardware]"
& $py -I -B -m opencapture.assets
& $cli devices
& $cli validate $plan --projects $outputDir
& $cli run $plan --simulate --projects $outputDir
& $py -I -B -m opencapture serve --demo --projects (Join-Path $check 'demo') --port 5107
```

The installed CLI saved 2 single-exposure TIFFs, 16 A/B TIFFs and 2
autocorrelation TIFFs. The four-camera replay above used run ID
`d3b294b8-d475-4918-a798-6092a1e9a30c` and saved the dataset under
`.venv/verified-wheel/four-camera/run_fdba8eace85e478ba1d156162f42985f`.
Each camera saved A and B for both samples. Every TIFF matched the
source TIFF byte for byte. Its pixels, container depth and ImageDescription
matched the expected camera, sample, acquisition order and frame index.
The check covered Mono8, Mono10, Mono12 and Mono16. The 16-bit image
`images/cam3/pair_000002_b.tif` contained `[[3, 2], [4, 65535]]`.

Using the installed Flask test client, the project opened an indexed
original TIFF. The CLI replayed its effective YAML in a distinct run
and produced identical TIFFs and frame index. Seven installed tests
covered this workflow, assignment persistence, calibration groups,
Sharpness feedback and cadence, and slow discovery. A Devices retry
displayed the completed scan. Saving a new Basler assignment to cam0
also recovered from its own scan timeout. A stalled standalone
`devices` command exited with code 2 after 6.969 seconds including
process startup. The next owner immediately acquired the host lock.

After a software START, a fixture delivered a buffered exposure from
before an IDLE reply and subsequent RUNNING reply. Its original stayed
unpaired. A genuine short software run between polls retained its sample.
At 100 ppm, a programmed 100000 µs gap admitted 99990 µs of recovery.
Both A-to-B and B-to-next-A fixtures rejected recovery above that limit.

With DOM doubles and requests routed to installed Flask endpoints, the
packaged Sharpness module recovered from both an undelivered Start and a
lost busy reply. It displayed the active cam0 PNG, sent Stop to that run
and closed after confirmation. Replaying the missing request returned
its recorded abort.

The Windows fixture suite ran 389 tests in two parallel groups. There
were 378 passes and 11 skips. The 147 acquisition tests took 340.284
seconds. The other 242 tests took 285.621 seconds.

All 94 packaged application files matched the worktree. The installed
asset verifier checked 21 vendor files and nine starter files.
The hardware and demo servers each announced `http://127.0.0.1:5107`.
Windows denied the loopback GET with error 10013. Playwright was
unavailable for the browser suites and Ruff was unavailable for the
format and lint checks. The table below lists each physical bench check.

## Earlier wheel evidence

The wheel reviewed at `f9d83798b719d26a96c6e06309d6455bd19b61aa`
had SHA-256
`659ba1da8d7fe11786db248d800457933d056d19ef4857b8f72606ee0468193c`.
Its suite ran 385 tests with 11 skips. Its four-camera replay was run
`c2655835-ed07-4c39-a192-77045950058f` in
`.venv/verified-wheel/four-camera/run_e6475cd9fe0e44e8ae18de28991ebfdd`.

The following results apply to the wheel for source
`9eab8c70952dfec6baee3eb08cb07b9d1f0d1386`, with wheel SHA-256
`69e7f6cbc1980f9afbb63ee1971da0d4e50d588a875890461a8edadcc6822b0d`.

All 379 discovered fixture tests completed in five groups on Windows.
There were 368 passes and 11 skips. The sequential invocation reached
the ten-minute limit before its final summary.

All 94 packaged application files matched the worktree byte for byte.
The installed asset verifier checked 21 vendor files and nine starter
files. The model-based Basler fixture armed and released a single exposure.
The installed count-fault fixture delivered three frames for a two-frame
plan. Both policies indexed the extra TIFF as unpaired and recorded
failure. Stop sent one STOP command. Continue sent zero. A separate
fixture supplied the invalid exposure role `single`, and the controller
preserved those images as unpaired.

The installed Flask test client opened an indexed original TIFF, and the
installed CLI replayed the effective YAML from that same run. The index
and TIFF bytes matched. Seven installed workflow tests passed, covering
this replay, a lost Sharpness busy reply, Sharpness feedback and stop,
four-camera CLI capture in all three modes, saved assignment persistence,
calibration groups and idle Apply recovery after a stalled discovery.

Idle Apply allows five seconds for connection and sixty seconds for
settings and close. On timeout, **Retry cleanup** checks the outstanding
operation. In the blocked discovery fixture, a competing capture received
HTTP 409 until the late serial session closed. The Pico received only the
identity and version queries. A blocked period query returned its partial
transcript and cleanup closed the session. After a lost busy reply,
the Sharpness control fixture sent Stop and Close to the active UUID.
The two-tab Playwright regression exercises this case at the browser.

The hardware timing fixtures accepted 499900 and 500100 camera ticks
for a nominal 500000 µs A/B interval at 1 MHz with both clock bounds
set to 100 ppm. Arming rejected overlapping A/B and between-pair ranges.
For a programmed 500000 µs autocorrelation separation, an IDLE
observation 500030 µs after the nominal first trigger left the originals
unpaired under a 100 ppm OpenSync bound. A blank
bound prevented hardware admission. The POSIX regression for an open
that fails or stalls after mkdir awaits a native POSIX run.

Hardware fixtures retained the raw identity and partial command-version
reply after a failed handshake. Stop during blocked discovery finalized
the run and kept the host reserved until the late serial session closed.
A removed camera with a completed grab still supplied its original pixels.
A line-counter fixture distinguished a late transfer from a rejected edge
at cutoff. A variable-rate camera clock fixture covered both extremes of
the qualified 100 ppm range between timestamp latches.

Acquisition regressions exercised two distinct images in the timing window
for sample 2, a competing exposure recovered when a stalled timestamp latch
resumed, and an unrelated exposure during a delayed START write. The CSV
rows and TIFF descriptions kept ambiguous images unpaired. A pre-IDLE
exposure during the START acknowledgement remained eligible for a genuine
short run. After an early IDLE on a 100,000-sample plan, the controller saved
the late accepted frame and bounded unsolicited input under writer pressure.
Controlled stop retained four originals through a timestamp failure. A
FrameStart empty poll spanning the transfer deadline completed successfully.
A failed run-directory handoff produced a failure report before device
access. When writer exit also needed a retry, cleanup published the report
and released the host. The report preserved both errors.

The demo server and the hardware workspace both announced
`http://127.0.0.1:5107`. After closing the demo, the hardware launch used
`& $py -I -B -m opencapture serve --projects (Join-Path $check 'idle') --port 5107`.
Windows denied the
loopback client connection with error 10013. The five Playwright project
and calibration regressions and the installed two-tab scenario could not
load the Playwright module. Ruff was unavailable for the repository format
and lint commands. The latest physical and browser evidence supplied by
the coordinator applies to earlier wheels.

## Physical qualification

For the shortest bench run, launch the installed app with `serve --port
5107` and open a capture project on the host.

1. Unplug the Pico. Refresh **Assign Cameras**, select the Basler by
   serial, and save its camera profile, wired trigger input and slot.
   Enter the measured trigger delay, jitter and camera clock rate bound
   in the assigned profile for timestamp alignment in all three modes.
2. Connect the Pico. Refresh **Assign Synchronizers**, check the raw
   identity, enter the qualified **OpenSync to host period tolerance
   (ppm)**, and save the synchronizer, illumination and output assignments.
3. Choose **Single exposure**, software start, 5 Hz and a supported exposure.
   Apply the settings and compare the requested 200000 µs period with the
   raw reply in seconds. Continue when the application reports verified ready.
4. Select **Save TIFFs**, choose 100 samples, and click **Start Capture**.
   After the first TIFF appears, stop, check the terminal status and open
   the original image. Repeat with two samples and allow normal completion.

The clean-installed `devices` command listed `ProducerU3V.cti` and
`ProducerGEV.cti` in the Basler pylon x64 runtime. It returned empty
camera and synchronizer lists.

Operator evidence for the previous wheel at
`85733ce9473bddcd80217baea2282eb9a1fe787b` records a Basler USB3
acA2500-60um, serial 40190752, assigned to cam0 and reloaded with the
Pico disconnected. The following checks require the operator's bench
for this wheel.

| Physical check | Procedure and evidence to retain | Current evidence |
| --- | --- | --- |
| Basler discovery | Unplug the Pico. Open **Devices → Assign Cameras → Refresh**. Record the model, serial, pylon version, CTI path and transport. Select the profile and a slot from cam0 through cam7, save, then reopen the assignment. | Awaiting bench |
| OpenSync identification | Connect the Pico. Use **Devices → Assign Synchronizers → Refresh**. Record its port and complete `*IDN?` reply. Register it and save. Reconnect on another port and refresh. Check that the same serial remains selected and the rig stays idle. | Awaiting bench |
| Wiring and capabilities | Set **Profiles → Camera Profiles → Trigger input** to the wired camera input number (0–7) and save the assignment. Record each camera input and edge, its wired OpenSync output, the illumination outputs, and the supported signal voltage. The built-in acquisition mapping uses LVTTL and a 1 µs camera trigger pulse. Verify these against the connected devices. Confirm unpacked monochrome pixels, FrameStart triggering and FrameTriggerWait readiness. Record the available Counter1 sources, readable chunks and overtrigger-event support. For Double Exposure, also record the input-edge counter, device timestamp frequency and measured trigger jitter. | Awaiting bench |
| Apply while idle | Assign the camera, synchronizer, outputs and laser profile. Select free run, 5 Hz, two samples, and an exposure supported by the camera. Click **Apply to OpenSync**. Retain the firmware and command versions, clock burst count, output buffers, queried settings and raw replies. At 5 Hz the requested period is 200000 µs and the expected `:PULS0:PER?` reply in seconds is 0.2. Check the actual comparison and final idle status. For externally triggered timing, measure from the external trigger to the camera's selected edge. The requested delay must accommodate both the flashlamp lead and the falling-edge pulse width when applicable. | Awaiting bench |
| Browser stop and image | Select **Single exposure**, **Save TIFFs** and 100 samples. Click **Start Capture**, wait for the first indexed frame, and choose **Stop Capture**. Record the terminal device status, abort source, counts and run folder. Open **Open saved TIFF**, download the original, and compare its pixels and ImageDescription to its CSV row. | Awaiting bench |
| Software completion | Select two samples. Verify success, final IDLE and exact counts on each camera. Reopen the project and locate the run under **images**. | Awaiting bench |
| Physical Run/Stop | Select **Physical button**. Click **Start Capture**, wait for **Armed**, then press the device Run button within the start deadline. Press its Stop button during a longer run. Inspect the reported transition and saved partial images. | Awaiting bench |
| Stop with lost status | During a controlled short run, interrupt the Pico connection. Verify that the Basler stops accepting exposures and that previously accepted TIFFs drain. Reconnect the same Pico, confirm stop and camera settings restoration, then verify that a second capture can acquire the host. | Awaiting bench |
| Frame count fault | On a finite run with a reproducible extra camera edge, record the STOP command and terminal status under the default policy. Repeat with **Continue after frame count faults** selected. Inspect both run reports and open the unpaired TIFFs. | Awaiting bench |
| Single exposure timing | Measure one camera edge and one illumination pulse per sample, with illumination inside the open shutter. Record the traces and TIFF count. | Awaiting bench |
| Double Exposure timing | Set an interframe time that allows camera recovery. Measure distinct A and B triggers and lighting pulses. Check two indexed, correctly ordered TIFFs per camera per pair. | Awaiting bench |
| Autocorrelation timing | Choose a separation shorter than the exposure, allowing time for both pulses. Measure both lighting pulses inside one shutter interval and check one indexed TIFF per camera per sample. | Awaiting bench |
| Sharpness | Open **Utilities → Sharpness**, select the assigned camera, and verify the indicated illumination. Adjust focus while watching the preview and gradient score. Close, confirm stop, then start a fresh experiment. | Awaiting bench |
| Calibration | Use the measured wiring with `--calibration-hardware`. Exercise timed and triggered capture, inspect a saved group and confirm stop and exposure restoration on exit. | Awaiting bench |

The acA2500-60um fixture for serial 40190752 exposes Line1 for triggering
and FrameStart as its only counter source. Qualify Single exposure first.
Its earlier Line1 assignment established persistence. Verify the 1 µs
trigger pulse on the wired input, including its electrical response,
logic levels and ground. Record the GPIO input configuration if using
Line3 or Line4.
The app requires FrameStartOvertrigger events and CounterValue chunks.
The idle node scan found TimestampLatch and TimestampLatchValue. Triggered
timestamp readings and their uncertainty still require bench measurement.

For each camera and capture mode, measure trigger delay and jitter
relative to the exposure-start timestamp. Enter both in the camera profile.
Qualify the camera timestamp rate against the host throughout acquisition,
including rate variation between latches. Enter the maximum deviation
from nominal in **Camera clock rate bound (ppm)**.
Measure the largest host-relative period error over the intended run
duration and enter the qualified bound in the assigned synchronizer
profile. Check alignment across all wired cameras.
OpenCapture confirms samples using common trigger windows, the free-run
cadence when applicable, and final frame counts. The index points to
unpaired originals until confirmation. Inspect the confirmed samples and
any unresolved exposures after a stop. Allow space for a second copy during
confirmation.

For Double Exposure on a capable model, verify the input-edge counter,
timestamp tick frequency, and trigger jitter. Choose distinct A-to-B
and between-pair intervals. Verify that each A and each B exposure
agrees across cameras on the host clock. Disconnect one camera input for
an edge on a controlled bench run. Check that the timing conflict stops the
sequence and that the affected TIFFs remain unpaired.

Retain the effective YAML, run report, frame index and an original image for each mode tested. The report identifies the capture source, applied SCPI transcript, camera setting readbacks, overtrigger-event support, timestamps and terminal status. Programmed timing is recorded in microseconds. Attach the measured timings to the bench record.

The calibration guide gives the wiring-file fields, counter requirements and procedure for a qualified software trigger. [Calibration guide](calibration.md)
