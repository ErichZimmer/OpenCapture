"""Validation at the JSON API and project-file boundaries."""

import re
from sys import float_info


class ProjectError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


SETTINGS = {
    "name": 120,
    "projectType": 30,
    "imageLayout": 40,
    "timeZone": 80,
    "experimentId": 120,
    "operator": 160,
    "notes": 16000,
}

ACQUISITION_DEFAULTS = {
    "exposureUs": 300,
    "interframeUs": 60,
    "pulseEnergyPercent": 25,
    "sampleCount": 100,
    "triggerMode": "free",
    "repetitionFrequencyHz": None,
    "triggerSkips": None,
    "triggerDelayUs": None,
    "warmUpTriggers": None,
    "mode": "double_exposure_ab",
    "saveTiffs": True,
    "sendLive": False,
}

CATALOGS = (
    "devices", "profiles", "laserProfiles", "cameraDevices", "cameraProfiles",
    "outputFunctions", "triggerFunctions", "gateFunctions",
)

# Bound the number of input controls a catalog can ask the prototype to render.
MAX_PROFILE_CHANNELS = 256


def object_fields(value, allowed, required=()):
    if not isinstance(value, dict):
        raise ProjectError("Expected a JSON object.")
    if set(value) - set(allowed):
        raise ProjectError("The request contains an unsupported field.")
    if set(required) - set(value):
        raise ProjectError("The request is missing a required field.")
    return value


def settings_changes(value):
    object_fields(value, SETTINGS)
    changes = {}
    for key, text in value.items():
        if not isinstance(text, str) or len(text) > SETTINGS[key]:
            raise ProjectError(f"Invalid value for {key}.")
        try:
            text.encode("utf-8")
        except UnicodeError as exc:
            raise ProjectError(f"Invalid text encoding for {key}.") from exc
        if key == "notes":
            changes[key] = text
        else:
            changes[key] = text.strip()

    if "name" in changes and not changes["name"]:
        raise ProjectError("Enter a project name.")
    if "projectType" in changes and changes["projectType"] not in ("Planar", "Stereo"):
        raise ProjectError("Choose a supported project type.")
    if "imageLayout" in changes and changes["imageLayout"] not in ("Single folder", "Per camera"):
        raise ProjectError("Choose a supported image layout.")
    if "timeZone" in changes and not changes["timeZone"]:
        raise ProjectError("Enter a time zone.")
    return changes


def acquisition_settings(value):
    object_fields(value, ACQUISITION_DEFAULTS, ACQUISITION_DEFAULTS)
    if value["mode"] not in ("single_exposure", "double_exposure_ab", "autocorrelation"):
        raise ProjectError("Choose a supported acquisition mode.")
    if value["triggerMode"] not in ("free", "triggered"):
        raise ProjectError("Choose Free Run or Triggered.")

    # Browser number inputs can represent integers exactly up to this limit.
    max_count = 2**53 - 1
    for key, label, minimum, maximum, optional in (
        ("exposureUs", "Exposure (µs)", 1, 1_000_000, False),
        ("interframeUs", "Interframe time (µs)", 1, 1_000_000, value["mode"] == "single_exposure"),
        ("pulseEnergyPercent", "Pulse energy (%)", 0, 100, False),
        ("sampleCount", "Sample count", 1, 1_000_000, False),
        ("triggerSkips", "Trigger skips", 0, max_count, True),
        ("warmUpTriggers", "Warm-up triggers", 0, max_count, True),
    ):
        number = value[key]
        if optional and number is None:
            continue
        if type(number) is not int or not minimum <= number <= maximum:
            raise ProjectError(f"{label} must be a whole number from {minimum:,} to {maximum:,}.")

    for key, label, minimum in (
        ("repetitionFrequencyHz", "Rep. frequency (Hz)", 0.001),
        ("triggerDelayUs", "Trigger delay (µs)", 0),
    ):
        number = value[key]
        if number is not None and (type(number) not in (int, float) or not minimum <= number <= float_info.max):
            raise ProjectError(f"{label} must be blank or a finite number of at least {minimum:g}.")

    for key, label in (("saveTiffs", "Save TIFFs"), ("sendLive", "Send live")):
        if type(value[key]) is not bool:
            raise ProjectError(f"{label} must be checked or unchecked.")
    return value


def catalog_index(definitions):
    if (
        not isinstance(definitions, dict)
        or type(definitions.get("schemaVersion")) is not int
        or definitions["schemaVersion"] != 1
    ):
        raise ProjectError("Unsupported device catalog schema.", 409)

    ids = {}
    for category in CATALOGS:
        records = definitions.get(category)
        if not isinstance(records, list):
            raise ProjectError(f"Missing {category} in the device catalog.", 409)

        values = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("name"), str):
                raise ProjectError(f"Invalid {category} record in the device catalog.", 409)

            identifier = record.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in values:
                raise ProjectError(f"Invalid or duplicate {category} ID in the device catalog.", 409)
            values[identifier] = record
        ids[category] = values

    for profile in definitions["profiles"]:
        counts = [profile.get(key) for key in ("outputChannels", "triggerChannels", "gateChannels")]
        if any(type(count) is not int or count < 0 for count in counts) or counts[0] == 0:
            raise ProjectError("Invalid synchronizer profile channel counts in the device catalog.", 409)
        if any(count > MAX_PROFILE_CHANNELS for count in counts):
            raise ProjectError(f"The prototype editor supports up to {MAX_PROFILE_CHANNELS} channels per kind.", 409)

    for profile in definitions["laserProfiles"]:
        if profile.get("kind") not in ("flashlamp", "diode"):
            raise ProjectError("Unknown laser profile type in the device catalog.", 409)
        if profile["kind"] == "flashlamp":
            oscillators = profile.get("oscillators")
            if (
                not isinstance(oscillators, list) or not oscillators
                or not all(isinstance(item, dict) for item in oscillators)
            ):
                raise ProjectError("Missing flashlamp oscillator definitions in the device catalog.", 409)

    for camera in definitions["cameraDevices"]:
        for key in ("vendor", "model"):
            if camera.get(key) is not None and not isinstance(camera[key], str):
                raise ProjectError(f"The camera {key} must be text in the device catalog.", 409)
        default = camera.get("defaultProfileId")
        if default is not None and (not isinstance(default, str) or default not in ids["cameraProfiles"]):
            raise ProjectError("Unknown default camera profile in the device catalog.", 409)
    return ids


