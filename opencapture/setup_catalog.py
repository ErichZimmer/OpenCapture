"""Combine the shared setup library and live discovery with project-owned assignment records."""

from .profiles import PROFILE_TYPES
from .validation import camera_identity

DEVICE_TYPES = ("cameraDevices", "devices")


def profile_ids(project):
    sync = project["synchronizer"]
    return {"cameraProfiles": {entry["profileId"] for entry in project["cameras"]},
            "profiles": {sync["profileId"], *(entry["profileId"] for entry in sync["registrations"])},
            "laserProfiles": {sync["laserProfileId"]}}


def device_ids(project):
    return {"cameraDevices": {entry["deviceId"] for entry in project["cameras"]},
            "devices": {entry["deviceId"] for entry in project["synchronizer"]["registrations"]}}


def with_saved_records(definitions, project):
    result = dict(definitions)
    for key, rows in project.get("setupRecords", {}).items():
        if key in PROFILE_TYPES + DEVICE_TYPES:
            by_id = {row["id"]: row for row in definitions[key]}
            by_id.update({row["id"]: row for row in rows})
            result[key] = list(by_id.values())
    return result


def reconcile_camera_ids(devices, saved, assigned):
    # Keep a v1 alias only when it and one discovered device identify each other unambiguously.
    candidates = {}
    for device in devices.values():
        vendor, serial = camera_identity(device)
        candidates.setdefault(serial, []).append((vendor, device["id"]))
    claims = {}
    for row in saved:
        alias = row["id"]
        if alias not in assigned or alias in devices or alias.startswith("gentl:"):
            continue
        vendor, serial = camera_identity(row)
        matches = [key for found_vendor, key in candidates.get(serial, []) if not vendor or found_vendor == vendor]
        if serial and len(matches) == 1 and matches[0] not in assigned:
            claims.setdefault(matches[0], []).append(alias)
    for native, aliases in claims.items():
        if len(aliases) == 1:
            alias = aliases[0]
            devices[alias] = {**devices.pop(native), "id": alias}


def workspace_catalog(saved, project, library, inventory, demo):
    result = dict(saved)
    used = profile_ids(project)
    for key in PROFILE_TYPES:
        if demo and library["revision"] == 1:
            continue
        records = {row["id"]: row for row in library[key]}
        for row in saved[key]:
            if row["id"] in used[key] and row["id"] not in records:
                records[row["id"]] = {**row, "archived": True}
        result[key] = list(records.values())

    assigned = device_ids(project)
    for key in DEVICE_TYPES:
        found = saved[key] if demo else inventory[key]
        devices = {row["id"]: {**row, "connected": True} for row in found}
        if not demo and key == "cameraDevices":
            reconcile_camera_ids(devices, saved[key], assigned[key])
        for row in saved[key]:
            if row["id"] in assigned[key] and row["id"] not in devices:
                devices[row["id"]] = {**row, "connected": False}
        result[key] = list(devices.values())

    matches = {profile["name"].casefold(): profile["id"] for profile in result["cameraProfiles"] if not profile.get("archived")}
    known = set(matches.values())
    for camera in result["cameraDevices"]:
        default = camera.get("defaultProfileId")
        if default is None or default not in known:
            camera["defaultProfileId"] = matches.get((camera.get("model") or "").casefold())
    return result


def remember_assignment(project, section, catalog, *, registration_only=False):
    saved = project.setdefault("setupRecords", {})
    used = {**profile_ids(project), **device_ids(project)}
    kinds = ("cameraDevices", "cameraProfiles") if section == "cameras" else ("devices", "profiles", "laserProfiles")
    for key in kinds:
        records = {row["id"]: {k: v for k, v in row.items() if k not in ("connected", "archived")}
                   for row in catalog[key] if row["id"] in used[key]}
        if key == "cameraDevices":
            for camera in records.values():
                camera["defaultProfileId"] = None
        if registration_only and key in PROFILE_TYPES:
            # A membership-only save must preserve the profile used to validate the stored channel plan.
            for row in saved.get(key, []):
                if row["id"] in used[key]:
                    records[row["id"]] = row
        saved[key] = list(records.values())
