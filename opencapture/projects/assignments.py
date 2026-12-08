from dataclasses import dataclass

from ..profiles.definitions import PROFILE_TYPES, current_synchronizer_profile
from ..validation import (
    SIGNAL_FIELDS,
    camera_identity,
    is_out_of_range_camera_output,
    validate_cameras,
    validate_synchronizer,
)

DEVICE_TYPES = ('cameraDevices', 'devices')
InputChannels = str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CameraAssignment:
    device_id: str
    profile_id: str
    slot: str

    @classmethod
    def from_record(cls, row):
        return cls(row['deviceId'], row['profileId'], row['slot'])

    def as_record(self):
        return {
            'deviceId': self.device_id,
            'profileId': self.profile_id,
            'slot': self.slot,
        }


@dataclass(frozen=True, slots=True)
class SynchronizerRegistration:
    device_id: str
    profile_id: str

    def as_record(self):
        return {'deviceId': self.device_id, 'profileId': self.profile_id}


@dataclass(frozen=True, slots=True)
class SynchronizerAssignment:
    device_id: str | None = None
    profile_id: str | None = None
    laser_profile_id: str | None = None
    outputs: tuple[str, ...] = ()
    trigger: InputChannels = ()
    gate: InputChannels = ()
    registrations: tuple[SynchronizerRegistration, ...] = ()
    output_levels: tuple[str, ...] | None = None
    gated: tuple[bool | None, ...] | None = None
    trigger_voltages: tuple[float, ...] | None = None
    gate_voltages: tuple[float, ...] | None = None

    def signal_settings(self):
        return {
            name: list(values)
            for name in SIGNAL_FIELDS.values()
            if (values := getattr(self, name)) is not None
        }

    def as_record(self):
        signals = self.signal_settings()
        return {
            'deviceId': self.device_id,
            'profileId': self.profile_id,
            'laserProfileId': self.laser_profile_id,
            'outputs': list(self.outputs),
            'trigger': _input_record(self.trigger),
            'gate': _input_record(self.gate),
            'registrations': [item.as_record() for item in self.registrations],
            **{
                key: signals[name]
                for key, name in SIGNAL_FIELDS.items() if name in signals
            },
        }


def _input_record(channels):
    return channels if isinstance(channels, str) else list(channels)


def read_camera_assignments(
    rows, ids, *, reading=False,
) -> tuple[CameraAssignment, ...]:
    validate_cameras(rows, ids, reading=reading)
    return tuple(CameraAssignment.from_record(row) for row in rows)


def read_synchronizer_assignment(
    row, ids, *, allow_legacy_inputs=False,
) -> SynchronizerAssignment:
    if allow_legacy_inputs and isinstance(row, dict) and row.get('profileId'):
        # Older profiles with zero inputs saved empty lists.
        row = dict(row)
        for kind in ('trigger', 'gate'):
            if row.get(kind) == []:
                row[kind] = 'disabled'
            if row.get(f'{kind}Voltages') == []:
                del row[f'{kind}Voltages']

    validate_synchronizer(row, ids)
    trigger = row['trigger']
    gate = row['gate']
    registrations = tuple(
        SynchronizerRegistration(item['deviceId'], item['profileId'])
        for item in row['registrations']
    )
    return SynchronizerAssignment(
        device_id=row['deviceId'],
        profile_id=row['profileId'],
        laser_profile_id=row['laserProfileId'],
        outputs=tuple(row['outputs']),
        trigger=trigger if isinstance(trigger, str) else tuple(trigger),
        gate=gate if isinstance(gate, str) else tuple(gate),
        registrations=registrations,
        **{
            field: tuple(row[key])
            for key, field in SIGNAL_FIELDS.items() if key in row
        },
    )


def project_record(project):
    return {
        **project,
        'cameras': [camera.as_record() for camera in project['cameras']],
        'synchronizer': project['synchronizer'].as_record(),
    }


def profile_ids(project):
    sync = project['synchronizer']
    sync_profiles = {entry.profile_id for entry in sync.registrations}
    sync_profiles.add(sync.profile_id)

    return {
        'cameraProfiles': {camera.profile_id for camera in project['cameras']},
        'profiles': sync_profiles,
        'laserProfiles': {sync.laser_profile_id},
    }


def device_ids(project):
    registrations = project['synchronizer'].registrations
    return {
        'cameraDevices': {camera.device_id for camera in project['cameras']},
        'devices': {entry.device_id for entry in registrations},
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
        if alias not in assigned or alias in devices or alias.startswith('gentl-cti:'):
            continue

        native = row.get('nativeId', '')
        if native.startswith('gentl-cti:'):
            if native in devices and native not in assigned:
                claims.setdefault(native, []).append(alias)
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
            if key == 'profiles':
                result[key] = [
                    current_synchronizer_profile(row, library[key])
                    for row in saved[key]
                ]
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
