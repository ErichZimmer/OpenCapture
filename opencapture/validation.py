"""Validation at the JSON API and project-file boundaries."""

import re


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

CATALOGS = (
    "devices", "profiles", "laserProfiles", "cameraDevices", "cameraProfiles",
    "outputFunctions", "triggerFunctions", "gateFunctions",
)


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


def catalog_index(definitions):
    if (
        not isinstance(definitions, dict)
        or type(definitions.get("schemaVersion")) is not int
        or definitions["schemaVersion"] != 1
    ):
        raise ProjectError("Unsupported opensync.json schema.", 409)

    ids = {}
    for category in CATALOGS:
        records = definitions.get(category)
        if not isinstance(records, list):
            raise ProjectError(f"Missing {category} in opensync.json.", 409)

        values = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("name"), str):
                raise ProjectError(f"Invalid {category} record in opensync.json.", 409)

            identifier = record.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in values:
                raise ProjectError(f"Invalid or duplicate {category} ID in opensync.json.", 409)
            values[identifier] = record
        ids[category] = values

    for profile in definitions["profiles"]:
        counts = [profile.get(key) for key in ("outputChannels", "triggerChannels", "gateChannels")]
        if any(type(count) is not int or count < 0 for count in counts) or counts[0] == 0:
            raise ProjectError("Invalid synchronizer profile channel counts in opensync.json.", 409)

    for profile in definitions["laserProfiles"]:
        if profile.get("kind") not in ("flashlamp", "diode"):
            raise ProjectError("Unknown laser profile type in opensync.json.", 409)
        if profile["kind"] == "flashlamp":
            oscillators = profile.get("oscillators")
            if (
                not isinstance(oscillators, list) or not oscillators
                or not all(isinstance(item, dict) for item in oscillators)
            ):
                raise ProjectError("Missing flashlamp oscillator definitions in opensync.json.", 409)

    for camera in definitions["cameraDevices"]:
        default = camera.get("defaultProfileId")
        if not isinstance(default, str) or default not in ids["cameraProfiles"]:
            raise ProjectError("Unknown default camera profile in opensync.json.", 409)
    return ids


def existing_id(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise ProjectError(f"Choose an existing {label}.")


def validate_synchronizer(value, ids):
    fields = ("deviceId", "profileId", "laserProfileId", "outputs", "trigger", "gate", "registrations")
    object_fields(value, fields, fields)
    existing_id(value["deviceId"], ids["devices"], "synchronizer")
    existing_id(value["profileId"], ids["profiles"], "synchronizer profile")
    existing_id(value["laserProfileId"], ids["laserProfiles"], "laser profile")

    registrations = value["registrations"]
    if not isinstance(registrations, list) or not 1 <= len(registrations) <= len(ids["devices"]):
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

    if profiles_by_device.get(value["deviceId"]) != value["profileId"]:
        raise ProjectError("Register the selected synchronizer with its selected profile.")

    outputs = value["outputs"]
    channel_count = ids["profiles"][value["profileId"]]["outputChannels"]
    if not isinstance(outputs, list) or len(outputs) != channel_count:
        raise ProjectError(f"Set a function for each of the {channel_count} output channels.")
    for output in outputs:
        existing_id(output, ids["outputFunctions"], "output function")
    existing_id(value["trigger"], ids["triggerFunctions"], "trigger input")
    existing_id(value["gate"], ids["gateFunctions"], "gate input")


def validate_cameras(value, ids):
    if not isinstance(value, list) or len(value) > 12:
        raise ProjectError("Assign up to twelve project cameras.")

    devices = set()
    slots = set()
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

        slots.add(slot)
        devices.add(camera["deviceId"])
