import errno
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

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
    object_fields,
    saved_camera_output,
    settings_changes,
)
from .assignments import (
    DEVICE_TYPES,
    catalog_index,
    SynchronizerAssignment,
    device_identity,
    device_ids,
    project_record,
    read_camera_assignments,
    read_synchronizer_assignment,
    remember_assignment,
    project_catalog,
    workspace_catalog,
)
from .folders import (
    check_project_mounts,
    host_directory,
    outside_state,
    project_capture_lock,
    project_parent,
    reserve_capture_project,
    safe_child,
)

ROOT = {'id': 'projects', 'name': 'Capture projects'}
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


def check_project_manifest(project, folder, identifier=None):
    message = 'Unsupported or inconsistent project.json.'
    if not isinstance(project, dict):
        raise ProjectError(message, 409)

    project_id = project.get('id')
    schema = project.get('schemaVersion')
    revision = project.get('revision')
    if (
        type(schema) is not int
        or schema != 1
        or type(project.get('setupVersion')) is not int
        or project['setupVersion'] != 2
        or not isinstance(project_id, str)
        or not valid_folder_id(project_id)
        or (identifier is not None and project_id != identifier)
        or type(revision) is not int
        or revision < 1
    ):
        raise ProjectError(message, 409)

    if contained_path(folder, 'opensync.json').exists():
        raise ProjectError('Projects with a separate routing catalog are unsupported.', 409)

    values = {key: project.get(key) for key in SETTINGS}
    settings = settings_changes(values)

    if values['imageLayout'] != settings['imageLayout']:
        raise ProjectError('Choose a supported image layout.', 409)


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

        if not path.is_file():
            raise ProjectError(f'{slot}.json is missing or is not a regular file.', 409)

        record = reader(path)
        identity = camera.as_record()
        if not isinstance(record, dict) or any(
            record.get(key) != value for key, value in identity.items()
        ):
            message = f'{slot}.json does not match the assigned camera.'
            raise ProjectError(message, 409)

        fields = (*identity, 'roi', 'exposureUs', *OUTPUT_FIELDS)
        object_fields(record, fields, fields)
        camera_exposure(record['exposureUs'], f'{slot} exposure')
        camera_roi(record['roi'], slot)
        check_camera_output(slot, record)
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


def _new_camera_file(camera, profile, mode):
    limits = exposure_profile(profile, mode)
    default = limits.get('defaultExposureUs', profile['defaultExposureUs'])
    return {
        **camera,
        'roi': None,
        'bitDepth': 'Mono8',
        'gainDb': 0,
        'sensorBinning': False,
        'exposureUs': camera_exposure(default, 'Default exposure', limits),
    }


def _workspace_record(workspace):
    catalog = dict(workspace['opensync'])
    for category in DEVICE_TYPES:
        catalog[category] = [
            {**row, 'selectionIdentity': list(device_identity(category, row))}
            for row in catalog[category]
        ]

    return {
        **workspace,
        'opensync': catalog,
        'project': project_record(workspace['project']),
    }


