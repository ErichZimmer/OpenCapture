"""Combine the shared setup library and live discovery with project-owned assignment records."""

from .profiles import PROFILE_TYPES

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
    # V1 used project-local aliases. A uniquely matching serial keeps its original slot and ID.
    by_serial = {}
    for device in devices.values():
        by_serial.setdefault(device["serial"], []).append(device)
    legacy = [row for row in saved if row["id"] in assigned and not row["id"].startswith("gentl:")]
    for row in legacy:
        candidates = by_serial.get(row.get("serial"), [])
        if row["id"] in devices or len(candidates) != 1:
            continue
        live = candidates[0]
        if live["id"] not in devices or live["id"] in assigned:
            continue
        if sum(item.get("serial") == row.get("serial") for item in legacy) != 1:
            continue
        devices.pop(live["id"])
        devices[row["id"]] = {**live, "id": row["id"]}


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
            camera["defaultProfileId"] = matches.get(camera.get("model", "").casefold())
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
