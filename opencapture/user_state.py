import hashlib
import logging
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .profiles.definitions import PROFILE_CATEGORIES
from .projects.folders import storage_lock
from .projects.store import (
    MAX_RECORD_BYTES,
    STATE_TEMP_PREFIX,
    contained_path,
    decode_record,
    encode_record,
    write_bytes,
    write_record,
)
from .validation import ADAPTER_ID, ProjectError

STARTER = Path(__file__).resolve().parent / 'defaults'
BUNDLED_CTI = Path(__file__).resolve().parent / 'adapters' / 'cti'
MANIFEST = 'manifest.json'
PROFILES_MANIFEST = 'profiles-manifest.json'
MAX_MANIFEST_BYTES = 8 * MAX_RECORD_BYTES
LOG = logging.getLogger(__name__)

FILE_STEM = r'[a-z0-9][a-z0-9_-]{0,109}'
SHA256_DIGEST = re.compile(r'[0-9a-f]{64}')


def regular_file(path):
    metadata = path.lstat()
    attributes = getattr(metadata, 'st_file_attributes', 0)
    is_link = attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT

    if not stat.S_ISREG(metadata.st_mode) or is_link:
        message = f'{path.name} must be a regular file.'
        raise ProjectError(message, 409)


def read_regular_file(path, *, limit=MAX_RECORD_BYTES):
    try:
        regular_file(path)
        with path.open('rb') as source:
            contents = source.read(limit + 1)
    except FileNotFoundError as error:
        message = f'OpenCapture is missing {path.name}.'
        raise ProjectError(message, 409) from error

    if len(contents) > limit:
        limit_mib = limit / MAX_RECORD_BYTES
        message = f'{path.name} exceeds the {limit_mib:g} MiB file size limit.'
        raise ProjectError(message, 409)

    return contents


def safe_file_name(relative_file):
    if not isinstance(relative_file, str) or re.search(r'[<>:"\\|?*\x00-\x1f]', relative_file):
        return False

    return all(
        part not in ('', '.', '..') and not part.endswith((' ', '.'))
        for part in relative_file.split('/')
    )


def valid_digest(value):
    return isinstance(value, str) and SHA256_DIGEST.fullmatch(value) is not None


def check_adapter_details(manifest, adapters):
    message = 'Invalid OpenCapture adapter index.'
    revision = manifest.get('adapterRevision', 1)
    details = manifest.get('adapterDetails', {})
    
    if type(revision) is not int or revision < 1:
        raise ProjectError(message, 409)
    
    if not isinstance(details, dict) or details.keys() - adapters.keys():
        raise ProjectError(message, 409)
    
    if any(not ADAPTER_ID.fullmatch(identifier) for identifier in adapters):
        raise ProjectError(message, 409)

    for record in details.values():
        name = record.get('name') if isinstance(record, dict) else None
        
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ProjectError(message, 409)


def checked_manifest(path, profile_prefix):
    contents = read_regular_file(path, limit=MAX_MANIFEST_BYTES)
    manifest = decode_record(contents, path.name, limit=MAX_MANIFEST_BYTES)

    invalid_manifest = 'Invalid OpenCapture state manifest.'
    if not isinstance(manifest, dict):
        raise ProjectError(invalid_manifest, 409)

    schema = manifest.get('schemaVersion')
    revision = manifest.get('profileRevision')
    
    if (
        type(schema) is not int
        or schema != 1
        or manifest.get('algorithm') != 'sha256'
        or type(revision) is not int
        or revision < 1
    ):
        raise ProjectError(invalid_manifest, 409)

    files = manifest.get('files')
    profiles = manifest.get('profiles')
    adapters = manifest.get('adapters')
    
    if (
        not isinstance(files, dict)
        or not isinstance(profiles, dict)
        or set(profiles) != set(PROFILE_CATEGORIES)
        or not isinstance(adapters, dict)
        or (not profile_prefix and adapters)
    ):
        raise ProjectError(invalid_manifest, 409)

    check_adapter_details(manifest, adapters)

    invalid_file = 'Invalid file entry in the OpenCapture state manifest.'
    if path.name in files:
        raise ProjectError(invalid_file, 409)

    for file, digest in files.items():
        if not safe_file_name(file) or not valid_digest(digest):
            raise ProjectError(invalid_file, 409)

    groups = [(entries, profile_prefix, '.json') for entries in profiles.values()]
    groups.append((adapters, 'adapters/', '.py'))
    seen_paths = set()

    for entries, prefix, suffix in groups:
        if not isinstance(entries, dict):
            raise ProjectError('Invalid OpenCapture state manifest index.', 409)

        pattern = re.escape(prefix) + FILE_STEM + re.escape(suffix)
        for file in entries.values():
            if (
                not isinstance(file, str)
                or not re.fullmatch(pattern, file)
                or file not in files
                or file in seen_paths
            ):
                message = 'Invalid or duplicate file entry in the OpenCapture state manifest.'
                raise ProjectError(message, 409)

            seen_paths.add(file)

    if 'pending' in manifest:
        check_pending_update(manifest['pending'], files, path.name, profile_prefix)

    return manifest


