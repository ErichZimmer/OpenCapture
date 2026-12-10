import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from .adapters.opensync import OpenSyncAdapter
from .acquisition.camera import ResolvedCamera
from .acquisition.sequence import (
    SEQUENCE_PROFILE,
    plan_sequence,
    synchronizer_config,
)
from .profiles.definitions import (
    PROFILE_CATEGORIES,
    current_synchronizer_profile,
    parse_profile,
)
from .profiles.records import DiodeLaserProfile
from .projects.assignments import (
    catalog_index,
    read_camera_assignments,
    read_synchronizer_assignment,
    project_catalog,
)
from .projects.folders import (
    app_data_root,
    capture_destination,
    folder_part,
    outside_state,
    resolve_selection,
    windows_extended_path,
)
from .projects.store import (
    MAX_RECORD_BYTES,
    camera_files,
    contained_path,
    finite_number,
    check_project_manifest,
)
from .validation import (
    ACQUISITION_DEFAULTS,
    CAMERA_SLOTS,
    SIGNAL_FIELDS,
    ProjectError,
    camera_identity,
    gentl_identity,
    camera_exposure,
    exposure_profile,
    check_camera_output,
    camera_roi,
    object_fields,
    check_internal_rate,
    read_acquisition_settings,
    saved_camera_output,
    settings_changes,
    validate_signal_settings,
)

