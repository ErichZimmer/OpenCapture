import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from .opensync_adapter import finite_settings
from .profiles import PROFILE_CATEGORIES, validate_profile
from .project_folders import (
    app_data_root,
    capture_destination,
    folder_part,
    outside_state,
    resolve_selection,
    windows_extended_path,
)
from .sequence import SEQUENCE_PROFILE, plan_sequence
from .setup_catalog import DEVICE_TYPES, with_saved_records
from .store import (
    MAX_RECORD_BYTES,
    SAMPLES,
    contained_path,
    finite_number,
    valid_folder_id,
)
from .validation import (
    ACQUISITION_DEFAULTS,
    CAMERA_SLOTS,
    SETTINGS,
    ProjectError,
    acquisition_settings,
    camera_identity,
    catalog_index,
    object_fields,
    settings_changes,
    validate_cameras,
    validate_synchronizer,
)

_SURROGATE = re.compile(r'[\ud800-\udfff]')
MAX_YAML_BYTES = 256 * 1024
CAPTURE_SETTINGS = {
    'mode': 'mode',
    'on_overtrigger': 'onOvertrigger',
    'samples': 'sampleCount',
    'interframe_us': 'interframeUs',
    'pulse_energy_percent': 'pulseEnergyPercent',
    'repetition_frequency_hz': 'repetitionFrequencyHz',
    'trigger_skips': 'triggerSkips',
    'trigger_delay_us': 'triggerDelayUs',
    'warm_up_triggers': 'warmUpTriggers',
    'save_tiffs': 'saveTiffs',
}
PIXEL_FORMATS = ('Mono8', 'Mono10', 'Mono12', 'Mono16')


class _ExperimentLoader(yaml.SafeLoader):
    depth = 0
    nodes = 0

    def compose_document(self):
        version = self.peek_event().version
        if version is not None and version != (1, 1):
            raise ProjectError('Only YAML 1.1 may be explicitly declared.')

        return super().compose_document()

    def compose_node(self, parent, index):
        self.nodes += 1
        if self.depth >= 32 or self.nodes > 8192:
            raise ProjectError('The YAML document is too complex.')

        event = self.peek_event()
        if event.anchor is not None or event.tag is not None:
            raise ProjectError('YAML anchors, aliases and tags are unsupported.')
        if isinstance(event, yaml.ScalarEvent):
            if len(event.value) > 4096:
                raise ProjectError('The YAML scalar is too long.')
            if _SURROGATE.search(event.value):
                # JSON exports can escape one character as a UTF-16 pair.
                units = event.value.encode('utf-16-le', errors='surrogatepass')
                event.value = units.decode('utf-16-le')

        self.depth += 1
        try:
            node = super().compose_node(parent, index)
        finally:
            self.depth -= 1

        kind = node.tag.removeprefix('tag:yaml.org,2002:')
        if kind not in ('map', 'seq', 'str', 'int', 'float', 'null', 'bool'):
            raise ProjectError(f'Unsupported YAML value type: {kind}.')
        return node

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            if key_node.tag != 'tag:yaml.org,2002:str':
                raise ProjectError('YAML field names must be strings.')
            key = key_node.value
            if key in result:
                raise ProjectError(f'Duplicate YAML field: {key}.')
            result[key] = self.construct_object(value_node, deep=deep)

        return result


# JSON profile exports may encode a float as 1e-06 without a decimal point.
_ExperimentLoader.add_implicit_resolver(
    'tag:yaml.org,2002:float',
    re.compile(r'^[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[eE][-+]?[0-9]+$'),
    list('-+.0123456789'),
)


