import errno
import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from itertools import chain
from pathlib import Path

from filelock import Timeout

from ..profiles.definitions import PROFILE_TYPES
from ..validation import (
    ACQUISITION_DEFAULTS,
    OUTPUT_FIELDS,
    SETTINGS,
    ProjectError,
    acquisition_settings,
    camera_exposure,
    exposure_profile,
    check_camera_output,
    camera_roi,
    catalog_index,
    normalize_sync_profile,
    object_fields,
    saved_acquisition_settings,
    saved_camera_exposure,
    saved_camera_output,
    settings_changes,
)
from .assignments import (
    DEVICE_TYPES,
    SynchronizerAssignment,
    device_ids,
    project_record,
    read_camera_assignments,
    read_synchronizer_assignment,
    remember_assignment,
    with_saved_records,
    workspace_catalog,
)
from .folders import (
    browsable_project_path,
    host_directory,
    manifest_lock,
    outside_state,
    project_directories,
    project_parent,
    safe_child,
    storage_lock,
)

SAMPLES = Path(__file__).resolve().parents[1] / 'samples'
ROOT = {'id': 'projects', 'name': 'Capture projects'}
DEFAULT_PROJECT = 'jet-experiment'
DATA_FOLDERS = ('images', 'calibration', 'calibration_history')
MAX_RECORD_BYTES = 1024 * 1024
STATE_TEMP_PREFIX = '.opencapture-temporary-'
CREATION_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def valid_folder_id(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}', value):
        return False

    return re.fullmatch(r'(?:aux|con|nul|prn|com[1-9]|lpt[1-9])', value) is None


def contained_path(parent, name):
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise ProjectError('The selected entry is outside the managed project folder.', 403)

    return path


def project_lock(root):
    return storage_lock(root / '.opencapture.lock')


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('Project numbers must be finite.')

    return value


def decode_record(contents, name, *, limit=MAX_RECORD_BYTES):
    if len(contents) > limit:
        message = f'{name} exceeds the project file size limit.'
        raise ProjectError(message, 409)

    try:
        text = contents.decode('utf-8-sig')
        return json.loads(
            text,
            parse_float=finite_number,
            parse_constant=finite_number,
        )
    except (UnicodeError, ValueError, RecursionError) as error:
        message = f'Cannot read {name} as JSON.'
        raise ProjectError(message, 409) from error


def read_record(path):
    try:
        with path.open('rb') as source:
            contents = source.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError as error:
        message = f'The project is missing {path.name}.'
        raise ProjectError(message, 409) from error

    return decode_record(contents, path.name)


def encode_record(value, name, *, limit=MAX_RECORD_BYTES):
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'

    try:
        encoded = text.encode('utf-8')
    except UnicodeError as error:
        message = f'{name} contains text that cannot be stored as UTF-8.'
        raise ProjectError(message) from error

    if len(encoded) > limit:
        limit_mib = limit / MAX_RECORD_BYTES
        message = f'Saving these changes would exceed the {limit_mib:g} MiB limit for {name}.'
        raise ProjectError(message)

    return encoded


def write_record(path, value, *, limit=MAX_RECORD_BYTES, staging_dir=None):
    encoded = encode_record(value, path.name, limit=limit)
    write_bytes(path, encoded, staging_dir=staging_dir)


def write_bytes(path, encoded, *, staging_dir=None):
    prefix = STATE_TEMP_PREFIX if staging_dir is not None else '.write-'

    if staging_dir is not None and staging_dir != path.parent:
        try:
            _write_bytes(path, encoded, staging_dir, prefix)
            return
        except OSError as error:
            if error.errno not in (errno.EXDEV, errno.EACCES, errno.EPERM):
                raise

    _write_bytes(path, encoded, path.parent, prefix)


