"""Profile records shared by the setup API and the project catalog."""

from .validation import MAX_PROFILE_CHANNELS, ProjectError, object_fields

CAMERA_VALUES = ("triggerDelayUs", "triggerJitterUs", "exposureJitterUs", "blindTimeUs", "minInterframeUs",
                 "minExposureUs", "maxExposureUs", "maxFrameRateHz")
CHANNEL_COUNTS = ("outputChannels", "triggerChannels", "gateChannels")
OSCILLATOR_VALUES = ("flashlampWidthUs", "qSwitchWidthUs", "fullPowerDelayUs", "lowPowerDelayUs")
LASER_COMMON = ("minSeparationUs", "maxSeparationUs", "minFrequencyHz")
PROFILE_CATEGORIES = {"camera": "cameraProfiles", "synchronizer": "profiles", "laser": "laserProfiles"}
PROFILE_TYPES = tuple(PROFILE_CATEGORIES.values())


def check_profile_record(category, record):
    if not isinstance(record, dict) or not isinstance(record.get("id"), str):
        raise ProjectError("Invalid profile ID.", 409)
    validate_profile(category, {key: value for key, value in record.items() if key != "id"}, record["id"])


def optional_numbers(source, keys):
    result = {}
    for key in keys:
        value = source.get(key)
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1e308):
            raise ProjectError(f"{key} must be a finite, nonnegative number or blank.")
        result[key] = value
    return result


def validate_profile(category, payload, identifier):
    if category not in PROFILE_TYPES:
        raise ProjectError("Unknown profile type.", 404)
    if not isinstance(payload, dict):
        raise ProjectError("Expected a profile.")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ProjectError("Enter a profile name of up to 120 characters.")
    base = {"id": identifier, "name": name.strip()}

    if category == "profiles":
        object_fields(payload, ("name", "adapter", *CHANNEL_COUNTS), ("adapter", *CHANNEL_COUNTS))
        if payload["adapter"] != "OpenSync":
            raise ProjectError("Choose the OpenSync adapter.")
        for key in CHANNEL_COUNTS:
            low = 1 if key == "outputChannels" else 0
            if type(payload[key]) is not int or not low <= payload[key] <= MAX_PROFILE_CHANNELS:
                raise ProjectError(f"{key} must be an integer from {low} to {MAX_PROFILE_CHANNELS}.")
        return {**payload, **base}

    if category == "cameraProfiles":
        object_fields(payload, ("name", "adapter", *CAMERA_VALUES), ("adapter",))
        if payload["adapter"] != "GenICam":
            raise ProjectError("Choose the GenICam adapter.")
        result = {**base, "adapter": "GenICam", **optional_numbers(payload, CAMERA_VALUES)}
    else:
        kind = payload.get("kind")
        if kind not in ("flashlamp", "diode"):
            raise ProjectError("Select Flashlamp or Diode.")
        extra = ("fundamentalFrequencyHz",) if kind == "flashlamp" else ("minDurationUs", "maxDurationUs", "maxFrequencyHz")
        numbers = LASER_COMMON + extra
        allowed = ("name", "kind", *numbers)
        if kind == "flashlamp":
            allowed += ("oscillators",)
        object_fields(payload, allowed)
        result = {**base, "kind": kind, **optional_numbers(payload, numbers)}
        if kind == "flashlamp":
            oscillators = payload.get("oscillators")
            if not isinstance(oscillators, list) or len(oscillators) != 2:
                raise ProjectError("Set the timing for both oscillators.")
            result["oscillators"] = [optional_numbers(object_fields(item, OSCILLATOR_VALUES), OSCILLATOR_VALUES)
                                     for item in oscillators]

    for low, high in (("minExposureUs", "maxExposureUs"), ("minSeparationUs", "maxSeparationUs"),
                      ("minDurationUs", "maxDurationUs"), ("minFrequencyHz", "maxFrequencyHz"),
                      ("minFrequencyHz", "fundamentalFrequencyHz")):
        if result.get(low) is not None and result.get(high) is not None and result[low] > result[high]:
            raise ProjectError(f"{low} cannot exceed {high}.")
    return result
