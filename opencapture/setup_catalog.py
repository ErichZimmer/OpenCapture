from .profiles import PROFILE_TYPES
from .validation import camera_identity
from .validation import is_out_of_range_camera_output

DEVICE_TYPES = ('cameraDevices', 'devices')


def profile_ids(project):
    sync = project['synchronizer']
    sync_profiles = {entry['profileId'] for entry in sync['registrations']}
    sync_profiles.add(sync['profileId'])

    return {
        'cameraProfiles': {entry['profileId'] for entry in project['cameras']},
        'profiles': sync_profiles,
        'laserProfiles': {sync['laserProfileId']},
    }


def device_ids(project):
    return {
        'cameraDevices': {entry['deviceId'] for entry in project['cameras']},
        'devices': {entry['deviceId'] for entry in project['synchronizer']['registrations']},
    }


def with_saved_records(definitions, project):
    result = dict(definitions)

    for key, rows in project.get('setupRecords', {}).items():
        if key in PROFILE_TYPES + DEVICE_TYPES:
            by_id = {row['id']: row for row in definitions[key]}
            by_id.update({row['id']: row for row in rows})
            result[key] = list(by_id.values())

    return result


def _restore_unique_aliases(devices, claims):
    for native, aliases in claims.items():
        if len(aliases) == 1:
            alias = aliases[0]
            record = devices.pop(native)
            if record.get('adapter'):
                record['nativeId'] = native

            devices[alias] = {**record, 'id': alias}


def reconcile_camera_ids(devices, saved, assigned):
    # Keep a v1 alias only when it and one discovered device identify each other unambiguously.
    candidates = {}
    for device in devices.values():
        vendor, serial = camera_identity(device)
        candidates.setdefault(serial, []).append((vendor, device['id']))

    claims = {}
    for row in saved:
        alias = row['id']
        if alias not in assigned or alias in devices or alias.startswith('gentl:'):
            continue

        vendor, serial = camera_identity(row)
        matches = [
            key
            for found_vendor, key in candidates.get(serial, [])
            if not vendor or found_vendor == vendor
        ]
        if serial and len(matches) == 1 and matches[0] not in assigned:
            claims.setdefault(matches[0], []).append(alias)

    _restore_unique_aliases(devices, claims)


def reconcile_synchronizer_ids(devices, saved, assigned):
    claims = {}
    for row in saved:
        alias = row['id']
        if alias not in assigned or alias in devices or ':' in alias:
            continue

        if row.get('nativeId'):
            native = row['nativeId']
            matching = devices.get(native)
            if matching and matching.get('adapter') == row.get('adapter'):
                claims.setdefault(native, []).append(alias)
            continue

        if row.get('adapter'):
            continue

        serial = row.get('serial')
        field = 'serial' if serial else 'port'
        value = row.get(field)
        matches = [
            key
            for key, device in devices.items()
            if (
                value
                and device.get(field) == value
                and device.get('serial')
                and device.get('identity')
            )
        ]
        if len(matches) == 1 and matches[0] not in assigned:
            claims.setdefault(matches[0], []).append(alias)

    _restore_unique_aliases(devices, claims)


def workspace_catalog(saved, project, library, inventory, demo):
    result = dict(saved)
    result['outputFunctions'] = [
        function
        for function in saved['outputFunctions']
        if not is_out_of_range_camera_output(function['id'])
    ]

    used = profile_ids(project)

    for key in PROFILE_TYPES:
        if demo and project['sampleFrames'] and library['revision'] == 1:
            continue

        records = {row['id']: row for row in library[key]}
        for row in saved[key]:
            if row['id'] in used[key] and row['id'] not in records:
                records[row['id']] = {**row, 'archived': True}

        result[key] = list(records.values())

    assigned = device_ids(project)
    for key in DEVICE_TYPES:
        found = saved[key] if demo else inventory[key]
        devices = {row['id']: {**row, 'connected': True} for row in found}
        if not demo:
            if key == 'cameraDevices':
                reconcile_camera_ids(devices, saved[key], assigned[key])
            else:
                reconcile_synchronizer_ids(devices, saved[key], assigned[key])

        for row in saved[key]:
            if row['id'] in assigned[key] and row['id'] not in devices:
                devices[row['id']] = {**row, 'connected': False}

        result[key] = list(devices.values())

    matches = {
        profile['name'].casefold(): profile['id']
        for profile in result['cameraProfiles']
        if not profile.get('archived')
    }
    known = set(matches.values())
    for camera in result['cameraDevices']:
        default = camera.get('defaultProfileId')
        if default is None or default not in known:
            model = (camera.get('model') or '').casefold()
            camera['defaultProfileId'] = matches.get(model)

    return result


def remember_assignment(project, section, catalog, *, registration_only=False):
    saved = project.setdefault('setupRecords', {})
    used = {**profile_ids(project), **device_ids(project)}
    kinds = (
        ('cameraDevices', 'cameraProfiles')
        if section == 'cameras'
        else ('devices', 'profiles', 'laserProfiles')
    )

    for key in kinds:
        records = {}
        for row in catalog[key]:
            if row['id'] not in used[key]:
                continue

            record = {
                field: value
                for field, value in row.items()
                if field not in ('connected', 'archived')
            }
            records[row['id']] = record

        if key == 'cameraDevices':
            for camera in records.values():
                camera['defaultProfileId'] = None

        if registration_only and key in PROFILE_TYPES:
            # Registration-only edits preserve the profile used by the saved channel plan.
            for row in saved.get(key, []):
                if row['id'] in used[key]:
                    records[row['id']] = row

        saved[key] = list(records.values())