def existing_id(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise ProjectError(f"Choose an existing {label}.")


def validate_input_channels(value, count, functions, label, allow_legacy):
    # V1 files originally stored one scalar per input kind, regardless of profile size.
    if count == 1 or (allow_legacy and isinstance(value, str)):
        existing_id(value, functions, f"{label} input")
        return

    if not isinstance(value, list) or len(value) != count:
        raise ProjectError(f"Set {count} {label} input assignments for the selected profile.")
    for function in value:
        existing_id(function, functions, f"{label} input")


def validate_synchronizer(value, ids, *, allow_legacy_inputs=False):
    fields = ("deviceId", "profileId", "laserProfileId", "outputs", "trigger", "gate", "registrations")
    object_fields(value, fields, fields)
    device_id = value["deviceId"]
    if device_id is not None:
        existing_id(device_id, ids["devices"], "synchronizer")
    if value["profileId"] is not None or device_id is not None:
        existing_id(value["profileId"], ids["profiles"], "synchronizer profile")
    if value["laserProfileId"] is not None:
        existing_id(value["laserProfileId"], ids["laserProfiles"], "laser profile")

    registrations = value["registrations"]
    if not isinstance(registrations, list) or len(registrations) > len(ids["devices"]):
        raise ProjectError("The assignment must include the registered synchronizers.")

    profiles_by_device = {}
    for entry in registrations:
        keys = ("deviceId", "profileId")
        object_fields(entry, keys, keys)
        existing_id(entry["deviceId"], ids["devices"], "synchronizer")
        existing_id(entry["profileId"], ids["profiles"], "synchronizer profile")

        if entry["deviceId"] in profiles_by_device:
            raise ProjectError("A synchronizer can be registered only once.")
        profiles_by_device[entry["deviceId"]] = entry["profileId"]

    if device_id is not None and profiles_by_device.get(device_id) != value["profileId"]:
        raise ProjectError("Register the selected synchronizer with its selected profile.")

    outputs = value["outputs"]
    if value["profileId"] is None:
        if any(value[key] != [] for key in ("outputs", "trigger", "gate")):
            raise ProjectError("Choose a synchronizer profile before assigning channels.")
        return
    profile = ids["profiles"][value["profileId"]]
    channel_count = profile["outputChannels"]
    if not isinstance(outputs, list) or len(outputs) != channel_count:
        raise ProjectError(f"Set a function for each of the {channel_count} output channels.")
    for output in outputs:
        existing_id(output, ids["outputFunctions"], "output function")

    for kind in ("trigger", "gate"):
        validate_input_channels(
            value[kind], profile[f"{kind}Channels"], ids[f"{kind}Functions"], kind, allow_legacy_inputs
        )


def camera_identity(device):
    # V1 sample records carry the manufacturer in the display name. Native GenTL IDs qualify the serial.
    vendor = device.get("vendor") or ""
    identifier = device["id"]
    parts = identifier.split(":", 2)
    if not vendor and len(parts) == 3 and parts[0] == "gentl":
        vendor = parts[1]
    if not vendor and device.get("name", "").casefold().startswith("basler "):
        vendor = "Basler"
    return vendor.strip().casefold(), str(device.get("serial") or "").strip()


def validate_cameras(value, ids, *, reading=False):
    if not isinstance(value, list) or len(value) > 12:
        raise ProjectError("Assign up to twelve project cameras.")

    devices = set()
    slots = set()
    manufacturers = {}
    for camera in value:
        fields = ("deviceId", "profileId", "slot")
        object_fields(camera, fields, fields)
        existing_id(camera["deviceId"], ids["cameraDevices"], "camera")
        existing_id(camera["profileId"], ids["cameraProfiles"], "camera profile")
        slot = camera["slot"]
        if not isinstance(slot, str) or not re.fullmatch(r"cam(?:[0-9]|1[01])", slot):
            raise ProjectError("Choose an available camera slot from cam0 through cam11.")
        if slot in slots or camera["deviceId"] in devices:
            raise ProjectError("Assign each camera and project slot at most once.")

        vendor, serial = camera_identity(ids["cameraDevices"][camera["deviceId"]])
        vendors = manufacturers.setdefault(serial, set())
        if not reading and serial and vendors and (not vendor or "" in vendors or vendor in vendors):
            raise ProjectError("Assign each physical camera to only one project slot.")
        vendors.add(vendor)
        slots.add(slot)
        devices.add(camera["deviceId"])