class ProjectStore:
    def __init__(self, root, library, inventory=None, *, user_state, demo=False):
        self.state = user_state
        self.state_root = self.state.root
        self.library = library
        self.inventory = inventory
        self.demo = demo

        self.root = outside_state(root, self.state_root)
        self.lock = self.state.project_registry_lock()

    def _registered_folder(self, identifier, entry):
        folder = outside_state(entry['path'], self.state_root)
        record = read_record(contained_path(folder, 'project.json'))
        
        if not isinstance(record, dict) or record.get('id') != identifier:
            raise ProjectError('The registered project is unavailable.', 404)
       
        return folder

    def _folder(self, identifier):
        if valid_folder_id(identifier):
            entry = self._saved_locations().get(identifier)
            if entry:
                return self._registered_folder(identifier, entry)

        raise ProjectError('Unknown project or unavailable project folder.', 404)

    def _saved_locations(self):
        locations = self.state.project_locations()
        if not isinstance(locations, dict):
            raise ProjectError('Invalid saved project locations.', 409)

        for identifier, entry in locations.items():
            if (
                not valid_folder_id(identifier)
                or not isinstance(entry, dict)
                or not isinstance(entry.get('name'), str)
                or not isinstance(entry.get('path'), str)
                or not Path(entry['path']).is_absolute()
            ):
                raise ProjectError('Invalid saved project locations.', 409)

        return locations

    @staticmethod
    def _check_name(locations, identifier, name):
        for key, entry in locations.items():
            if key != identifier and entry['name'].casefold() == name.casefold():
                message = f'A project named "{name}" is already registered.'
                raise ProjectError(message, 409)

    def registered_projects(self):
        with self.lock:
            rows = [
                {'id': identifier, 'name': entry['name'], 'path': entry['path']}
                for identifier, entry in self._saved_locations().items()
            ]

        return sorted(rows, key=lambda row: row['name'].casefold())

    def _delete_directory(self, identifier, entry, locations):
        path = Path(entry['path'])
        folder = outside_state(path, self.state_root)
        if folder.parts != path.parts or os.path.ismount(folder):
            raise ProjectError('Cannot delete a redirected or mounted project.')

        check_project_mounts(folder)
        protected = [
            self.root,
            self.state_root,
            self.library.state.root,
            Path.home().resolve(),
        ]
        protected.extend(
            Path(other['path'])
            for key, other in locations.items() if key != identifier
        )
        if any(other.is_relative_to(folder) for other in protected):
            message = 'The directory contains a protected location or another project.'
            raise ProjectError(message)

        manifest = contained_path(folder, 'project.json')
        with manifest.open('rb') as source:
            original = source.read(MAX_RECORD_BYTES + 1)
        project = decode_record(original, manifest.name)
        check_project_manifest(project, folder, identifier)

        # Keep the identity record available for a retry after a locked file.
        for child in folder.iterdir():
            if child == manifest:
                continue
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            elif child.resolve() != child:
                # Remove a Windows junction without entering its target.
                child.rmdir()
            else:
                shutil.rmtree(child)

        manifest.unlink()
        try:
            folder.rmdir()
        except OSError:
            with manifest.open('xb') as target:
                target.write(original)
            raise

    def remove(self, body, busy_projects):
        object_fields(body, ('ids', 'removeData', 'paths'), ('ids',))
        ids = body['ids']
        remove_data = body.get('removeData', False)
        if not isinstance(ids, list) or not ids or any(
            not isinstance(key, str) or not valid_folder_id(key) for key in ids
        ):
            raise ProjectError('Select one or more registered projects.')
        if type(remove_data) is not bool:
            raise ProjectError('Choose whether to remove the project data.')

        paths = body.get('paths')
        if remove_data and (
            not isinstance(paths, dict)
            or set(paths) != set(ids)
            or any(not isinstance(path, str) for path in paths.values())
        ):
            raise ProjectError('Confirm the listed directory for each project.')

        removed = []
        errors = []
        with self.lock:
            locations = self._saved_locations()
            selected = list(dict.fromkeys(ids))
            if remove_data:
                # Delete selected children first, preserving any that fail.
                selected.sort(
                    key=lambda key: len(paths[key]),
                    reverse=True,
                )

            for identifier in selected:
                entry = locations.get(identifier)
                folder_deleted = False
                try:
                    if entry is None:
                        raise ProjectError('This project is no longer registered.')
                    if identifier in busy_projects:
                        message = 'Finish the capture, frame review or cleanup first.'
                        raise ProjectError(message)
                    if remove_data and entry['path'] != paths[identifier]:
                        message = (
                            'The registered directory changed. '
                            'Reopen Remove Projects.'
                        )
                        raise ProjectError(message)

                    with reserve_capture_project(project_capture_lock(entry['path'])):
                        if remove_data:
                            self._delete_directory(identifier, entry, locations)
                            folder_deleted = True

                        remaining = locations.copy()
                        del remaining[identifier]
                        self.state.save_project_locations(remaining)
                except (OSError, ProjectError) as error:
                    message = str(error)
                    if folder_deleted:
                        message = (
                            'The folder was deleted, but the project is still '
                            'registered. To retry, select this project alone '
                            f'and uncheck Remove data.\n{error}'
                        )
                    errors.append({
                        'id': identifier,
                        'path': entry['path'] if entry else '',
                        'message': message,
                    })
                else:
                    locations = remaining
                    removed.append(identifier)

        return {'removed': removed, 'errors': errors}

    def list_projects(self):
        projects = []
        with self.lock:
            for identifier, entry in self._saved_locations().items():
                try:
                    folder = self._registered_folder(identifier, entry)
                except (OSError, ProjectError):
                    continue
                projects.append({
                    'id': identifier,
                    'name': entry['name'],
                    'projectPath': str(folder),
                })

        projects.sort(key=lambda entry: entry['name'].casefold())
        initial = projects[0]['id'] if projects else None

        return {
            'projects': projects,
            'defaultId': initial,
            'root': {**ROOT, 'path': str(self.root)},
            'demo': self.demo,
        }

    def _project_data(self, identifier, folder):
        manifest = contained_path(folder, 'project.json')
        if not manifest.is_file():
            raise ProjectError('The project directory must contain a project.json file.', 409)

        project = read_record(manifest)
        try:
            check_project_manifest(project, folder, identifier)
            stored = project_catalog(project)
            ids = catalog_index(stored)

            acquisition_settings(project['acquisition'])
            project['synchronizer'] = read_synchronizer_assignment(
                project['synchronizer'], ids,
            )
            project['cameras'] = read_camera_assignments(project['cameras'], ids)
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
            inventory = self._discover_inventory()

        catalog, issues = workspace_catalog(
            stored, project, library, inventory,
        )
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
            'inventoryIssues': issues,
        }

        return workspace, catalog_index(catalog)

    def _discover_inventory(self, *, refresh=False):
        if self.inventory is None:
            return self._cached_inventory()

        return self.inventory.snapshot(refresh=refresh)

    def _cached_inventory(self):
        # snapshot() starts discovery when the cache is empty.
        latest = getattr(self.inventory, 'latest', None)
        if isinstance(latest, dict):
            return latest

        return {'devices': [], 'cameraDevices': [], 'issues': []}

    def load(self, identifier, *, discover=False):
        with self.lock:
            folder = self._folder(identifier)
            inventory = None if discover else self._cached_inventory()
            workspace, _ = self._records(
                identifier,
                folder,
                inventory=inventory,
            )

        return _workspace_record(workspace)

    def parent(self, value):
        suggested = isinstance(value, str) and (not value or Path(value) == self.root)
        if suggested and not self.root.exists():
            return outside_state(self.root, self.state_root)

        folder = project_parent(self.root, value)

        return outside_state(folder, self.state_root)

    def open_directory(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ProjectError('Select an OpenCapture project directory.')

        requested = host_directory(self.root, value)
        folder = outside_state(requested, self.state_root)

        with self.lock:
            workspace, _ = self._records(None, folder)
            identifier = workspace['project']['id']
            name = workspace['project']['name']
            locations = self._saved_locations()
            self._check_name(locations, identifier, name)

            entry = {'name': name, 'path': str(folder)}
            if entry != locations.get(identifier):
                locations[identifier] = entry
                self.state.save_project_locations(locations)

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
        with self.lock:
            folder = self._folder(identifier)
            project, _ = self._project_data(identifier, folder)
            
            if type(revision) is not int or revision != project['revision']:
                raise ProjectError('Project changed. Reload before starting capture.', 409)

            safe_child(folder, 'images').mkdir(exist_ok=True)
            yield folder

    def _publish(self, stage, destination, identifier):
        locations = self._saved_locations()
        entry = {'name': destination.name, 'path': str(destination)}
        self.state.save_project_locations({**locations, identifier: entry})

        try:
            stage.rename(destination)
        except OSError:
            self.state.save_project_locations(locations)
            raise

    def _create(self, identifier, settings, destination):
        project = {
            'schemaVersion': 1,
            'setupVersion': 2,
            'id': identifier,
            'revision': 1,
            'projectType': 'Planar',
            'imageLayout': 'Single folder',
            'timeZone': 'America/Chicago',
            'experimentId': '',
            'operator': '',
            'notes': '',
            'acquisition': ACQUISITION_DEFAULTS.copy(),
            'setupRecords': {},
            'cameras': [],
            'synchronizer': SynchronizerAssignment().as_record(),
            **settings,
        }
        self.library.read()

        with tempfile.TemporaryDirectory(
            dir=destination.parent,
            prefix='.create-',
        ) as staging:
            stage = Path(staging)
            (stage / 'images').mkdir()
            (stage / 'calibration').mkdir()
            write_record(stage / 'project.json', project)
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
            locations = self._saved_locations()
            self._check_name(locations, identifier, changes['name'])
            if identifier in locations:
                try:
                    workspace = self.load(identifier, discover=True)
                except ProjectError as error:
                    if error.status != 404:
                        raise
                    message = 'This draft already created a project that is unavailable.'
                    raise ProjectError(message, 409) from error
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
            destination = safe_child(parent, changes['name'])
            if destination.exists():
                message = 'A folder with this project name already exists in the selected parent.'
                raise ProjectError(message, 409)

            if parent == self.root:
                parent.mkdir(parents=True, exist_ok=True)
            
            settings = {**changes, 'creationFingerprint': fingerprint}
            workspace = self._create(identifier, settings, destination=destination)

            return workspace, True

    def update(self, identifier, section, body):
        sections = ('settings', 'acquisition', 'synchronizer', 'cameras', 'roi')
        if section not in sections:
            raise ProjectError('Unknown project operation.', 404)

        fields = ('revision', section, 'profileRevision')
        if section in ('cameras', 'synchronizer'):
            fields += ('selectedIdentities',)
        
        object_fields(body, fields, ('revision', section))
        if type(body['revision']) is not int or body['revision'] < 1:
            raise ProjectError('A valid project revision is required.')

        # The selected directory can also be opened by an instance with a different capture root.
        with self.lock:
            folder = self._folder(identifier)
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
                    and requested_layout != project['imageLayout']
                ):
                    raise ProjectError('Image layout can only be set when creating a project.')
                if 'name' in settings:
                    locations = self._saved_locations()
                    self._check_name(locations, identifier, settings['name'])
                project.update(settings)
            elif section == 'acquisition':
                profile_id = project['synchronizer'].profile_id
                profile = ids['profiles'].get(profile_id)
                acquisition = acquisition_settings(changes, profile)
                project['acquisition'] = {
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
                mode = project['acquisition']['mode']
                exposure = camera_exposure(
                    changes['exposureUs'],
                    f'{camera.slot} exposure',
                    exposure_profile(profile, mode),
                )
                output = saved_camera_output({**before[camera.slot], **changes})
                check_camera_output(camera.slot, output, profile)

                # Keep the profile used to validate this choice available
                # when exporting or reopening without the shared library.
                saved = project['setupRecords']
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
                        previous[camera.device_id] = before[camera.slot]

                self._update_assignment(identifier, folder, section, workspace, ids, body)
                if section == 'cameras':
                    after = {}
                    mode = project['acquisition']['mode']
                    for camera in project['cameras']:
                        if camera.device_id in previous:
                            after[camera.slot] = {
                                **previous[camera.device_id],
                                **camera.as_record(),
                            }
                        else:
                            profile = ids['cameraProfiles'][camera.profile_id]
                            after[camera.slot] = _new_camera_file(
                                camera.as_record(), profile, mode,
                            )

            project['revision'] += 1
            path = contained_path(folder, 'project.json')
            with ExitStack() as rollback:
                if after != before:
                    write_camera_files(folder, before, after, rollback)
                
                if section == 'settings' and 'name' in settings:
                    entry = {'name': settings['name'], 'path': str(folder)}
                    if locations[identifier] != entry:
                        self.state.save_project_locations({**locations, identifier: entry})
                        rollback.callback(self.state.save_project_locations, locations)
                
                write_record(path, project_record(project))
                rollback.pop_all()

            saved, _ = self._records(identifier, folder, inventory=inventory)

            return _workspace_record(saved)

    def _update_assignment(self, identifier, folder, section, workspace, ids, body):
        project = workspace['project']
        changes = body[section]

        category = 'devices' if section == 'synchronizer' else 'cameraDevices'
        current_devices = device_ids(project)[category]
        selected = body.get('selectedIdentities', {})
       
        if not isinstance(selected, dict):
            raise ProjectError('Selected device identities must be an object.')

        new_selections = selected.keys() - current_devices
        if new_selections:
            inventory = self._discover_inventory(refresh=True)
            fresh, fresh_ids = self._records(
                identifier, folder, inventory=inventory,
            )
           
            if fresh['profileRevision'] != workspace['profileRevision']:
                message = 'The profile library changed during discovery. Reopen the assignment.'
                raise ProjectError(message, 409)

            ids[category] = fresh_ids[category]
            for key in new_selections:
                device = ids[category].get(key)
                if device is None or not device['connected']:
                    message = (
                        'Refresh and select a connected device '
                        'before making a new assignment.'
                    )
                    raise ProjectError(message, 409)

                if selected[key] != list(device_identity(category, device)):
                    message = (
                        f'Device {key!r} changed during discovery. '
                        'Reopen the assignment and select the device again.'
                    )
                    raise ProjectError(message, 409)

        if section == 'synchronizer':
            changes = self._synchronizer_changes(project, changes, ids)
            profile_kind = 'profiles'
            assigned = changes.registrations
            previous = project['synchronizer'].registrations
        else:
            changes = read_camera_assignments(changes, ids)
            profile_kind = 'cameraProfiles'
            assigned = changes
            previous = project['cameras']

        requested = {row.device_id for row in assigned}
        if requested - current_devices - new_selections:
            message = 'Refresh and select each newly assigned device.'
            raise ProjectError(message, 409)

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
        remember_assignment(project, section, ids)

    def _synchronizer_changes(self, project, changes, ids):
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

            # Membership edits keep the profiles saved with the channel plan.
            for category in ('profiles', 'laserProfiles'):
                for profile in project['setupRecords'].get(category, []):
                    ids[category][profile['id']] = profile

        return read_synchronizer_assignment(changes, ids)