def _write_bytes(path, encoded, staging_dir, prefix):
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            'wb',
            dir=staging_dir,
            prefix=prefix,
            delete=False,
        ) as target:
            staged = Path(target.name)
            target.write(encoded)
            target.flush()
            os.fsync(target.fileno())

        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def camera_files(folder, cameras, reader=read_record):
    directory = contained_path(folder, 'devices')
    if directory.exists() and not directory.is_dir():
        raise ProjectError('Project devices must be a directory.', 409)

    records = {}
    for camera in cameras:
        slot = camera.slot
        path = contained_path(directory, f'{slot}.json')
        if not path.exists():
            continue
        if not path.is_file():
            raise ProjectError(f'{slot}.json must be a regular file.', 409)

        record = reader(path)
        identity = camera.as_record()
        if not isinstance(record, dict) or any(
            record.get(key) != value for key, value in identity.items()
        ):
            message = f'{slot}.json does not match the assigned camera.'
            raise ProjectError(message, 409)

        allowed = (*identity, 'roi', 'exposureUs', 'pixelBinning', *OUTPUT_FIELDS)
        object_fields(record, allowed, ('roi',))
        if 'exposureUs' in record:
            camera_exposure(record['exposureUs'], f'{slot} exposure')
        camera_roi(record['roi'], slot)
        check_camera_output(slot, saved_camera_output(record, {}))
        records[slot] = record

    return records


def write_camera_files(folder, before, after, rollback):
    directory = contained_path(folder, 'devices')
    if after:
        directory.mkdir(exist_ok=True)

    for slot in sorted(before.keys() | after.keys()):
        if before.get(slot) == after.get(slot):
            continue

        path = contained_path(directory, f'{slot}.json')
        if slot not in before and path.exists():
            message = f'Refusing to replace unassigned {slot}.json.'
            raise ProjectError(message, 409)

        if slot in after:
            write_record(path, after[slot])
        else:
            path.unlink()

        if slot in before:
            rollback.callback(write_record, path, before[slot])
        else:
            rollback.callback(path.unlink)


def _camera_file(camera, profile, record, mode):
    return {
        **camera,
        **saved_camera_output(record, profile),
        'roi': record.get('roi'),
        'exposureUs': saved_camera_exposure(record, profile, mode),
    }


def _workspace_record(workspace, exposure_mode=None):
    project = project_record(workspace['project'])
    profiles = {
        row['id']: row for row in workspace['opensync']['cameraProfiles']
    }
    if exposure_mode is None:
        exposure_mode = project.get('acquisition', ACQUISITION_DEFAULTS)['mode']

    files = {}
    for camera in project['cameras']:
        slot = camera['slot']
        profile = profiles[camera['profileId']]
        record = workspace['cameraFiles'].get(slot, {})
        files[slot] = _camera_file(camera, profile, record, exposure_mode)

    return {**workspace, 'project': project, 'cameraFiles': files}