_SURROGATE = re.compile(r'[\ud800-\udfff]')
EXPERIMENT_SCHEMA_VERSION = 2
MAX_YAML_BYTES = 256 * 1024
CAPTURE_SETTINGS = {
    'mode': 'mode',
    'on_overtrigger': 'onOvertrigger',
    'keep_incomplete_capture': 'keepIncompleteCapture',
    'samples': 'sampleCount',
    'interframe_us': 'interframeUs',
    'pulse_energy_percent': 'pulseEnergyPercent',
    'diode_pulse_duration_us': 'diodePulseDurationUs',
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


def _text(value, label, *, max_length=120):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > max_length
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

    profile = parse_profile(
        PROFILE_CATEGORIES[kind],
        record,
        identifier,
    )
    if _SURROGATE.search(profile.name):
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
    if timing == 'free_run':
        settings.update(triggerDelayUs=None, triggerSkips=None)
    else:
        settings['repetitionFrequencyHz'] = None
    
    if value['mode'] == 'autocorrelation':
        settings['interframeUs'] = 60

    for field, key in CAPTURE_SETTINGS.items():
        if field in value:
            settings[key] = value[field]
    
    settings['triggerMode'] = 'free' if timing == 'free_run' else 'triggered'
    capture = read_acquisition_settings(settings)
    
    if capture.mode == 'single_exposure':
        capture = replace(capture, interframe_us=None)

    if timing == 'free_run':
        if (
            capture.trigger_delay_us is not None
            or capture.trigger_skips is not None
        ):
            raise ProjectError('Trigger delay and skips require hardware timing.')
        if capture.repetition_frequency_hz is None:
            capture = replace(capture, repetition_frequency_hz=1)

    elif capture.repetition_frequency_hz is not None:
        raise ProjectError('Repetition frequency requires free-run timing.')

    return capture, start


def _channels(value, count, choices):
    if not isinstance(value, list) or len(value) != count:
        raise ProjectError('Assign each synchronizer input in the profile.')
    
    if any(item not in choices for item in value):
        raise ProjectError('Unsupported synchronizer input function.')

    return value


def _synchronizer(value, capture, files):
    fields = ('device', 'profile', 'laser_profile', 'outputs', 'trigger', 'gate')
    optional = ('sequence_profile', *SIGNAL_FIELDS.values())
    object_fields(value, (*fields, *optional), fields)
    
    if value.get('sequence_profile', SEQUENCE_PROFILE) != SEQUENCE_PROFILE:
        raise ProjectError('Unsupported synchronizer sequence profile.')

    device = _text(value['device'], 'synchronizer device selector')
    if device.endswith(':'):
        raise ProjectError('The synchronizer device selector is missing its ID.')

    profile = _profile(value['profile'], 'synchronizer', files)
    if profile.adapter == 'opensync':
        OpenSyncAdapter.validate_selector(device)
    check_internal_rate(profile.as_record(), capture.repetition_frequency_hz)

    if capture.trigger_mode == 'triggered' and not profile.external_trigger:
        raise ProjectError('Hardware timing requires an external trigger input.')

    trigger = _channels(
        value['trigger'],
        int(profile.external_trigger),
        ('disabled', 'rising', 'falling'),
    )
    gate = _channels(
        value['gate'],
        int(profile.external_gate),
        ('disabled', 'active-high', 'active-low'),
    )
    active = sum(edge != 'disabled' for edge in trigger)
    if active != int(capture.trigger_mode == 'triggered'):
        message = (
            'Enable one trigger input for hardware timing '
            'and zero for free run.'
        )
        raise ProjectError(message)

    signals = {
        key: value[key] for key in SIGNAL_FIELDS.values() if key in value
    }
    validate_signal_settings(
        signals,
        profile.output_channels,
        int(profile.external_trigger),
        int(profile.external_gate),
    )
    if not profile.external_gate:
        signals.pop('gated', None)

    laser = _profile(value['laser_profile'], 'laser', files)

    return {
        'device': device,
        'profile': profile,
        'laser_profile': laser,
        'outputs': value['outputs'],
        'trigger': trigger,
        'gate': gate,
        **signals,
        'sequence_profile': SEQUENCE_PROFILE,
    }


def _cameras(rows, files, mode):
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(CAMERA_SLOTS):
        raise ProjectError('Assign one to eight cameras.')

    fields = (
        'alias',
        'serial',
        'trigger_input',
        'trigger_edge',
        'profile',
    )
    cameras = []
    aliases = set()
    serials = {}
    devices = set()
    for row in rows:
        optional = (
            'exposure_us',
            'device_id',
            'roi',
            'pixel_format',
            'gain_db',
            'sensor_binning',
        )
        object_fields(row, (*fields, *optional), fields)
        alias = row['alias']
        
        if alias not in CAMERA_SLOTS or alias in aliases:
            raise ProjectError('Choose unique slots cam0–cam7.')
        
        aliases.add(alias)

        serial = _text(row['serial'], 'camera serial number')
        profile = _profile(row['profile'], 'camera', files)
        selector = None
        
        if 'device_id' in row:
            selector = _text(
                row['device_id'], 'camera device ID', max_length=MAX_RECORD_BYTES,
            )
            
            if selector in devices:
                raise ProjectError('Assign each physical camera only once.')
            
            identity = gentl_identity(selector)
            if identity and identity[1] != serial:
                raise ProjectError('The GenTL ID conflicts with the saved camera identity.')

            devices.add(selector)

        identity = (profile.adapter, serial)
        if identity in serials and (selector is None or serials[identity] is None):
            raise ProjectError('Provide distinct device IDs for cameras sharing a serial.')
        
        serials[identity] = selector

        output = {
            'bitDepth': row.get('pixel_format', 'Mono8'),
            'gainDb': row.get('gain_db', 0),
            'sensorBinning': row.get('sensor_binning', False),
        }
        
        if output['bitDepth'] not in PIXEL_FORMATS:
            message = f'{alias}: choose an unpacked monochrome pixel format.'
            raise ProjectError(message)
        
        settings = profile.as_record()
        check_camera_output(alias, output, settings)

        native = mode == 'double_exposure_ab' and profile.piv_shutter
        if native and profile.fixed_exposures:
            shutter = 'piv_fixed'
            exposure = profile.timing(output['bitDepth'])['exposure1Us']
        else:
            shutter = 'piv_adjustable' if native else 'single'
            exposure = camera_exposure(
                row.get('exposure_us'),
                f'{alias} exposure',
                exposure_profile(settings, mode),
            )

        line = _text(row['trigger_input'], 'camera trigger input')
        if not re.fullmatch(r'Line[0-9]+', line):
            raise ProjectError('Choose a numbered camera trigger input.')
        
        if row['trigger_edge'] not in ('rising', 'falling'):
            raise ProjectError('Choose a rising or falling camera trigger edge.')

        camera = ResolvedCamera(
            alias=alias,
            serial=serial,
            profile=profile,
            device_id=selector,
            roi=camera_roi(row.get('roi'), alias),
            pixel_format=output['bitDepth'],
            gain_db=output['gainDb'],
            sensor_binning=output['sensorBinning'],
            exposure_us=exposure,
            shutter_mode=shutter,
            trigger_input=line,
            trigger_edge=row['trigger_edge'],
        )
        cameras.append(camera)

    return sorted(cameras, key=lambda camera: camera.alias)


def resolve_experiment(document, roots, directory=None):
    version = (
        document.get('schema_version') if isinstance(document, dict) else None
    )
    if type(version) is not int or version != EXPERIMENT_SCHEMA_VERSION:
        raise ProjectError(
            'Unsupported experiment schema version. '
            f'Expected version {EXPERIMENT_SCHEMA_VERSION}.'
        )

    fields = (
        'schema_version',
        'name',
        'destination',
        'capture',
        'synchronizer',
        'cameras',
    )
    object_fields(document, (*fields, 'image_layout'), fields)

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

    snapshot = {
        'schema_version': version,
        'name': settings['name'],
        'image_layout': settings['imageLayout'],
        'destination': {**destination, 'path': str(folder)},
        **resolve_acquisition(document, directory),
    }
    return CapturePlan(json.dumps(snapshot, sort_keys=True, allow_nan=False))


def resolve_acquisition(document, directory=None):
    """
    Validate acquisition settings and build the requested adapter timing.

    Both capture and read-only inspection use these parameters. Destination
    checks belong to capture and do not affect the waveform.
    """
    capture, start = _capture(document['capture'])
    with _ProfileFiles(directory) as files:
        sync = _synchronizer(document['synchronizer'], capture, files)
        cameras = _cameras(document['cameras'], files, capture.mode)
        files.verify_references()

    laser = sync['laser_profile']
    diode = isinstance(laser, DiodeLaserProfile)
    
    if diode and 'pulse_energy_percent' in document['capture']:
        message = (
            'Diode profiles use pulse duration. Remove '
            'pulse_energy_percent or select a flashlamp profile.'
        )
        raise ProjectError(message)

    if not diode and capture.diode_pulse_duration_us is not None:
        raise ProjectError('diode_pulse_duration_us requires a diode profile.')

    sequence, cameras = plan_sequence(capture, cameras, sync)
    snapshot = {
        'capture': capture.as_capture(start, include_energy=not diode),
        'synchronizer': {
            **sync,
            'profile': sync['profile'].as_record(),
            'laser_profile': laser.as_record(),
        },
        'cameras': [camera.as_record() for camera in cameras],
        'sequence': sequence,
    }
    canonical = _canonical_numbers(snapshot)
    clock, pulses = synchronizer_config(canonical)
    canonical['sequence'].update(clock_params=clock, pulse_params=pulses)
    
    return canonical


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
    if isinstance(document, dict) and 'sequence' in document:
        document.pop('sequence')
        
        if isinstance(document.get('destination'), dict):
            document['destination'].pop('path', None)
        
        if isinstance(document.get('cameras'), list):
            for camera in document['cameras']:
                if isinstance(camera, dict):
                    camera.pop('shutter_mode', None)
                    camera.pop('expected_frames', None)
                    camera.pop('opensync_output', None)

    return resolve_experiment(document, roots, directory)


def saved_camera_serial(device):
    manufacturer, serial = camera_identity(device)
    if not serial or not isinstance(device.get('serial'), str):
        raise ProjectError('Assign a camera with a serial number.')

    identifier = device['id']
    identity = gentl_identity(identifier)
    if identity:
        vendor, discovered_serial = identity
        if (vendor.casefold(), discovered_serial) != (manufacturer, serial):
            message = 'The GenTL ID conflicts with the saved camera identity.'
            raise ProjectError(message)

    return serial


def camera_assignment(slot, device, profile, records):
    record = records[slot]
    output = saved_camera_output(record)
    check_camera_output(slot, output, profile)

    camera = {
        'alias': slot,
        'serial': saved_camera_serial(device),
        'device_id': device['id'],
        'exposure_us': record['exposureUs'],
        'profile': profile,
        'pixel_format': output['bitDepth'],
        'gain_db': output['gainDb'],
        'sensor_binning': output['sensorBinning'],
    }
    roi = record['roi']
    if roi is not None:
        camera['roi'] = roi

    return camera


def _project_document(
    folder,
    project,
    ids,
    destination,
    start,
    on_overtrigger,
    camera_slot,
    capture_mode,
):
    assignments = read_camera_assignments(project['cameras'], ids)
    sync = read_synchronizer_assignment(
        project['synchronizer'], ids,
    )
    
    if sync.device_id is None or sync.laser_profile_id is None:
        raise ProjectError('Assign a synchronizer and a laser profile.')

    settings = read_acquisition_settings(project['acquisition'])
    if capture_mode is not None:
        settings = replace(settings, mode=capture_mode)

    if settings.trigger_mode == 'free':
        settings = replace(settings, trigger_skips=None, trigger_delay_us=None)
    else:
        settings = replace(settings, repetition_frequency_hz=None)

    if on_overtrigger is not None:
        settings = replace(settings, on_overtrigger=on_overtrigger)

    laser = ids['laserProfiles'][sync.laser_profile_id]
    capture = settings.as_capture(
        start, include_energy=laser['kind'] != 'diode',
    )

    cameras = []
    if camera_slot is not None:
        assignments = [row for row in assignments if row.slot == camera_slot]
    
    records = camera_files(folder, assignments, _saved_record)
    
    for assignment in assignments:
        device = ids['cameraDevices'][assignment.device_id]
        profile = ids['cameraProfiles'][assignment.profile_id]
        trigger_input = profile.get('triggerInput')
        if trigger_input is None:
            raise ProjectError('Choose Trigger input in the camera profile.')

        cameras.append(
            {
                **camera_assignment(
                    assignment.slot, device, profile, records,
                ),
                'trigger_input': f'Line{trigger_input}',
                'trigger_edge': 'rising',
            }
        )

    profile = ids['profiles'][sync.profile_id]
    signals = sync.signal_settings()
    inputs = {}
    
    for kind, supported in (
        ('trigger', profile['externalTrigger']),
        ('gate', profile['externalGate']),
    ):
        inputs[kind] = [getattr(sync, kind)] if supported else []
        if not supported:
            signals.pop(f'{kind}_voltages', None)

    if not profile['externalGate']:
        signals.pop('gated', None)

    return {
        'schema_version': EXPERIMENT_SCHEMA_VERSION,
        'name': project['name'],
        'image_layout': project['imageLayout'],
        'destination': destination,
        'capture': capture,
        'cameras': cameras,
        'synchronizer': {
            'device': sync.device_id,
            'profile': profile,
            'laser_profile': laser,
            'outputs': list(sync.outputs),
            **inputs,
            **signals,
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


def load_project_plan(
    folder,
    roots,
    destination,
    *,
    start='software',
    on_overtrigger=None,
    synchronizer_profiles=(),
    camera_profiles=(),
):
    """
    Resolve a saved project using its project-owned equipment definitions.

    Supply the project directory, trusted root mapping and destination
    selection (root ID and relative folder). The frame fault policy comes
    from the project unless explicitly overridden. Returns a frozen CapturePlan.
    Invalid settings raise ProjectError. File access may raise OSError.
    Host callers supply current camera profiles and synchronizer limits.
    Standalone plans use saved records without opening a profile library.
    """
    document = project_experiment(
        folder,
        destination,
        start,
        on_overtrigger,
        synchronizer_profiles=synchronizer_profiles,
        camera_profiles=camera_profiles,
    )
    return resolve_experiment(document, roots)


def project_experiment(
    folder,
    destination,
    start='software',
    on_overtrigger=None,
    *,
    synchronizer_profiles=(),
    camera_profiles=(),
    camera_slot=None,
    capture_mode=None,
):
    folder = outside_state(folder, app_data_root())
    project = _saved_record(contained_path(folder, 'project.json'))
    try:
        check_project_manifest(project, folder)
        ids = catalog_index(project_catalog(project))
        for profile in camera_profiles:
            if profile['id'] in ids['cameraProfiles']:
                ids['cameraProfiles'][profile['id']] = profile

        for key, saved in ids['profiles'].items():
            ids['profiles'][key] = current_synchronizer_profile(
                saved, synchronizer_profiles,
            )

        document = _project_document(
            folder,
            project,
            ids,
            destination,
            start,
            on_overtrigger,
            camera_slot,
            capture_mode,
        )
    except (AttributeError, KeyError, TypeError, IndexError) as error:
        raise ProjectError(f'Invalid saved project setup: {error}') from error

    return document
