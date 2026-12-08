# Capture Calibration Images

Open **Acquisition → Calibration Images**. Above the image, **Preview**
is a heading on the left. On the right are **Hardware** (or **Fixture
cameras**), the camera selector and **Software Trigger**. If the project
has saved groups, the window opens in review on the most recent one.
Review shows the capture number and, for saved frames, the TIFF filename.
The selector lists the group's cameras and all currently assigned slots.
Choosing an assigned slot missing from the group leaves review and shows
the empty Preview prompt. You can review an unassigned slot's saved
frame, but Software Trigger is disabled for that slot.

While idle, select an assigned camera and click **Software Trigger**
for one fresh frame, even when reviewing a saved or unsaved group.
Success replaces the image, deselects the group and shows **Preview**.
Failure leaves the image and selection in place. If the dialog reports
**Stop required**, click **Stop** before retrying.

Only the displayed software frame is kept. Selecting a group replaces
it. Switching cameras in Preview clears it, even if you switch back.
Click **Software Trigger** again for a new frame. Opening the window,
switching cameras and changing the rate cause no exposure.

The camera closes after each request. Software Trigger uses no OpenSync
signal, group number, TIFF or history entry, regardless of **Retain in
RAM**. During acquisition, Preview shows incoming groups and Software
Trigger is disabled. **Stop** returns to the idle prompt.

To change **Exposure (µs)**, open the camera's
`devices/camN.json` in the project tree and save **Camera Parameters**.
Preview and capture both use each camera's saved exposure in positive
whole µs. The [camera profile limits](experiment-yaml.md) are inclusive.
A blank maximum imposes no software ceiling, including in demo mode.
Timed acquisition must allow every camera to finish exposure and
recovery before the next trigger. For example, 0.05 Hz leaves 20 s
between triggers for a 10 s exposure if the equipment permits that rate.

Leave **Z position** blank for freehand capture, or enter a number and
select **Units**. Zero, negative and fractional positions are valid.

Choose **Timed** and **Start** to acquire at the selected **Rate (Hz)**,
or **On trigger** and **Start** to arm the cameras. **Trigger** requests a
fresh trigger when the assigned synchronizer supports it. Each complete
group includes all participating cameras.

In **Profiles → Synchronizer Profiles**, set the minimum and maximum
**Trigger rate limits** in Hz. Each blank bound is unspecified. Both
endpoints are inclusive. The Internal Trigger limits apply to Timed
calibration and PIV Free Run. PIV Triggered shows the External Trigger
limits for the incoming signal regardless of the selected start button.
OpenCapture does not measure the incoming rate. Camera, laser, pulse
timing and adapter constraints can further restrict usable rates.

**Retain in RAM** is on by default. Uncheck it during acquisition to
preview new groups without keeping them. Watch memory use on long runs.
**Stop** drains acquisition and keeps unsaved groups for review. Selecting
a group or changing timing also stops acquisition. Use the camera selector
to inspect each frame. **Remove…** discards one unsaved group across all
cameras. **Clear…** discards all unsaved groups.

After stopping, choose **Save** and confirm to replace the project's
current set with all remaining unsaved groups. While a confirmation or
error dialog is open, the browser keeps the session active. Canceling
Save leaves the TIFFs unchanged and the groups in RAM. **Exit** discards
unsaved groups, restores temporary exposures and releases the capture
host. Closing the browser or losing the session can also discard unsaved
images.

## Dataset

Save numbers the retained groups from 1 in capture order. Review numbers
are temporary. Each camera shares its group's number. For example,
`calibration/cam0_cal_00005.tiff` has no Z position.
`calibration/cam1_cal_00006_z-1.5mm.tiff` records a position of −1.5 mm.
The files contain uncompressed 8-bit or 16-bit grayscale pixels.
The browser displays a PNG rendition.

Save writes a temporary set in the project and reads back every TIFF
before publishing it. The first save fills `calibration/`. Each
replacement moves the entire previous folder unchanged to
`calibration_history/calibration_0/`, then `calibration_1/`, and so on.
History is never automatically deleted. If publication fails, OpenCapture
restores the old folder and keeps the unsaved groups available for retry.
Crash and power-loss recovery are outside this workflow.

The utility reads the current groups from TIFF filenames alone. Slot,
group number and optional Z and units survive a restart. Exposure and
device details are available during RAM review only. Saved groups are
read-only. With hardware disconnected, dismiss the acquisition error to
review saved groups. If another window replaces the set, requesting a
frame refreshes the list before displaying the replacement. The utility
checks the folder identity and TIFF filename without writing an index.