def check_pending_update(pending, files, manifest_name, profile_prefix):
    message = 'Invalid pending OpenCapture file update.'
    if not isinstance(pending, dict):
        raise ProjectError(message, 409)

    file = pending.get('file')
    profile_path = rf'{re.escape(profile_prefix)}{FILE_STEM}\.json'
    adapter_path = rf'adapters/{FILE_STEM}\.py'
    
    if (
        not isinstance(file, str)
        or not re.fullmatch(rf'(?:{profile_path}|{adapter_path})', file)
        or file in files
        or file == manifest_name
        or not valid_digest(pending.get('sha256'))
    ):
        raise ProjectError(message, 409)


def state_path(root, relative_file):
    path = root
    for part in relative_file.split('/'):
        path = contained_path(path, part)

    return path


def verify_bytes(root, file, digest):
    path = state_path(root, file)
    contents = read_regular_file(path)
    actual_digest = hashlib.sha256(contents).hexdigest()

    if actual_digest != digest:
        message = f'SHA-256 mismatch for {file}. Restore the managed file before using it.'
        raise ProjectError(message, 409)

    return path, contents


def file_digest(path):
    regular_file(path)
    with path.open('rb') as source:
        # Windows prevents a read across the locked byte even in an empty file.
        if os.fstat(source.fileno()).st_size == 0:
            return hashlib.sha256(b'').hexdigest()
        
        return hashlib.file_digest(source, 'sha256').hexdigest()


def tree_files(root, manifest_name):
    def walk_error(error):
        raise error

    result = set()
    for folder, children, files in os.walk(root, onerror=walk_error, followlinks=False):
        directory = Path(folder)

        for name in children:
            child = contained_path(directory, name)
            metadata = child.lstat()
            attributes = getattr(metadata, 'st_file_attributes', 0)
            if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                message = f'Linked directories are outside the managed state: {child.name}.'
                raise ProjectError(message, 409)

        for name in files:
            file = contained_path(directory, name)
            relative = file.relative_to(root).as_posix()
            
            if relative == manifest_name:
                continue

            if not safe_file_name(relative):
                message = f'Invalid app-data filename: {relative}.'
                raise ProjectError(message, 409)

            regular_file(file)
            result.add(relative)

    return result


