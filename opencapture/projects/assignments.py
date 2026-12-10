from dataclasses import dataclass

from ..profiles.definitions import (
    PROFILE_TYPES,
    parse_profile_record,
)
from ..validation import (
    CAMERA_OUTPUT_FUNCTIONS,
    CAMERA_SLOTS,
    SIGNAL_FIELDS,
    CATALOGS,
    ProjectError,
    camera_identity,
    validate_cameras,
    validate_synchronizer,
)

DEVICE_TYPES = ('cameraDevices', 'devices')
ROUTING_FUNCTIONS = {
    'outputFunctions': (
        ('unassigned', 'Unassigned'),
        ('flashlamp-1', 'Flashlamp 1'),
        ('q-switch-1', 'Q-switch 1'),
        ('flashlamp-2', 'Flashlamp 2'),
        ('q-switch-2', 'Q-switch 2'),
        ('diode-1', 'Diode pulse'),
        *zip(CAMERA_OUTPUT_FUNCTIONS, CAMERA_SLOTS),
    ),
    'triggerFunctions': (
        ('disabled', 'Disabled'),
        ('rising', 'Rising edge'),
        ('falling', 'Falling edge'),
    ),
    'gateFunctions': (
        ('disabled', 'Disabled'),
        ('active-high', 'Active high'),
        ('active-low', 'Active low'),
    ),
}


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
    trigger: str = 'disabled'
    gate: str = 'disabled'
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
            'trigger': self.trigger,
            'gate': self.gate,
            'registrations': [item.as_record() for item in self.registrations],
            **{
                key: signals[name]
                for key, name in SIGNAL_FIELDS.items() if name in signals
            },
        }


def read_camera_assignments(rows, ids) -> tuple[CameraAssignment, ...]:
    validate_cameras(rows, ids)
    return tuple(CameraAssignment.from_record(row) for row in rows)


def read_synchronizer_assignment(row, ids) -> SynchronizerAssignment:
    validate_synchronizer(row, ids)
    registrations = tuple(
        SynchronizerRegistration(item['deviceId'], item['profileId'])
        for item in row['registrations']
    )

    return SynchronizerAssignment(
        device_id=row['deviceId'],
        profile_id=row['profileId'],
        laser_profile_id=row['laserProfileId'],
        outputs=tuple(row['outputs']),
        trigger=row['trigger'],
        gate=row['gate'],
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


def project_catalog(project):
    saved = project['setupRecords']
    categories = PROFILE_TYPES + DEVICE_TYPES
    
    if not isinstance(saved, dict) or saved.keys() - set(categories):
        raise ProjectError('Invalid project setup records.', 409)

    functions = {
        key: [{'id': identifier, 'name': name} for identifier, name in rows]
        for key, rows in ROUTING_FUNCTIONS.items()
    }

    return {
        'schemaVersion': 1,
        **functions,
        **{key: saved.get(key, []) for key in categories},
    }


def catalog_index(definitions):
    schema = definitions.get('schemaVersion') if isinstance(definitions, dict) else None
    if type(schema) is not int or schema != 1:
        raise ProjectError('Unsupported device catalog schema.', 409)

    ids = {}
    for category in CATALOGS:
        records = definitions.get(category)
        if not isinstance(records, list):
            message = f'Missing {category} in the device catalog.'
            raise ProjectError(message, 409)

        values = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get('name'), str):
                message = f'Invalid {category} record in the device catalog.'
                raise ProjectError(message, 409)

            identifier = record.get('id')
            if not isinstance(identifier, str) or not identifier or identifier in values:
                message = f'Invalid or duplicate {category} ID in the device catalog.'
                raise ProjectError(message, 409)
            values[identifier] = record

        ids[category] = values

    for category in PROFILE_TYPES:
        for record in definitions[category]:
            fields = {k: v for k, v in record.items() if k != 'archived'}
            parse_profile_record(category, fields)

    for camera in definitions['cameraDevices']:
        for key in ('vendor', 'model'):
            if camera.get(key) is not None and not isinstance(camera[key], str):
                message = f'The camera {key} must be text in the device catalog.'
                raise ProjectError(message, 409)

        default = camera.get('defaultProfileId')
        if default is not None and (
            not isinstance(default, str) or default not in ids['cameraProfiles']
        ):
            raise ProjectError('Unknown default camera profile in the device catalog.', 409)

    return ids


def device_identity(category, device):
    identity = (device['id'], device.get('adapter'))
    if category == 'cameraDevices':
        return (*identity, *camera_identity(device))

    return (*identity, device.get('serial'))


def workspace_catalog(saved, project, library, inventory):
    result = dict(saved)
    used = profile_ids(project)

    for key in PROFILE_TYPES:
        records = {row['id']: row for row in library[key]}
        for row in saved[key]:
            if row['id'] in used[key] and row['id'] not in records:
                records[row['id']] = {**row, 'archived': True}

        result[key] = list(records.values())

    issues = list(inventory['issues'])
    assigned = device_ids(project)
    for key in DEVICE_TYPES:
        found = inventory[key]
        devices = {row['id']: {**row, 'connected': True} for row in found}
        for row in saved[key]:
            identifier = row['id']
            
            if identifier not in assigned[key]:
                continue

            connected = devices.get(identifier)
            if connected is not None:
                if device_identity(key, row) == device_identity(key, connected):
                    continue

                kind = 'camera' if key == 'cameraDevices' else 'synchronizer'
                issues.append(
                    f'Discovered {kind} ID {identifier!r} conflicts with '
                    f'the saved {kind} identity. The assignment is offline.'
                )

            devices[identifier] = {**row, 'connected': False}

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

    return result, issues


def remember_assignment(project, section, ids):
    saved = project['setupRecords']
    used = {**profile_ids(project), **device_ids(project)}
    kinds = (
        ('cameraDevices', 'cameraProfiles')
        if section == 'cameras'
        else ('devices', 'profiles', 'laserProfiles')
    )

    for key in kinds:
        records = []
        for row in ids[key].values():
            if row['id'] not in used[key]:
                continue

            record = {
                field: value
                for field, value in row.items()
                if field not in ('connected', 'archived')
            }
            if key == 'cameraDevices':
                record['defaultProfileId'] = None
            records.append(record)

        saved[key] = records