You can also open current and archived TIFFs directly in the project
tree. Older datasets remain browsable there without migration.

## Physical capture host

Register each vendor CTI with `opencapture install-cti` and use the project's
camera profiles, GPIO trigger inputs, synchronizer registration, and
output assignments. Each slot uses the adapter in its camera profile for
preview and Single exposure capture. Both use the slot's saved
**Exposure (µs)**, **Bit Depth**, **Gain (dB)**, optional 2×2
**Sensor Binning** and **Region of interest**. Edit these together in
Camera Parameters. ROI coordinates refer to the binned output. See the
[camera settings](experiment-yaml.md) for the coordinate convention.
The selected
synchronizer adapter programs the camera outputs and
stays armed until Stop. Timed mode uses the selected rate, and
On trigger requires **External trigger** in the synchronizer profile and
responds to the external input's rising edge. Timed calibration works
with either or both external input capabilities unchecked.
Use `opencapture serve --demo` for fixture cameras.

Supply `opencapture serve --calibration-hardware wiring.json` to override
the camera input and output wiring or output logic level. Without that
file, calibration uses each output's mode from **Assign Synchronizer**.
Calibration disables gating for its camera-only trigger sequence. Each assigned
camera profile sets its **Trigger TTL width (µs)**. If it is blank,
calibration uses the wiring file's `pulseWidthUs`, or 1 µs without
a file. Cameras sharing one output must use the same effective width.
Software Trigger does not use this setting.
The camera keys can be discovery device IDs or unique serial numbers.
Use the device IDs when two vendors report the same serial. The file can
also enable the on-screen Trigger action for a verified firmware build.

```json
{
  "syncIdentity": "manufacturer,OpenSync,device-serial,firmware",
  "pulseWidthUs": 10,
  "outputLevel": "LVTTL",
  "cameras": {
    "40192001": {"input": "Line1", "output": 5},
    "40192002": {"input": "Line1", "output": 6}
  },
  "softwareTriggerBuilds": []
}
```

Assign each wired output a participating camera function in
**Devices → Assign Synchronizers**. A wiring override can describe
several cameras on a physically shared output. Set
`softwareTriggerBuilds` to a verified `[firmwareVersion, commandVersion]`
pair to enable synchronized **Trigger** (`*TRG`) for that build.
**Software Trigger** needs no firmware qualification. [OpenSync commands](https://github.com/ErichZimmer/OpenSync/blob/main/documents/docs/src/scpi_commands/scpi_commands_pulse.rst)

The GenICam adapter issues a camera-only software trigger for Preview.
For a single-camera group it can use delivered frame order. Multi-camera
calibration requires each stream to identify the common input edge. The
GenICam adapter uses Counter1 on the wired input and a counter-value
chunk for that purpose. Other adapters supply their own trigger identity.
The saved group contains one frame from each camera. A skipped frame,
incomplete group, or overtrigger discards the affected group and
re-arms the cameras. [Basler counters](https://docs.baslerweb.com/counter) · [Basler data chunks](https://docs.baslerweb.com/data-chunks)

An existing capture service can supply its shared adapters through `--calibration-adapters module:factory`. The factory accepts the loaded workspace and returns the camera and calibration control objects used by the rig. To add a synchronizer vendor, import a SynchronizerAdapter implementation through Manage Adapters and select it in the assigned profile. Point other acquisition processes at the same `OPENCAPTURE_HOST_LOCK` path to share ownership. The default lock is `opencapture-acquisition.lock` in the host user's temporary directory.

The physical utility uses the Retain in RAM and Z settings in effect
when it receives the complete group. For a new Z position, set the value
before triggering the next group.

Timed acquisition and acknowledged synchronized triggers have host-side deadlines. When every camera misses such an event, the service reports the missing group and re-arms the cameras. In external-trigger mode, an upstream pulse that reaches neither a camera input nor any host-readable trigger monitor cannot be observed. Confirm the physical trigger feed during bench qualification.

## Verification

Run the Python and browser checks from the README with fixture cameras.
Check grouped removal, numbering, optional positions, TIFF readback,
archive order, failed saves and reopening with disconnected cameras.
Fixture tests also cover trigger loss, stop failures and restoration of
temporary exposures. Physical synchronized capture requires a separate
bench test with trigger wiring.
