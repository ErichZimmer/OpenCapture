# Capture Calibration Images

Open **Utilities → Capture Calibration Images**. Position the plate by hand or with the stage's own controls. OpenCapture records the optional **Z position** and **Units** entered by the operator.

The window opens with **Live Preview** at 1 Hz and **Save TIFFs** unchecked. Select a camera to adjust its temporary **Exposure (µs)**. The camera selector changes the displayed frame. Each saved group includes all cameras assigned when the window opened.

Choose **Timed** and **Start** to acquire at the selected **Rate (Hz)**, or **On trigger** and **Start** to arm the cameras. The **Trigger** button requests a fresh trigger when the assigned synchronizer supports it. The fixture supports this button. With **Save TIFFs** unchecked, acquired frames appear in the live image. Check it to write subsequent complete groups to the project and add them to **Saved groups**. You can toggle saving during a run.

**Stop** ends acquisition and returns to the idle live view. Selecting a saved group, changing between **Timed** and **On trigger**, or choosing **Exit** also waits for acquisition to stop. Select a group and use the camera selector to review its frames. **Live Preview** returns to the current camera image. **Remove…** asks for confirmation across all cameras. The next saved group receives a new number. **Exit** restores the previous exposures and releases the capture host.

## Dataset

Each project stores its calibration dataset under `calibration/`. A group directory contains files such as `capture_00005/cam0_cal_00005.tiff` and `capture_00005/cam1_cal_00005.tiff`. The original grayscale pixels are stored as uncompressed 8-bit or 16-bit TIFFs. The browser receives a PNG rendition.

`calibration/index.sqlite3` indexes captures. Each saved row contains a JSON record with the common trigger identity, time, source, acquisition mode, Z value and units. Each frame records the stable camera ID, serial, slot, measured exposure in microseconds, and file path relative to the project. Query the dataset with

```sql
SELECT number, metadata FROM captures WHERE state = 'saved' ORDER BY number;
```

A group enters the index as saved after every participating camera’s TIFF passes a pixel readback. Interrupted writes and pending removals are recovered on the next open. The host reserves each number once.

## Physical capture host

Run the installed app with the hardware extra and use the project's
camera profiles, GPIO trigger inputs, synchronizer registration, and
output assignments. Each slot uses the adapter in its camera profile for
preview, exposure overrides and Single exposure capture. The selected
synchronizer adapter programs the camera outputs and
stays armed until Stop. Timed mode uses the selected rate, and
On trigger responds to the external input's rising edge.
Use `opencapture serve --demo` for fixture cameras.

Supply `opencapture serve --calibration-hardware wiring.json` to override
the camera input and output wiring, pulse width, or output logic level.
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
pair to enable `*TRG` for that build. [OpenSync commands](https://github.com/ErichZimmer/OpenSync/blob/main/documents/docs/src/scpi_commands/scpi_commands_pulse.rst)

With the bundled GenICam adapter, one Basler camera can use the same
**FrameStart** counter and overtrigger event support as Single exposure.
For multi-camera calibration this adapter uses **Counter1** on each
trigger input. Other adapters provide the corresponding trigger identity.
The saved group contains one frame from each camera. A skipped frame,
incomplete group, or overtrigger discards the affected group and
re-arms the cameras. [Basler counters](https://docs.baslerweb.com/counter) · [Basler data chunks](https://docs.baslerweb.com/data-chunks)

An existing capture service can supply its shared adapters through `--calibration-adapters module:factory`. The factory accepts the loaded workspace and returns the camera and calibration control objects used by the rig. To add a synchronizer vendor, import a SynchronizerAdapter implementation through Manage Adapters and select it in the assigned profile. Point other acquisition processes at the same `OPENCAPTURE_HOST_LOCK` path to share ownership. The default lock is `opencapture-acquisition.lock` in the host user's temporary directory.

The physical utility records the Save TIFFs and Z settings in effect
when it receives the complete group. For a new Z position, set the value
before triggering the next group.

Timed acquisition and acknowledged software triggers have host-side deadlines. When every camera misses such an event, the service reports the missing group and re-arms the cameras. In external-trigger mode, an upstream pulse that reaches neither a camera input nor any host-readable trigger monitor cannot be observed. Confirm the physical trigger feed during bench qualification.

## Verification

Run the Python and browser checks from the README with two fixture cameras to exercise timed capture, external-trigger events, firmware gating, frame loss and overtrigger recovery, 16-bit TIFFs, exposure restoration, grouped deletion, reopen, and stop failures. For physical qualification, verify the input counter and common edge on the wired cameras, then acquire a freehand group and a group at a stage position. Inspect each TIFF and its indexed camera, exposure and Z values. Verify stop and exposure readback before returning the bench to the experiment.
