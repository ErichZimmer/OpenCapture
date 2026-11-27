# Capture Calibration Images

Open **Utilities → Capture Calibration Images**. Position the plate by hand or with the stage's own controls. OpenCapture records the optional **Z position** and **Units** entered by the operator.

The window opens with **Live Preview** at 1 Hz and **Save TIFFs** unchecked. Select a camera to adjust its temporary **Exposure (µs)**. The camera selector changes the displayed frame. Each saved group includes all cameras assigned when the window opened.

Choose **Timed** and **Start** to acquire at the selected **Rate (Hz)**, or **On trigger** and **Start** to arm the cameras. The **Trigger** button requests a fresh trigger from a supported OpenSync build. The fixture supports this button. With **Save TIFFs** unchecked, acquired frames appear in the live image. Check it to write subsequent complete groups to the project and add them to **Saved groups**. You can toggle saving during a run. The setting applies at trigger time.

**Stop** ends acquisition and returns to the idle live view. Selecting a saved group, changing between **Timed** and **On trigger**, or choosing **Exit** also waits for acquisition to stop. Select a group and use the camera selector to review its frames. **Live Preview** returns to the current camera image. **Remove…** asks for confirmation across all cameras. The next saved group receives a new number. **Exit** restores the previous exposures and releases the capture host.

## Dataset

Each project stores its calibration dataset under `calibration/`. A group directory contains files such as `capture_00005/cam0_cal_00005.tiff` and `capture_00005/cam1_cal_00005.tiff`. The original grayscale pixels are stored as uncompressed 8-bit or 16-bit TIFFs. The browser receives a PNG rendition.

`calibration/index.sqlite3` indexes captures. Each saved row contains a JSON record with the common trigger identity, time, source, acquisition mode, Z value and units. Each frame records the stable camera ID, serial, slot, measured exposure in microseconds, and file path relative to the project. Query the dataset with

```sql
SELECT number, metadata FROM captures WHERE state = 'saved' ORDER BY number;
```

A group enters the index as saved after every participating camera’s TIFF passes a pixel readback. Interrupted writes and pending removals are recovered on the next open. The host reserves each number once.

## Physical capture host

The default launch uses fixture cameras. For a real bench, install the hardware extra with `python -m pip install ".[hardware]"` and provide the host's wiring to `python -m opencapture --calibration-hardware wiring.json --port 5107`. The following example shows the file structure. Substitute the measured trigger width, input logic level, actual camera serials, connections, and the complete response from `*IDN?`.

```json
{
  "syncIdentity": "manufacturer,OpenSync,device-serial,firmware",
  "pulseWidthUs": 10,
  "outputLevel": "LVTTL",
  "maxFrameSkewUs": 1000,
  "clockDriftPpm": 100,
  "cameras": {
    "40192001": {"input": "Line1", "output": 5, "timestampHz": 1000000000, "triggerDelayUs": 0, "triggerJitterUs": 5},
    "40192002": {"input": "Line1", "output": 6, "timestampHz": 1000000000, "triggerDelayUs": 0, "triggerJitterUs": 5}
  },
  "softwareTriggerBuilds": []
}
```

The active project supplies camera serials and aliases, the registered synchronizer’s serial port, and its output assignments. Assign each wired output a participating camera function in **Devices → Assign Synchronizers…**. Multiple cameras can share one output if the bench wiring fans it out. OpenSync programs a camera-only sequence, verifies output enables, and uses the physical input’s rising edge in **On trigger** mode. The adapter checks the device identity, firmware version, and command version. A bench-qualified `[firmwareVersion, commandVersion]` entry in `softwareTriggerBuilds` enables `*TRG` for that connected build. The upstream command table currently lists the start and stop commands. [OpenSync firmware command table](https://github.com/ErichZimmer/OpenSync/blob/main/firmware/opensync/src/serial/scpi-def.c) · [OpenSync pulse and external trigger reference](https://github.com/ErichZimmer/OpenSync/blob/main/documents/docs/src/scpi_commands/scpi_commands_pulse.rst)

The Basler adapter targets a pypylon camera with unpacked monochrome pixels, timed exposure, an active **Counter1** counting rising edges on the configured input, and readable per-frame **CounterValue** chunks. Configure the counter start source on the bench for the camera model. At arming, the host takes a counter baseline while OpenSync is quiet. The verified edge number must agree across all cameras. A missed edge, incomplete group or overtrigger discards that group, stops and drains the cameras, then establishes fresh baselines before accepting another group. [Basler counter reference](https://docs.baslerweb.com/counter) · [Basler data chunks](https://docs.baslerweb.com/data-chunks)

An existing capture service can supply its shared adapters through `--calibration-adapters module:factory`. The factory accepts the loaded workspace and returns a Basler adapter and an OpenSync adapter implementing the same operations as the built-in adapters. Point other acquisition processes at the same `OPENCAPTURE_HOST_LOCK` path to share ownership. The default lock is `opencapture-acquisition.lock` in the host user's temporary directory.

The built-in adapter also checks the camera exposure-start timestamp against a common host clock. Set each camera’s timestamp frequency, measured trigger-to-exposure delay and its uncertainty, and qualify the clock drift and maximum frame skew for the bench. Host timestamp latches bracket transport delay. OpenSync separates camera edges by at least twice the qualified skew. Frames from different physical pulses can therefore be rejected even if their camera-local counters happen to match. A Z edit that overlaps the trigger-time uncertainty is reported and the group is discarded. [Basler timestamp latch](https://docs.baslerweb.com/timestamp)

Timed acquisition and acknowledged software triggers have host-side deadlines. When every camera misses such an event, the service reports the missing group and re-arms the cameras. In external-trigger mode, an upstream pulse that reaches neither a camera input nor any host-readable trigger monitor cannot be observed. Confirm the physical trigger feed during bench qualification.

## Verification

Run the Python and browser checks from the README with two fixture cameras to exercise timed capture, external-trigger events, firmware gating, frame loss and overtrigger recovery, 16-bit TIFFs, exposure restoration, grouped deletion, reopen, and stop failures. For physical qualification, verify the input counter and common edge on the wired cameras, then acquire a freehand group and a group at a stage position. Inspect each TIFF and its indexed camera, exposure and Z values. Verify stop and exposure readback before returning the bench to the experiment.