class UserState:
    def __init__(
        self,
        root,
        *,
        profiles_only=False,
        initialize=True,
        skip_cti_vendor=None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.profile_prefix = '' if profiles_only else 'profiles/'
        self.manifest_name = PROFILES_MANIFEST if profiles_only else MANIFEST
        self.staging_dir = None if profiles_only else self.root

        # The lock lives outside the hashed tree so the manifest can be replaced atomically.
        normalized_path = os.path.normcase(str(self.root / self.manifest_name))
        lock_key = hashlib.sha256(os.fsencode(normalized_path)).hexdigest()
        lock_path = Path(tempfile.gettempdir()) / f'opencapture-state-{lock_key}.lock'
        self.lock = storage_lock(lock_path)

        if not initialize:
            return

        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock:
            if not self._manifest_path().exists():
                self._clear_staged_writes()
                self._initialize(profiles_only, skip_cti_vendor)
            else:
                manifest = self.manifest()
                self._clear_staged_writes(manifest['files'])
                self.finish_pending(manifest)

    def _manifest_path(self):
        return contained_path(self.root, self.manifest_name)

    def manifest(self):
        return checked_manifest(self._manifest_path(), self.profile_prefix)

    def manifest_for_update(self):
        manifest = self.manifest()
        self.finish_pending(manifest)

        return manifest

    def _clear_staged_writes(self, indexed=()):
        if self.staging_dir is None:
            return

        folders = (
            self.root,
            contained_path(self.root, 'profiles'),
            contained_path(self.root, 'adapters'),
        )
        pattern = re.escape(STATE_TEMP_PREFIX) + r'[a-z0-9_]{8}'

        for folder in folders:
            for path in folder.glob(f'{STATE_TEMP_PREFIX}*'):
                if not re.fullmatch(pattern, path.name):
                    continue

                file = path.relative_to(self.root).as_posix()
                if file not in indexed:
                    regular_file(path)
                    path.unlink()

    def read(self, manifest, file):
        return verify_bytes(self.root, file, manifest['files'][file])

    def verify(self):
        with self.lock:
            manifest = self.manifest()
            if 'pending' in manifest:
                message = (
                    'An interrupted update needs recovery. Start OpenCapture and verify again.'
                )
                raise ProjectError(message, 409)

            expected = manifest['files']
            actual = tree_files(self.root, self.manifest_name)
            missing_files = expected.keys() - actual
            added_files = actual - expected.keys()

            if missing_files:
                file = min(missing_files)
                message = f'Missing OpenCapture file: {file}.'
                raise ProjectError(message, 409)

            if added_files:
                file = min(added_files)
                message = f'Unindexed OpenCapture file: {file}.'
                raise ProjectError(message, 409)

            for file, digest in expected.items():
                path = state_path(self.root, file)
                if file_digest(path) != digest:
                    message = f'SHA-256 mismatch for {file}.'
                    raise ProjectError(message, 409)

            return len(expected)

    def update_manifest(self, manifest, *, added=(), removed=()):
        # The caller must hold self.lock.
        files = manifest['files']

        for file in removed:
            del files[file]

        for file in sorted(added):
            path = state_path(self.root, file)
            files[file] = file_digest(path)

        write_record(
            self._manifest_path(),
            manifest,
            limit=MAX_MANIFEST_BYTES,
            staging_dir=self.staging_dir,
        )

    def project_registry_lock(self):
        directory = state_path(self.root, 'projects')
        locks = state_path(self.root, 'projects/locks')
        lock_file = 'projects/locks/registry.lock'
        locations = 'projects/locations.json'

        with self.lock:
            manifest = self.manifest_for_update()
            directory.mkdir(exist_ok=True)
            locks.mkdir(exist_ok=True)
            added = []
            try:
                for name, contents in ((lock_file, b''), (locations, b'{}\n')):
                    if name in manifest['files']:
                        continue
                    with state_path(self.root, name).open('xb') as target:
                        added.append(name)
                        target.write(contents)

                if added:
                    self.update_manifest(manifest, added=added)
            except (OSError, ProjectError):
                for name in added:
                    state_path(self.root, name).unlink(missing_ok=True)
                raise

        return storage_lock(state_path(self.root, lock_file), persistent=True)

    def project_locations(self):
        file = 'projects/locations.json'
        with self.lock:
            _, contents = self.read(self.manifest(), file)
            return decode_record(contents, file)

    def save_project_locations(self, locations):
        file = 'projects/locations.json'
        path = state_path(self.root, file)
        
        with self.lock:
            manifest = self.manifest_for_update()
            _, previous = self.read(manifest, file)
            write_record(path, locations, staging_dir=self.staging_dir)
            try:
                self.update_manifest(manifest, added=[file])
            except (OSError, ProjectError):
                write_bytes(path, previous, staging_dir=self.staging_dir)
                raise

    def profile_file(self, kind, record):
        identifier = re.sub(r'[^a-z0-9_-]+', '-', record['id'].lower())[:24]
        relative_file = f'{self.profile_prefix}{kind}-{identifier}.json'
        contents = encode_record({'type': kind, **record}, relative_file)

        return relative_file, contents

    def _initialize(self, profiles_only, skip_cti_vendor):
        starter_path = contained_path(STARTER, MANIFEST)
        starter = checked_manifest(starter_path, 'profiles/')

        profiles = self.root if profiles_only else contained_path(self.root, 'profiles')
        if not profiles_only:
            for file in tree_files(self.root, self.manifest_name):
                if (
                    file.casefold().startswith('projects/')
                    or Path(file).name.casefold() == 'project.json'
                ):
                    message = 'Choose a project directory outside the OpenCapture app-data folder.'
                    raise ProjectError(message, 403)

            contained_path(self.root, 'adapters').mkdir(exist_ok=True)

        profiles.mkdir(exist_ok=True)

        manifest = {
            'schemaVersion': 1,
            'algorithm': 'sha256',
            'profileRevision': starter['profileRevision'],
            'profiles': {},
            'adapters': {},
            'files': {},
        }
        for kind, entries in starter['profiles'].items():
            manifest['profiles'][kind] = {
                key: self._copy_starter(starter, file, self.profile_prefix)
                for key, file in entries.items()
            }
        
        if profiles_only:
            added = {file for entries in manifest['profiles'].values() for file in entries.values()}
        else:
            manifest['adapters'] = {
                key: self._copy_starter(starter, file, 'adapters/')
                for key, file in starter['adapters'].items()
            }
            self._copy_cti_bundles(skip_cti_vendor)
            added = tree_files(self.root, self.manifest_name)

        self.update_manifest(manifest, added=added)

    def _copy_cti_bundles(self, skip_vendor):
        if not BUNDLED_CTI.is_dir():
            return

        directory = state_path(self.root, 'adapters/cti')
        for vendor in BUNDLED_CTI.iterdir():
            if vendor.name == skip_vendor or not vendor.is_dir():
                continue

            destination = contained_path(directory, vendor.name)
            if destination.exists():
                continue

            directory.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=directory) as temporary:
                staged = Path(temporary) / vendor.name
                shutil.copytree(vendor, staged)
                staged.rename(destination)

    def _copy_starter(self, starter, file, prefix):
        path, contents = verify_bytes(STARTER, file, starter['files'][file])
        relative_file = prefix + path.name
        destination = state_path(self.root, relative_file)

        if not destination.exists():
            write_bytes(destination, contents, staging_dir=self.staging_dir)
        elif read_regular_file(destination) != contents:
            # Preserve the existing file. Index the starter under its content-derived name.
            relative_file, _ = self._version_path(relative_file, contents)
            self._stage(relative_file, contents)

        return relative_file

    @staticmethod
    def _version_path(file, contents):
        stem, suffix = file.rsplit('.', 1)
        digest = hashlib.sha256(contents).hexdigest()
        
        return f'{stem}-{digest}.{suffix}', digest

    def _stage(self, file, contents):
        path = state_path(self.root, file)
        if path.exists():
            if read_regular_file(path) != contents:
                message = f'The existing copy of {file} has unexpected contents.'
                raise ProjectError(message, 409)
            return

        write_bytes(path, contents, staging_dir=self.staging_dir)

    def finish_pending(self, manifest):
        pending = manifest.pop('pending', None)
        if not pending:
            return

        file = pending['file']
        path = state_path(self.root, file)
        retained = ()
        if path.exists():
            if file_digest(path) != pending['sha256']:
                message = f'An interrupted update left a modified file at {file}.'
                raise ProjectError(message, 409)

            try:
                path.unlink()
            except OSError as error:
                LOG.warning('Retaining %s in the OpenCapture manifest: %s', file, error)
                retained = (file,)

        self.update_manifest(manifest, added=retained)

    def replace(self, manifest, entries, identifier, file, contents):
        # The caller must hold self.lock.
        previous = entries.get(identifier)
        updated = None
        prepared = self.manifest()

        if previous is not None:
            self.read(prepared, previous)

        try:
            if contents is None:
                del entries[identifier]
            else:
                updated = self._stage_update(prepared, previous, file, contents)
                entries[identifier] = updated

            retired = (previous,) if previous and previous != updated else ()
            if retired:
                manifest['pending'] = {'file': previous, 'sha256': prepared['files'][previous]}

            added = (updated,) if updated else ()
            self.update_manifest(manifest, added=added, removed=retired)
        
        except Exception:
            if 'pending' in prepared:
                try:
                    self.finish_pending(self.manifest())
                except (OSError, ProjectError):
                    LOG.warning(
                        'An OpenCapture state update will finish on restart.', exc_info=True
                    )

            raise

        self.finish_pending(manifest)

    def _stage_update(self, manifest, previous, file, contents):
        updated, digest = self._version_path(file, contents)
        groups = [manifest['adapters'], *manifest['profiles'].values()]
        already_mapped = any(updated in group.values() for group in groups)

        if updated != previous and already_mapped:
            message = f'The managed file {updated} is already mapped to another entry.'
            raise ProjectError(message, 409)

        if updated not in manifest['files']:
            if state_path(self.root, updated).exists():
                message = f'The managed file {updated} is already present without an index.'
                raise ProjectError(message, 409)

            # Record the staged file before writing it so restart can discard an orphan.
            manifest['pending'] = {
                'file': updated,
                'sha256': digest,
            }
            self.update_manifest(manifest)

        self._stage(updated, contents)

        return updated
