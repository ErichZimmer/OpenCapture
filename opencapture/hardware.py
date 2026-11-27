"""Build a shared physical camera/trigger rig from the capture host's wiring."""

import json
import math
import re
from pathlib import Path

from .basler_adapter import BaslerAdapter
from .capture_rig import BaslerOpenSyncRig
from .opensync_adapter import OpenSyncAdapter


def load_wiring(path):
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or not isinstance(config.get("syncIdentity"), str) or not config["syncIdentity"].strip():
        raise ValueError("Set syncIdentity to the complete *IDN? response of the wired OpenSync.")
    width = config.get("pulseWidthUs")
    if type(width) not in (int, float) or not .05 <= width <= 100000 or not math.isfinite(width):
        raise ValueError("Set pulseWidthUs to a supported camera trigger width from 0.05 to 100000 µs.")
    if config.get("outputLevel") not in ("LVTTL", "TTL"):
        raise ValueError("Set outputLevel to the logic level supported by the wired camera inputs.")
    for key in ("maxFrameSkewUs", "clockDriftPpm"):
        value = config.get(key)
        if type(value) not in (float, int) or not 0 < value <= 100000:
            raise ValueError(f"Set {key} to the qualified timing bound for this capture host.")
    cameras = config.get("cameras")
    if not isinstance(cameras, dict) or not cameras:
        raise ValueError("Declare camera wiring by Basler serial number.")
    for serial, wires in cameras.items():
        if (not serial or not isinstance(wires, dict) or type(wires.get("output")) is not int
                or not 1 <= wires["output"] <= 8 or not isinstance(wires.get("input"), str)
                or not re.fullmatch(r"Line\d+", wires["input"])):
            raise ValueError(f"Set an input line and OpenSync output 1 through 8 for camera {serial}.")
        for key in ("timestampHz", "triggerDelayUs", "triggerJitterUs"):
            value = wires.get(key)
            if type(value) not in (int, float) or not 0 <= value <= 1e12 or (key == "timestampHz" and value == 0):
                raise ValueError(f"Set the measured {key} for camera {serial}.")
    builds = config.get("softwareTriggerBuilds", [])
    if not isinstance(builds, list) or any(not isinstance(pair, list) or len(pair) != 2
                                           or not all(isinstance(item, str) and item for item in pair)
                                           for pair in builds):
        raise ValueError("Each softwareTriggerBuilds entry must contain firmware and command versions.")
    return config


def hardware_rig_factory(path, registry=None):
    wiring = load_wiring(path)
    camera_adapter = BaslerAdapter if registry is None else registry.load("genicam").camera_adapter
    synchronizer_adapter = OpenSyncAdapter if registry is None else registry.load("opensync").synchronizer_adapter
    try:
        from pypylon import pylon
        from serial import Serial
    except ImportError as error:
        raise ValueError("Install OpenCapture's hardware extra with pypylon and pyserial for a physical rig.") from error

    def create_rig(workspace):
        cameras = camera_adapter(wiring, pylon)
        sync = synchronizer_adapter(wiring, workspace["opensync"], Serial)
        return BaslerOpenSyncRig(workspace, cameras, sync)
    return create_rig