def _windows_handle_path(source):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    final_path = kernel.GetFinalPathNameByHandleW
    final_path.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    final_path.restype = wintypes.DWORD

    handle = msvcrt.get_osfhandle(source.fileno())
    buffer = ctypes.create_unicode_buffer(32768)
    size = final_path(handle, buffer, len(buffer), 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    if size >= len(buffer):
        raise ProjectError('The resolved input path is too long.')

    return buffer.value


@contextmanager
def _open_input(path):
    selected = path.lstat()
    attributes = getattr(selected, 'st_file_attributes', 0)
    is_link = attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(selected.st_mode) or is_link:
        raise ProjectError(f'{path.name} must be a regular file.')

    with ExitStack() as files:
        if os.name == 'nt':
            source = files.enter_context(path.open('rb'))
            if _windows_handle_path(source) != windows_extended_path(path):
                raise ProjectError(f'The opened path for {path.name} changed.')
        else:
            # Open each component relative to its pinned parent descriptor.
            search = getattr(os, 'O_SEARCH', getattr(os, 'O_PATH', os.O_RDONLY))
            flags = search | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(path.anchor, flags)
            try:
                for part in path.parent.parts[1:]:
                    child = os.open(part, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child

                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                descriptor = os.open(path.name, flags, dir_fd=parent)
            finally:
                os.close(parent)

            files.callback(os.close, descriptor)
            source = files.enter_context(os.fdopen(descriptor, 'rb', closefd=False))

        opened = os.fstat(source.fileno())
        same_file = os.path.samestat(selected, opened)
        if not stat.S_ISREG(opened.st_mode) or not same_file:
            raise ProjectError(f'The selected file for {path.name} changed.')

        yield source, opened


def _read_input_bytes(source, path, limit):
    contents = source.read(limit + 1)
    if len(contents) > limit:
        message = f'{path.name} exceeds the {limit:,}-byte size limit.'
        raise ProjectError(message)

    return contents


def _parse_yaml(path, contents):
    try:
        return yaml.load(contents.decode('utf-8-sig'), Loader=_ExperimentLoader)
    except (ValueError, OverflowError, yaml.YAMLError) as error:
        raise ProjectError(f'Invalid {path.name}: {error}') from error


@dataclass(frozen=True, slots=True)
class CapturePlan:
    """
    Hold a resolved acquisition plan as an immutable JSON snapshot.

    The resolvers create plans after validating all settings and routing.
    Use as_dict() for an independent, serializable copy of the snapshot.
    """

    snapshot: str

    def as_dict(self):
        return json.loads(self.snapshot)


def _canonical_numbers(value):
    if isinstance(value, dict):
        return {key: _canonical_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical_numbers(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _text(value, label):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 120
        or not value.isprintable()
    ):
        raise ProjectError(f'Invalid {label}.')

    return value.strip()


class _ProfileFiles(ExitStack):
    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.references = {}
        self.records = {}

    def read(self, reference):
        if self.directory is None:
            raise ProjectError('Saved project profiles must be embedded.')

        *parents, filename = reference.split('/')
        parts = [folder_part(part) for part in parents if part != '.']
        path = self.directory.joinpath(*parts, folder_part(filename))
        spelling = str(path)
        if spelling in self.references:
            return self.records[self.references[spelling]]

        # Keep each verified handle open so its identifier cannot be reused.
        canonical = resolve_selection(self.directory, path)
        source, metadata = self.enter_context(_open_input(canonical))
        if not metadata.st_ino:
            raise ProjectError('Cannot identify the referenced profile file.')

        identity = (metadata.st_dev, metadata.st_ino)
        if identity not in self.records:
            contents = _read_input_bytes(source, canonical, MAX_YAML_BYTES)
            self.records[identity] = _parse_yaml(canonical, contents)

        self.references[spelling] = identity
        return self.records[identity]

    def verify_references(self):
        # An atomic save can replace a directory entry between two
        # differently spelled references, even with the old handle pinned.
        for spelling, identity in self.references.items():
            path = Path(spelling)
            current = path.lstat()
            if (current.st_dev, current.st_ino) != identity:
                message = f'The referenced profile {path.name} changed.'
                raise ProjectError(message)


def _profile(source, kind, files):
    if isinstance(source, str):
        source = files.read(source)

    if not isinstance(source, dict):
        raise ProjectError(f'Expected a {kind} profile record.')

    record = dict(source)
    if record.pop('type', kind) != kind:
        raise ProjectError(f'Expected a {kind} profile.')
    identifier = _text(record.pop('id', None), 'profile ID')

    profile = validate_profile(PROFILE_CATEGORIES[kind], record, identifier)
    if _SURROGATE.search(profile['name']):
        raise ProjectError('The profile name contains an unpaired surrogate.')

    return profile


def _capture(value):
    required = ('mode', 'samples', 'timing')
    object_fields(value, (*CAPTURE_SETTINGS, 'timing', 'start'), required)
    timing = value['timing']
    if timing not in ('free_run', 'hardware'):
        raise ProjectError('Choose free_run or hardware sample timing.')
    start = value.get('start', 'software')
    if start not in ('software', 'physical'):
        raise ProjectError('Choose a software or physical run start.')

    settings = ACQUISITION_DEFAULTS.copy()
    for field, key in CAPTURE_SETTINGS.items():
        if field in value:
            settings[key] = value[field]
    settings['triggerMode'] = 'free' if timing == 'free_run' else 'triggered'
    acquisition_settings(settings)

    capture = {field: settings[key] for field, key in CAPTURE_SETTINGS.items()}
    if capture['mode'] == 'single_exposure':
        capture['interframe_us'] = None
    if timing == 'free_run':
        trigger_fields = ('trigger_delay_us', 'trigger_skips')
        if any(capture[key] is not None for key in trigger_fields):
            raise ProjectError('Trigger delay and skips require hardware timing.')
        if capture['repetition_frequency_hz'] is None:
            capture['repetition_frequency_hz'] = 1
    elif capture['repetition_frequency_hz'] is not None:
        raise ProjectError('Repetition frequency requires free-run timing.')

    return {
        **capture,
        'timing': timing,
        'start': start,
    }


def _channels(value, count, choices):
    if not isinstance(value, list) or len(value) != count:
        raise ProjectError('Assign each OpenSync input in the profile.')
    if any(item not in choices for item in value):
        raise ProjectError('Unsupported OpenSync input function.')

    return value


def require_saved_synchronizer(plan):
    if not plan['opensync']['device'].startswith('opensync:'):
        message = (
            'Use the opensync:<serial> selector from opencapture devices or '
            'refresh Assign Synchronizers and save the identified OpenSync.'
        )
        raise ProjectError(message)


def _opensync(value, capture, files):
    fields = ('device', 'profile', 'laser_profile', 'outputs', 'trigger', 'gate')
    object_fields(value, (*fields, 'sequence_profile'), fields)
    if value.get('sequence_profile', SEQUENCE_PROFILE) != SEQUENCE_PROFILE:
        raise ProjectError('Unsupported OpenSync sequence profile.')

    device = _text(value['device'], 'OpenSync device selector')
    if device.startswith('opensync:'):
        serial = _text(device.removeprefix('opensync:'), 'OpenSync serial')
        device = f'opensync:{serial}'

    profile = _profile(value['profile'], 'synchronizer', files)
    trigger = _channels(
        value['trigger'],
        profile['triggerChannels'],
        ('disabled', 'rising', 'falling'),
    )
    gate = _channels(
        value['gate'],
        profile['gateChannels'],
        ('disabled', 'active-high', 'active-low'),
    )
    active = sum(edge != 'disabled' for edge in trigger)
    if active != int(capture['timing'] == 'hardware'):
        message = (
            'Enable one trigger input for hardware timing '
            'and zero for free run.'
        )
        raise ProjectError(message)

    laser = _profile(value['laser_profile'], 'laser', files)

    return {
        'device': device,
        'profile': profile,
        'laser_profile': laser,
        'outputs': value['outputs'],
        'trigger': trigger,
        'gate': gate,
        'sequence_profile': SEQUENCE_PROFILE,
    }


def _cameras(rows, files):
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(CAMERA_SLOTS):
        raise ProjectError('Assign one to eight cameras.')

    fields = (
        'alias',
        'serial',
        'pixel_format',
        'exposure_us',
        'trigger_input',
        'trigger_edge',
        'profile',
    )
    cameras = []
    aliases = set()
    serials = set()
    for row in rows:
        object_fields(row, fields, fields)
        alias = row['alias']
        serial = _text(row['serial'], 'Basler serial number')
        if alias not in CAMERA_SLOTS or alias in aliases or serial in serials:
            raise ProjectError('Choose unique slots cam0–cam7 and serials.')
        aliases.add(alias)
        serials.add(serial)

        if row['pixel_format'] not in PIXEL_FORMATS:
            raise ProjectError('Choose an unpacked monochrome pixel format.')
        exposure = row['exposure_us']
        if type(exposure) is not int or not 1 <= exposure <= 1_000_000:
            raise ProjectError('Set exposure to 1–1,000,000 whole µs.')
        line = _text(row['trigger_input'], 'camera trigger input')
        if not re.fullmatch(r'Line[0-9]+', line):
            raise ProjectError('Choose a numbered camera trigger input.')
        if row['trigger_edge'] not in ('rising', 'falling'):
            raise ProjectError('Choose a rising or falling camera trigger edge.')

        camera = {
            **row,
            'serial': serial,
            'trigger_input': line,
            'profile': _profile(row['profile'], 'camera', files),
        }
        cameras.append(camera)

    return sorted(cameras, key=lambda camera: camera['alias'])


def resolve_experiment(document, roots, directory=None):
    fields = (
        'schema_version',
        'name',
        'destination',
        'capture',
        'opensync',
        'cameras',
    )
    object_fields(document, (*fields, 'image_layout'), fields)
    version = document['schema_version']
    if type(version) is not int or version != 1:
        raise ProjectError('Unsupported experiment schema version.')
    settings = settings_changes({
        'name': document['name'],
        'imageLayout': document.get('image_layout', 'Per camera'),
    })

    destination = document['destination']
    object_fields(destination, ('root', 'folder'), ('root', 'folder'))
    folder = capture_destination(
        roots,
        destination['root'],
        destination['folder'],
    )

    capture = _capture(document['capture'])
    with _ProfileFiles(directory) as files:
        opensync = _opensync(document['opensync'], capture, files)
        cameras = _cameras(document['cameras'], files)
        files.verify_references()

    if opensync['laser_profile']['kind'] == 'diode':
        if 'pulse_energy_percent' in document['capture']:
            message = (
                'Diode profiles use a fixed pulse width. Remove '
                'pulse_energy_percent or select a flashlamp profile.'
            )
            raise ProjectError(message)
        del capture['pulse_energy_percent']

    sequence = plan_sequence(capture, cameras, opensync)

    snapshot = {
        'schema_version': version,
        'name': settings['name'],
        'image_layout': settings['imageLayout'],
        'destination': {**destination, 'path': str(folder)},
        'capture': capture,
        'opensync': opensync,
        'cameras': cameras,
        'sequence': sequence,
    }
    canonical = _canonical_numbers(snapshot)
    finite_settings(canonical)
    return CapturePlan(json.dumps(canonical, sort_keys=True, allow_nan=False))


def load_experiment(path, roots):
    """
    Resolve an experiment YAML file and its relative equipment profiles.

    Supply a file path and a trusted mapping of root IDs to host directories.
    Returns a frozen CapturePlan. Invalid input raises ProjectError and
    filesystem failures may raise OSError. Resolution only reads files.
    """
    path = Path(path)
    try:
        directory = path.parent.resolve(strict=True)
    except RuntimeError as error:
        message = 'Cannot resolve the experiment directory.'
        raise ProjectError(message) from error

    path = resolve_selection(directory, directory / path.name)

    with _open_input(path) as (source, _):
        contents = _read_input_bytes(source, path, MAX_YAML_BYTES)
    document = _parse_yaml(path, contents)
    archived_diode_sequence = None
    if isinstance(document, dict) and 'sequence' in document:
        # Older snapshots recorded a default percentage alongside the
        # fixed diode waveform. Replay only that previously frozen waveform.
        sequence = document.pop('sequence')
        sync = document.get('opensync')
        laser = sync.get('laser_profile') if isinstance(sync, dict) else None
        capture = document.get('capture')
        if (
            isinstance(laser, dict)
            and laser.get('kind') == 'diode'
            and isinstance(capture, dict)
            and 'pulse_energy_percent' in capture
        ):
            if not isinstance(sequence, dict):
                raise ProjectError('The recorded diode sequence is missing.')
            archived_diode_sequence = sequence
            del capture['pulse_energy_percent']

        if isinstance(document.get('destination'), dict):
            document['destination'].pop('path', None)
        if isinstance(document.get('cameras'), list):
            for camera in document['cameras']:
                if isinstance(camera, dict):
                    camera.pop('expected_frames', None)
                    camera.pop('opensync_output', None)

    plan = resolve_experiment(document, roots, directory)
    if archived_diode_sequence is not None:
        if archived_diode_sequence != plan.as_dict()['sequence']:
            message = 'The recorded diode waveform differs from the resolved sequence.'
            raise ProjectError(message)

    return plan


def _saved_camera_serial(device):
    manufacturer, serial = camera_identity(device)
    if manufacturer != 'basler' or not isinstance(device.get('serial'), str):
        raise ProjectError('Assign a Basler camera with a serial number.')

    identifier = device['id']
    if identifier.startswith('gentl:'):
        identity = identifier.removeprefix('gentl:')
        vendor, _, discovered_serial = identity.partition(':')
        if (vendor.casefold(), discovered_serial) != (manufacturer, serial):
            message = 'The GenTL ID conflicts with the saved camera identity.'
            raise ProjectError(message)

    return serial


def _saved_opensync_selector(device):
    identifier = device['id']
    serial = device.get('serial')
    native = identifier.startswith('opensync:')
    if serial in (None, ''):
        if not native:
            return device.get('port')
        serial = identifier.removeprefix('opensync:')

    serial = _text(serial, 'OpenSync serial')
    selector = f'opensync:{serial}'
    if native and identifier != selector:
        message = 'The OpenSync ID conflicts with the saved serial number.'
        raise ProjectError(message)

    return selector


def _project_document(project, ids, destination, start, on_overtrigger):
    assignments = project['cameras']
    sync = project['synchronizer']
    validate_cameras(assignments, ids)
    validate_synchronizer(sync, ids, allow_legacy_inputs=True)
    if sync['deviceId'] is None or sync['laserProfileId'] is None:
        raise ProjectError('Assign an OpenSync device and a laser profile.')

    saved_settings = project.get('acquisition', ACQUISITION_DEFAULTS)
    settings = {**ACQUISITION_DEFAULTS, **acquisition_settings(saved_settings)}
    capture = {field: settings[key] for field, key in CAPTURE_SETTINGS.items()}
    laser = ids['laserProfiles'][sync['laserProfileId']]
    if laser['kind'] == 'diode':
        del capture['pulse_energy_percent']

    if settings['triggerMode'] == 'free':
        capture.update(
            timing='free_run',
            trigger_skips=None,
            trigger_delay_us=None,
        )
    else:
        capture.update(timing='hardware', repetition_frequency_hz=None)
    capture['start'] = start
    if on_overtrigger is not None:
        capture['on_overtrigger'] = on_overtrigger

    cameras = []
    for assignment in assignments:
        device = ids['cameraDevices'][assignment['deviceId']]
        profile = ids['cameraProfiles'][assignment['profileId']]
        # Legacy projects used Line1 in the simulator. Physical browser
        # capture requires an explicit input in the assigned profile.
        trigger_input = profile.get('triggerInput', 1)
        cameras.append(
            {
                'alias': assignment['slot'],
                'serial': _saved_camera_serial(device),
                'pixel_format': 'Mono8',
                'exposure_us': settings['exposureUs'],
                'trigger_input': f'Line{trigger_input}',
                'trigger_edge': 'rising',
                'profile': profile,
            }
        )

    sync_device = ids['devices'][sync['deviceId']]
    profile = ids['profiles'][sync['profileId']]
    inputs = {}
    for kind in ('trigger', 'gate'):
        selection = sync[kind]
        if isinstance(selection, str):
            count = profile[f'{kind}Channels']
            channels = ['disabled'] * count
            if channels:
                channels[0] = selection
            elif selection != 'disabled':
                message = f'The OpenSync profile has no {kind} input.'
                raise ProjectError(message)
            selection = channels
        inputs[kind] = selection

    return {
        'schema_version': 1,
        'name': project['name'],
        'image_layout': project['imageLayout'],
        'destination': destination,
        'capture': capture,
        'cameras': cameras,
        'opensync': {
            'device': _saved_opensync_selector(sync_device),
            'profile': profile,
            'laser_profile': laser,
            'outputs': sync['outputs'],
            **inputs,
        },
    }


def _unique_fields(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ProjectError(f'Duplicate saved project field: {key}.')
        record[key] = value

    return record


def _saved_record(path):
    canonical = resolve_selection(path.parent, path)
    with _open_input(canonical) as (source, _):
        contents = _read_input_bytes(source, canonical, MAX_RECORD_BYTES)

    try:
        return json.loads(
            contents.decode('utf-8-sig'),
            object_pairs_hook=_unique_fields,
            parse_float=finite_number,
            parse_constant=finite_number,
        )
    except (ValueError, RecursionError) as error:
        raise ProjectError(f'Invalid {path.name}: {error}') from error


def _check_equipment_ids(category, records):
    if not isinstance(records, list):
        raise ProjectError(f'Expected a list of {category} records.')

    seen = set()
    for record in records:
        identifier = record['id']
        if not isinstance(identifier, str) or not identifier:
            raise ProjectError(f'Invalid {category} ID.')
        if identifier in seen:
            raise ProjectError(f'Duplicate {category} ID.')
        seen.add(identifier)


def load_project_plan(
    folder,
    roots,
    destination,
    *,
    start='software',
    on_overtrigger=None,
):
    """
    Resolve a saved project using its project-owned equipment definitions.

    Supply the project directory, trusted root mapping and destination
    selection (root ID and relative folder). The frame fault policy comes
    from the project unless explicitly overridden. Returns a frozen CapturePlan.
    Invalid settings raise ProjectError. File access may raise OSError.
    This reads saved records without opening devices or a profile library.
    """
    document = project_experiment(folder, destination, start, on_overtrigger)
    return resolve_experiment(document, roots)


def project_experiment(folder, destination, start='software', on_overtrigger=None):
    folder = outside_state(folder, app_data_root())
    project = _saved_record(contained_path(folder, 'project.json'))
    try:
        schema = project['schemaVersion']
        setup_version = project.get('setupVersion', 1)
        if (
            type(schema) is not int
            or schema != 1
            or type(setup_version) is not int
            or setup_version not in (1, 2)
        ):
            raise ProjectError('Unsupported saved project version.')

        project_id = project.get('id')
        revision = project.get('revision')
        if (
            not isinstance(project_id, str)
            or not valid_folder_id(project_id)
            or type(revision) is not int
            or revision < 1
            or type(project.get('sampleFrames')) is not bool
        ):
            raise ProjectError('Unsupported or inconsistent project.json.', 409)

        settings = {key: project[key] for key in SETTINGS}
        settings_changes(settings)

        categories = (*DEVICE_TYPES, *PROFILE_CATEGORIES.values())
        legacy = contained_path(folder, 'opensync.json')
        if setup_version == 1 or legacy.exists():
            definitions = _saved_record(legacy)
        else:
            samples = SAMPLES.resolve(strict=True)
            definitions = _saved_record(samples / 'opensync.json')
            for category in categories:
                definitions[category] = []

        for category, overrides in project.get('setupRecords', {}).items():
            _check_equipment_ids(category, overrides)
            if category in categories:
                _check_equipment_ids(category, definitions[category])

        definitions = with_saved_records(definitions, project)
        ids = catalog_index(definitions)
        document = _project_document(
            project,
            ids,
            destination,
            start,
            on_overtrigger,
        )
    except (AttributeError, KeyError, TypeError, IndexError) as error:
        raise ProjectError(f'Invalid saved project setup: {error}') from error

    return document