class ProjectStore:
    def __init__(self, root, library, inventory=None, *, demo=False, state_root=None):
        self.state_root = state_root
        self.library = library
        self.inventory = inventory
        self.demo = demo

        self.root = outside_state(root, state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = project_lock(self.root)

        self.default_definitions = read_record(SAMPLES / 'opensync.json')
        if not demo:
            # Live projects keep their own assignment records and share only the default routing choices.
            for category in DEVICE_TYPES + PROFILE_TYPES:
                self.default_definitions[category] = []

        with self.lock:
            if not demo:
                return
            for identifier, name in (
                (DEFAULT_PROJECT, 'Jet experiment'),
                ('wake-experiment', 'Wake experiment'),
            ):
                folder = self.root / identifier
                if not folder.exists() and not folder.is_symlink():
                    self._create(identifier, {'name': name}, sample_frames=True)

    def _folder(self, identifier):
        if not valid_folder_id(identifier):
            raise ProjectError('Unknown project.', 404)

        matches = [
            entry for entry, record in self._locations(identifier) if record['id'] == identifier
        ]

        if len(matches) > 1:
            raise ProjectError('Two project folders have the same project ID.', 409)
        if matches:
            return matches[0]

        folder = contained_path(self.root, identifier)
        if self.demo and folder.is_dir():
            return folder

        raise ProjectError('Unknown project or unavailable project folder.', 404)

    def _saved_locations(self):
        index = contained_path(self.root, '.project-locations.json')
        locations = read_record(index) if index.exists() else {}

        message = 'Invalid saved project locations.'
        if not isinstance(locations, dict):
            raise ProjectError(message, 409)

        for key, path in locations.items():
            if (
                not valid_folder_id(key)
                or not isinstance(path, str)
                or '\x00' in path
                or not Path(path).is_absolute()
            ):
                raise ProjectError(message, 409)

        return locations

    @contextmanager
    def _locked_folder(self, identifier):
        folder = self._folder(identifier)
        with manifest_lock(folder):
            yield folder

    def _locations(self, identifier=None):
        local = ((None, folder) for folder in project_directories(self.root))
        linked = (
            (key, Path(path))
            for key, path in self._saved_locations().items()
            if identifier is None or key == identifier
        )
        seen = set()

        for expected, folder in chain(local, linked):
            try:
                folder = outside_state(folder, self.state_root)
                if folder in seen:
                    continue

                with manifest_lock(folder):
                    manifest = contained_path(folder, 'project.json')
                    record = read_record(manifest)

                if (
                    isinstance(record, dict)
                    and isinstance(record.get('id'), str)
                    and valid_folder_id(record['id'])
                    and (expected is None or expected == record['id'])
                ):
                    seen.add(folder)
                    yield folder, record
            except Timeout:
                raise
            except (OSError, ProjectError, RuntimeError) as error:
                if (
                    self.demo
                    and expected is None
                    and folder.parent == self.root
                    and valid_folder_id(folder.name)
                    and getattr(error, 'status', None) != 403
                ):
                    yield folder, {'id': folder.name, 'name': folder.name}

    def list_projects(self):
        projects = []
        live_ids = set()

        with self.lock:
            for folder, record in self._locations():
                entry = {'id': record['id'], 'name': record.get('name', folder.name)}
                relative = browsable_project_path(self.root, folder)
                if relative is None:
                    entry['projectPath'] = str(folder)
                elif not self.demo or relative != record['id']:
                    entry['folder'] = relative

                if record.get('setupVersion') == 2:
                    live_ids.add(record['id'])
                projects.append(entry)

        projects.sort(key=lambda entry: str(entry['name']).casefold())

        if self.demo:
            initial = DEFAULT_PROJECT
        else:
            initial = next((entry['id'] for entry in projects if entry['id'] in live_ids), None)

        return {
            'projects': projects,
            'defaultId': initial,
            'root': {**ROOT, 'path': str(self.root)},
            'demo': self.demo,
        }

    def _definitions(self, folder, project):
        legacy = contained_path(folder, 'opensync.json')
        if project.get('setupVersion') != 2 or legacy.exists():
            if legacy.exists() and not legacy.is_file():
                raise ProjectError("The project's opensync.json must be a regular file.", 409)
            return read_record(legacy)

        return deepcopy(self.default_definitions)

    def _project_data(self, identifier, folder):
        manifest = contained_path(folder, 'project.json')
        if not manifest.is_file():
            raise ProjectError('The project directory must contain a project.json file.', 409)

        project = read_record(manifest)
        message = 'Unsupported or inconsistent project.json.'
        if not isinstance(project, dict):
            raise ProjectError(message, 409)

        project_id = project.get('id')
        schema = project.get('schemaVersion')
        revision = project.get('revision')
        if (
            type(schema) is not int
            or schema != 1
            or not isinstance(project_id, str)
            or not valid_folder_id(project_id)
            or (identifier is not None and project_id != identifier)
            or type(revision) is not int
            or revision < 1
            or type(project.get('sampleFrames')) is not bool
        ):
            raise ProjectError(message, 409)

        definitions = self._definitions(folder, project)
        try:
            # Ignore retired capabilities in memory, including snapshots
            # that may later be saved back to project.json.
            for catalog in (definitions, project.get('setupRecords', {})):
                for profile in catalog.get('cameraProfiles', []):
                    profile.pop('pixelBinning', None)

            stored = with_saved_records(definitions, project)
            ids = catalog_index(stored)
            settings = {key: project[key] for key in SETTINGS}
            settings_changes(settings)

            if 'acquisition' in project:
                project['acquisition'] = saved_acquisition_settings(
                    project['acquisition'],
                )

            project['synchronizer'] = read_synchronizer_assignment(
                project['synchronizer'], ids, allow_legacy_inputs=True,
            )
            project['cameras'] = read_camera_assignments(
                project['cameras'], ids, reading=True,
            )
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            message = f'Invalid project.json: {error}'
            raise ProjectError(message, 409) from error

        return project, stored

    def _records(self, identifier, folder, *, inventory=None):
        try:
            project, stored = self._project_data(identifier, folder)
        except ProjectError as error:
            if identifier is not None:
                raise
            message = (
                'The selected directory does not appear to be an OpenCapture project.\n'
                f'{folder}\n{error}'
            )
            raise ProjectError(message, error.status) from error

        library = self.library.read()
        if inventory is None:
            inventory = {'issues': []} if self.demo else self.inventory.snapshot()

        catalog = workspace_catalog(stored, project, library, inventory, self.demo)
        laser_id = project['synchronizer'].laser_profile_id
        assigned_laser = next(
            (row for row in stored['laserProfiles'] if row['id'] == laser_id),
            None,
        )
        workspace = {
            'project': project,
            'assignedLaser': assigned_laser,
            'cameraFiles': camera_files(folder, project['cameras']),
            'opensync': catalog,
            'profileRevision': library['revision'],
            'projectPath': str(folder),
            'demo': self.demo,
            'inventoryIssues': inventory['issues'],
        }

        return workspace, catalog_index(catalog)

    def _cached_inventory(self):
        # snapshot() starts discovery when the cache is empty.
        latest = getattr(self.inventory, 'latest', None)
        if not self.demo and isinstance(latest, dict):
            return latest

        return {'devices': [], 'cameraDevices': [], 'issues': []}

    def load(self, identifier, *, discover=False, exposure_mode=None):
        with self.lock, self._locked_folder(identifier) as folder:
            inventory = None if discover else self._cached_inventory()
            workspace, _ = self._records(
                identifier,
                folder,
                inventory=inventory,
            )

        return _workspace_record(workspace, exposure_mode)

    def parent(self, value):
        folder = project_parent(self.root, value)

        return outside_state(folder, self.state_root)

    def open_directory(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ProjectError('Select an OpenCapture project directory.')

        requested = host_directory(self.root, value)
        folder = outside_state(requested, self.state_root)

        with self.lock:
            with manifest_lock(folder):
                workspace, _ = self._records(None, folder)

            identifier = workspace['project']['id']
            known = False
            for other, record in self._locations(identifier):
                if record['id'] != identifier:
                    continue
                if other != folder:
                    message = f'Another project directory already has this project ID: {other}'
                    raise ProjectError(message, 409)
                known = True

            locations = self._saved_locations()
            previous = locations.get(identifier)
            if not known or (previous and Path(previous) != folder):
                # A project explicitly reopened after a move may now be discoverable under the default root.
                if known:
                    del locations[identifier]
                else:
                    locations[identifier] = str(folder)
                index = contained_path(self.root, '.project-locations.json')
                write_record(index, locations)

        return _workspace_record(workspace)

    def data_path(self, identifier, relative):
        parts = relative.split('/')
        if parts[0] not in DATA_FOLDERS:
            raise ProjectError('Choose a project image or calibration folder.')

        with self.lock:
            path = self._folder(identifier)
            for part in parts:
                path = safe_child(path, part)

            return path

    def files(self, identifier, relative):
        folder = self.data_path(identifier, relative)
        if not folder.exists() and relative in DATA_FOLDERS:
            return []
        if not folder.is_dir():
            raise ProjectError('Unknown project folder.', 404)

        entries = []
        for child in folder.iterdir():
            try:
                path = safe_child(folder, child.name)
            except ProjectError:
                continue

            if path.is_dir() or (path.is_file() and path.suffix.lower() in ('.tiff', '.tif')):
                entries.append({'name': child.name, 'directory': path.is_dir()})

        return sorted(entries, key=lambda entry: (not entry['directory'], entry['name'].casefold()))

    @contextmanager
    def capture_project(self, identifier, revision):
        with self.lock, self._locked_folder(identifier) as folder:
            project, _ = self._project_data(identifier, folder)
            if type(revision) is not int or revision != project['revision']:
                raise ProjectError('Project changed. Reload before starting capture.', 409)

            safe_child(folder, 'images').mkdir(exist_ok=True)
            yield folder

    def _publish(self, stage, destination, identifier):
        if browsable_project_path(self.root, destination) is not None:
            stage.rename(destination)
            return

        # Persist the location before publishing the completed project.
        index = contained_path(self.root, '.project-locations.json')
        locations = self._saved_locations()
        write_record(index, {**locations, identifier: str(destination)})

        try:
            stage.rename(destination)
        except OSError:
            write_record(index, locations)
            raise

    def _create(self, identifier, settings, sample_frames=False, destination=None):
        project = read_record(SAMPLES / 'project.json')
        project.update(settings)
        project.update(
            id=identifier,
            revision=1,
            sampleFrames=sample_frames,
            acquisition=ACQUISITION_DEFAULTS.copy(),
        )

        if not sample_frames:
            project['setupVersion'] = 2
            project['cameras'] = []
            project['synchronizer'] = SynchronizerAssignment().as_record()
            self.library.read()

        destination = destination or self.root / identifier

        with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.create-') as staging:
            stage = Path(staging)

            if not sample_frames:
                (stage / 'images').mkdir()
                (stage / 'calibration').mkdir()

            write_record(stage / 'project.json', project)

            if sample_frames:
                write_record(stage / 'opensync.json', self.default_definitions)
                (stage / 'devices').mkdir()
                profiles = catalog_index(self.default_definitions)['cameraProfiles']
                for camera in project['cameras']:
                    path = stage / 'devices' / (camera['slot'] + '.json')
                    profile = profiles[camera['profileId']]
                    mode = project['acquisition']['mode']
                    write_record(path, _camera_file(camera, profile, {}, mode))

            self._publish(stage, destination, identifier)

        return self.load(identifier, discover=True)

    def create(self, body):
        object_fields(body, (*SETTINGS, 'rootId', 'creationId', 'parent'), ('name',))
        if body.get('rootId', ROOT['id']) != ROOT['id']:
            raise ProjectError("Choose the capture host's project root.")

        changes = settings_changes({key: body[key] for key in SETTINGS if key in body})
        token = body['creationId'] if 'creationId' in body else str(uuid.uuid4())
        if not isinstance(token, str) or not CREATION_UUID.fullmatch(token):
            raise ProjectError('The project creation ID must be a canonical UUID.')

        identifier = 'p-' + token.replace('-', '')
        parent = self.parent(body.get('parent', ''))
        parent_key = (
            parent.relative_to(self.root).as_posix()
            if parent.is_relative_to(self.root)
            else os.path.normcase(str(parent))
        )
        intent = changes if parent == self.root else {**changes, 'parent': parent_key}
        encoded = json.dumps(intent, sort_keys=True, separators=(',', ':')).encode('utf-8')
        fingerprint = hashlib.sha256(encoded).hexdigest()

        with self.lock:
            exists = any(data['id'] == identifier for _, data in self._locations(identifier))
            if exists:
                workspace = self.load(identifier, discover=True)
                if workspace['project'].get('creationFingerprint') != fingerprint:
                    name = workspace['project']['name']
                    message = (
                        f'This draft already created the project {name!r} with different settings. '
                        'Restore the original values and retry, or cancel and open it from '
                        'Projects → Load Project.'
                    )
                    raise ProjectError(message, 409)

                return workspace, False

            # Store the request fingerprint with the project so a retry can find it.
            destination = (
                self.root / identifier
                if self.demo and 'parent' not in body
                else safe_child(parent, changes['name'])
            )
            recorded = self._saved_locations().get(identifier)
            if recorded and Path(recorded) != destination:
                message = 'This draft already belongs to a project in another folder.'
                raise ProjectError(message, 409)
            if destination.exists():
                message = 'A folder with this project name already exists in the selected parent.'
                raise ProjectError(message, 409)

            settings = {**changes, 'creationFingerprint': fingerprint}
            workspace = self._create(identifier, settings, destination=destination)

            return workspace, True

    def update(self, identifier, section, body):
        sections = ('settings', 'acquisition', 'synchronizer', 'cameras', 'roi')
        if section not in sections:
            raise ProjectError('Unknown project operation.', 404)

        object_fields(body, ('revision', section, 'profileRevision'), ('revision', section))
        if type(body['revision']) is not int or body['revision'] < 1:
            raise ProjectError('A valid project revision is required.')

        # The selected directory can also be opened by an instance with a different capture root.
        with self.lock, self._locked_folder(identifier) as folder:
            inventory = None
            if section in ('acquisition', 'roi'):
                inventory = self._cached_inventory()

            workspace, ids = self._records(identifier, folder, inventory=inventory)
            project = workspace['project']
            if body['revision'] != project['revision']:
                message = (
                    'Another save changed this project. Reopen it to load the latest revision.'
                )
                raise ProjectError(message, 409)

            if section in ('roi', 'cameras', 'synchronizer'):
                current = workspace['profileRevision']
                revision = body.get('profileRevision', current)
                if type(revision) is not int or revision != current:
                    message = (
                        'The profile library changed. '
                        'Reopen the window to load the latest profiles.'
                    )
                    raise ProjectError(message, 409)

            before = workspace['cameraFiles']
            after = before.copy()
            changes = body[section]
            if section == 'settings':
                settings = settings_changes(changes)
                requested_layout = settings.pop('imageLayout', None)
                if (
                    requested_layout is not None
                    and requested_layout != project['imageLayout'].strip()
                ):
                    raise ProjectError('Image layout can only be set when creating a project.')
                project.update(settings)
            elif section == 'acquisition':
                profile_id = project['synchronizer'].profile_id
                profile = ids['profiles'].get(profile_id)
                acquisition = acquisition_settings(changes, profile)
                project['acquisition'] = {
                    **project.get('acquisition', {}),
                    **acquisition,
                    'sendLive': False,
                }
            elif section == 'roi':
                fields = ('slot', 'deviceId', 'bounds', 'exposureUs')
                object_fields(changes, (*fields, *OUTPUT_FIELDS), fields)
                for camera in project['cameras']:
                    if (camera.slot, camera.device_id) == (
                        changes['slot'], changes['deviceId']
                    ):
                        break
                else:
                    raise ProjectError('The camera assignment changed.', 409)

                profile = ids['cameraProfiles'][camera.profile_id]
                mode = project.get('acquisition', ACQUISITION_DEFAULTS)['mode']
                exposure = camera_exposure(
                    changes['exposureUs'],
                    f'{camera.slot} exposure',
                    exposure_profile(profile, mode),
                )
                record = {**before.get(camera.slot, {}), **changes}
                output = saved_camera_output(record, profile)
                check_camera_output(camera.slot, output, profile)

                # Keep the profile used to validate this choice available
                # when exporting or reopening without the shared library.
                saved = project.setdefault('setupRecords', {})
                profiles = saved.setdefault('cameraProfiles', [])
                snapshot = dict(profile)
                snapshot.pop('archived', None)
                profiles[:] = [
                    row for row in profiles if row['id'] != camera.profile_id
                ]
                profiles.append(snapshot)

                after[camera.slot] = {
                    **camera.as_record(),
                    **output,
                    'roi': camera_roi(changes['bounds'], camera.slot),
                    'exposureUs': exposure,
                }
            else:
                previous = {}
                if section == 'cameras':
                    for camera in project['cameras']:
                        old = ids['cameraProfiles'][camera.profile_id]
                        record = before.get(camera.slot, {})
                        previous[camera.device_id] = {
                            **record,
                            **saved_camera_output(record, old),
                        }

                self._update_assignment(identifier, folder, section, workspace, ids, body)
                if section == 'cameras':
                    after = {}
                    mode = project.get('acquisition', ACQUISITION_DEFAULTS)['mode']
                    for camera in project['cameras']:
                        record = previous.get(
                            camera.device_id,
                            {'bitDepth': 'Mono8'},
                        )
                        profile = ids['cameraProfiles'][camera.profile_id]
                        assigned = _camera_file(
                            camera.as_record(),
                            profile,
                            record,
                            mode,
                        )
                        if 'exposureUs' not in record:
                            camera_exposure(
                                assigned['exposureUs'],
                                'Default exposure',
                                exposure_profile(profile, mode),
                            )

                        after[camera.slot] = assigned

            project['revision'] += 1
            path = contained_path(folder, 'project.json')
            with ExitStack() as rollback:
                if after != before:
                    write_camera_files(folder, before, after, rollback)
                write_record(path, project_record(project))
                rollback.pop_all()

            saved, _ = self._records(identifier, folder, inventory=inventory)

            return _workspace_record(saved)

    def _update_assignment(self, identifier, folder, section, workspace, ids, body):
        project = workspace['project']
        changes = body[section]
        registration_only = False

        if section == 'synchronizer':
            changes, registration_only = self._synchronizer_changes(folder, project, changes, ids)
            category = 'devices'
            profile_kind = 'profiles'
            assigned = changes.registrations
            previous = project['synchronizer'].registrations
        else:
            changes = read_camera_assignments(changes, ids)
            category = 'cameraDevices'
            profile_kind = 'cameraProfiles'
            assigned = changes
            previous = project['cameras']

        next_devices = device_ids({**project, section: changes})[category]
        current_devices = device_ids(project)[category]
        added = next_devices - current_devices

        if added and not self.demo:
            self.inventory.snapshot(refresh=True)
            fresh, fresh_ids = self._records(identifier, folder)
            if fresh['profileRevision'] != workspace['profileRevision']:
                message = 'The profile library changed during discovery. Reopen the assignment.'
                raise ProjectError(message, 409)

            if any(not fresh_ids[category].get(key, {}).get('connected') for key in added):
                message = 'Refresh and select a connected device before making a new assignment.'
                raise ProjectError(message, 409)

            workspace['opensync'][category] = fresh['opensync'][category]

        retained = {(row.device_id, row.profile_id) for row in previous}
        archived = {
            profile['id']
            for profile in workspace['opensync'][profile_kind]
            if profile.get('archived')
        }
        for row in assigned:
            assignment = (row.device_id, row.profile_id)
            if row.profile_id in archived and assignment not in retained:
                raise ProjectError('Choose a current shared profile for a new assignment.')

        project[section] = changes
        if not self.demo or project.get('setupVersion') == 2 or workspace['profileRevision'] > 1:
            catalog = {**workspace['opensync'], 'profiles': list(ids['profiles'].values())}
            remember_assignment(
                project,
                section,
                catalog,
                registration_only=registration_only,
            )

    def _synchronizer_changes(self, folder, project, changes, ids):
        registration_only = isinstance(changes, dict) and changes.keys() == {
            'deviceId',
            'registrations',
        }

        if registration_only:
            current = project['synchronizer']
            requested = changes['deviceId']
            if requested is not None and requested != current.device_id:
                raise ProjectError('Select a synchronizer with a complete assignment.')

            changes = {**current.as_record(), **changes}

            stored = self._definitions(folder, project)
            frozen = with_saved_records(stored, project)
            for profile in frozen['profiles']:
                if profile['id'] == changes['profileId']:
                    normalize_sync_profile(profile, legacy=True, status=409)
                    ids['profiles'][profile['id']] = profile

        assignment = read_synchronizer_assignment(
            changes, ids, allow_legacy_inputs=registration_only,
        )
        return assignment, registration_only
