"""Index and verify the capture host's durable application files."""

import hashlib
import logging
import os
import re
import stat
import tempfile
from pathlib import Path

from .project_folders import default_project_root, storage_lock
from .profiles import PROFILE_CATEGORIES, check_profile_record
from .store import MAX_RECORD_BYTES, STATE_TEMP_PREFIX, contained_path, decode_record, encode_record, write_bytes, write_record
from .validation import ProjectError


STARTER = Path(__file__).resolve().parent / "defaults"
MANIFEST = "manifest.json"
PROFILES_MANIFEST = "profiles-manifest.json"
# The expanded index adds a path and a hash for each legacy profile.
MAX_MANIFEST_BYTES = 8 * MAX_RECORD_BYTES
LOG = logging.getLogger(__name__)


def regular_file(path):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ProjectError(f"{path.name} must be a regular file.", 409)


def read_regular_file(path, *, limit=MAX_RECORD_BYTES):
    try:
        regular_file(path)
        with path.open("rb") as source:
            contents = source.read(limit + 1)
    except FileNotFoundError as error:
        raise ProjectError(f"OpenCapture is missing {path.name}.", 409) from error
    if len(contents) > limit:
        raise ProjectError(f"{path.name} exceeds the {limit / MAX_RECORD_BYTES:g} MiB file size limit.", 409)
    return contents


def safe_file_name(relative_file):
    return (isinstance(relative_file, str) and not re.search(r'[<>:"\\|?*\x00-\x1f]', relative_file)
            and all(part not in ("", ".", "..") and not part.endswith((" ", ".")) for part in relative_file.split("/")))


def checked_manifest(path, profile_prefix):
    contents = read_regular_file(path, limit=MAX_MANIFEST_BYTES)
    value = decode_record(contents, path.name, limit=MAX_MANIFEST_BYTES)
    if (not isinstance(value, dict) or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or value.get("algorithm") != "sha256" or not isinstance(value.get("files"), dict)
            or type(value.get("profileRevision")) is not int or value["profileRevision"] < 1
            or not isinstance(value.get("profiles"), dict) or set(value["profiles"]) != set(PROFILE_CATEGORIES)
            or not isinstance(value.get("adapters"), dict) or (not profile_prefix and value["adapters"])):
        raise ProjectError("Invalid OpenCapture state manifest.", 409)
    files = value["files"]
    if path.name in files or any(not safe_file_name(file) or not isinstance(digest, str)
                                 or not re.fullmatch(r"[0-9a-f]{64}", digest) for file, digest in files.items()):
        raise ProjectError("Invalid file entry in the OpenCapture state manifest.", 409)

    groups = [(entries, profile_prefix, ".json") for entries in value["profiles"].values()]
    groups.append((value["adapters"], "adapters/", ".py"))
    paths = set()
    for entries, prefix, suffix in groups:
        if not isinstance(entries, dict):
            raise ProjectError("Invalid OpenCapture state manifest index.", 409)
        pattern = re.escape(prefix) + r"[a-z0-9][a-z0-9_-]{0,109}" + re.escape(suffix)
        for file in entries.values():
            if not isinstance(file, str) or not re.fullmatch(pattern, file) or file not in files or file in paths:
                raise ProjectError("Invalid or duplicate file entry in the OpenCapture state manifest.", 409)
            paths.add(file)
    if "pending" in value:
        pending = value["pending"]
        if (not isinstance(pending, dict) or not isinstance(pending.get("file"), str)
                or not re.fullmatch(rf"(?:{re.escape(profile_prefix)}[a-z0-9][a-z0-9_-]{{0,109}}\.json"
                                    r"|adapters/[a-z0-9][a-z0-9_-]{0,109}\.py)", pending["file"])
                or pending["file"] in files or pending["file"] == path.name
                or not isinstance(pending.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", pending["sha256"])):
            raise ProjectError("Invalid pending OpenCapture file update.", 409)
    return value


def state_path(root, relative_file):
    path = root
    for part in relative_file.split("/"):
        path = contained_path(path, part)
    return path


def verify_bytes(root, file, digest):
    path = state_path(root, file)
    contents = read_regular_file(path)
    if hashlib.sha256(contents).hexdigest() != digest:
        raise ProjectError(f"SHA-256 mismatch for {file}. Restore the managed file before using it.", 409)
    return path, contents


def file_digest(path):
    regular_file(path)
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def tree_files(root, manifest_name, *, skip_directory=None):
    def walk_error(error):
        raise error

    result = set()
    for folder, children, files in os.walk(root, onerror=walk_error, followlinks=False):
        directory = Path(folder)
        if directory == root and skip_directory in children:
            children.remove(skip_directory)
        for name in children:
            child = contained_path(directory, name)
            metadata = child.lstat()
            if getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ProjectError(f"Linked directories are outside the managed state: {child.name}.", 409)
        for name in files:
            file = contained_path(directory, name)
            relative = file.relative_to(root).as_posix()
            if relative != manifest_name:
                if not safe_file_name(relative):
                    raise ProjectError(f"Invalid app-data filename: {relative}.", 409)
                regular_file(file)
                result.add(relative)
    return result


class UserState:
    def __init__(self, root, *, profiles_only=False, legacy_profiles=None, initialize=True):
        self.root = Path(root).expanduser().resolve()
        self.profile_prefix = "" if profiles_only else "profiles/"
        self.manifest_name = PROFILES_MANIFEST if profiles_only else MANIFEST
        self.staging_dir = None if profiles_only else self.root.parent
        # Serialization lives outside the hashed tree. The manifest can be replaced atomically.
        lock_key = hashlib.sha256(os.fsencode(os.path.normcase(str(self.root / self.manifest_name)))).hexdigest()
        self.lock = storage_lock(Path(tempfile.gettempdir()) / f"opencapture-state-{lock_key}.lock")
        if initialize:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.lock:
                if not self._manifest_path().exists():
                    self._clear_staged_writes()
                    self._initialize(profiles_only, legacy_profiles)
                else:
                    manifest = self.manifest()
                    self._clear_staged_writes(manifest["files"])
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
        folders = (self.root, contained_path(self.root, "profiles"), contained_path(self.root, "adapters"))
        pattern = re.escape(STATE_TEMP_PREFIX) + r"[a-z0-9_]{8}"
        for folder in folders:
            for path in folder.glob(f"{STATE_TEMP_PREFIX}*"):
                if re.fullmatch(pattern, path.name) and path.relative_to(self.root).as_posix() not in indexed:
                    regular_file(path)
                    path.unlink()

    def read(self, manifest, file):
        return verify_bytes(self.root, file, manifest["files"][file])

    def verify(self):
        with self.lock:
            manifest = self.manifest()
            if "pending" in manifest:
                raise ProjectError("An interrupted update needs recovery. Start OpenCapture and verify again.", 409)
            expected = manifest["files"]
            actual = tree_files(self.root, self.manifest_name)
            if missing := expected.keys() - actual:
                raise ProjectError(f"Missing OpenCapture file: {min(missing)}.", 409)
            if added := actual - expected.keys():
                raise ProjectError(f"Unindexed OpenCapture file: {min(added)}.", 409)
            for file, digest in expected.items():
                if file_digest(state_path(self.root, file)) != digest:
                    raise ProjectError(f"SHA-256 mismatch for {file}.", 409)
            return len(expected)

    def update_manifest(self, manifest, *, added=(), removed=()):
        """Record a managed change while the caller holds the state lock."""
        for file in removed:
            del manifest["files"][file]
        for file in sorted(added):
            manifest["files"][file] = file_digest(state_path(self.root, file))
        write_record(self._manifest_path(), manifest, limit=MAX_MANIFEST_BYTES, staging_dir=self.staging_dir)

    def profile_file(self, kind, record):
        identifier = re.sub(r"[^a-z0-9_-]+", "-", record["id"].lower())[:24]
        relative_file = f"{self.profile_prefix}{kind}-{identifier}.json"
        return relative_file, encode_record({"type": kind, **record}, relative_file)

    def _relocate_projects(self):
        previous = contained_path(self.root, "projects")
        other_files = tree_files(self.root, self.manifest_name, skip_directory=previous.name)
        other = next((self.root / file for file in sorted(other_files) if Path(file).name == "project.json"), None)
        if other is not None:
            raise ProjectError(f"Move the project at {other.parent} outside the OpenCapture app-data folder before upgrading.", 409)
        if not previous.exists():
            return
        destination = default_project_root(self.root)
        if not previous.is_dir() or destination.exists() or destination.is_symlink():
            raise ProjectError(f"Move the old project folder from {previous} to a separate directory before opening OpenCapture.", 409)
        # On a normal upgrade, the previous server has stopped. Rename preserves project bytes and is all-or-nothing.
        try:
            previous.rename(destination)
        except OSError as error:
            raise ProjectError(f"Could not move {previous} to {destination}. Move the project folder before upgrading.", 409) from error

    def _initialize(self, profiles_only, legacy_profiles):
        starter = checked_manifest(contained_path(STARTER, MANIFEST), "profiles/")
        profiles = self.root if profiles_only else contained_path(self.root, "profiles")
        legacy = contained_path(profiles, "catalog.json")
        profile_source = None
        if legacy_profiles is not None:
            candidate = Path(legacy_profiles).expanduser().resolve()
            if candidate.is_relative_to(self.root):
                profile_source = candidate.relative_to(self.root).as_posix()
                previous = contained_path(candidate, "catalog.json")
                if previous.exists():
                    legacy = previous
                elif not (old_projects := self.root / "projects").exists() and candidate.is_relative_to(old_projects):
                    moved = default_project_root(self.root) / candidate.relative_to(old_projects)
                    previous = contained_path(moved, "catalog.json")
                    if previous.exists():
                        legacy = previous
                if profile_source != "profiles" and legacy == profiles / "catalog.json":
                    raise ProjectError("Choose a separate profile library outside the OpenCapture app-data folder.", 409)
        has_catalog = legacy.exists()
        catalog = decode_record(read_regular_file(legacy), legacy.name) if has_catalog else None
        if not profiles_only:
            self._relocate_projects()
            contained_path(self.root, "adapters").mkdir(exist_ok=True)
        profiles.mkdir(exist_ok=True)
        manifest = {"schemaVersion": 1, "algorithm": "sha256", "profileRevision": 1,
                    "profiles": {}, "adapters": {}, "files": {}}
        if profile_source not in (None, "profiles"):
            manifest["legacyProfileSource"] = profile_source
        if has_catalog:
            self._migrate_profiles(catalog, manifest)
        else:
            for kind, entries in starter["profiles"].items():
                manifest["profiles"][kind] = {
                    key: self._copy_starter(starter, file, self.profile_prefix) for key, file in entries.items()
                }
        if not profiles_only:
            manifest["adapters"] = {
                key: self._copy_starter(starter, file, "adapters/") for key, file in starter["adapters"].items()
            }
        if profiles_only:
            added = {file for entries in manifest["profiles"].values() for file in entries.values()}
            if has_catalog:
                added.add(legacy.name)
        else:
            added = tree_files(self.root, self.manifest_name)
        self.update_manifest(manifest, added=added)

    def _migrate_profiles(self, catalog, manifest):
        if not isinstance(catalog, dict) or type(catalog.get("revision")) is not int or catalog["revision"] < 1:
            raise ProjectError("Invalid legacy profile library revision.", 409)
        manifest["profileRevision"] = catalog["revision"]
        for kind, category in PROFILE_CATEGORIES.items():
            entries = manifest["profiles"][kind] = {}
            records = catalog.get(category)
            if not isinstance(records, list):
                raise ProjectError("Invalid legacy profile library.", 409)
            for record in records:
                check_profile_record(category, record)
                identifier = record["id"]
                if identifier in entries:
                    raise ProjectError("Duplicate profile ID in the legacy library.", 409)
                file, contents = self.profile_file(kind, record)
                entries[identifier] = self._stage(file, contents)

    def _copy_starter(self, starter, file, prefix):
        path, contents = verify_bytes(STARTER, file, starter["files"][file])
        expected = prefix + path.name
        copy = state_path(self.root, expected)
        if not copy.exists():
            write_bytes(copy, contents, staging_dir=self.staging_dir)
        elif read_regular_file(copy) != contents:
            # Preserve the pre-existing file and index the bundled copy under its content-derived name.
            expected = self._stage(expected, contents)
        return expected

    @staticmethod
    def _version_path(file, contents):
        stem, suffix = file.rsplit(".", 1)
        digest = hashlib.sha256(contents).hexdigest()
        return f"{stem}-{digest}.{suffix}", digest

    def _stage(self, file, contents):
        relative_file, _ = self._version_path(file, contents)
        path = state_path(self.root, relative_file)
        if path.exists():
            if read_regular_file(path) != contents:
                raise ProjectError(f"The existing copy of {relative_file} has unexpected contents.", 409)
            return relative_file
        write_bytes(path, contents, staging_dir=self.staging_dir)
        return relative_file

    def finish_pending(self, manifest):
        pending = manifest.pop("pending", None)
        if not pending:
            return
        file = pending["file"]
        path = state_path(self.root, file)
        retained = ()
        if path.exists():
            if file_digest(path) != pending["sha256"]:
                raise ProjectError(f"An interrupted update left a modified file at {file}.", 409)
            try:
                path.unlink()
            except OSError as error:
                LOG.warning("Retaining %s in the OpenCapture manifest: %s", file, error)
                retained = (file,)
        self.update_manifest(manifest, added=retained)

    def replace(self, manifest, entries, identifier, file, contents):
        """Publish a single change while the caller holds the state lock."""
        previous = entries.get(identifier)
        updated = None
        prepared = self.manifest()
        if previous is not None:
            self.read(prepared, previous)
        try:
            if contents is None:
                del entries[identifier]
            else:
                updated, digest = self._version_path(file, contents)
                active_files = [*prepared["adapters"].values(),
                                *(name for profiles in prepared["profiles"].values() for name in profiles.values())]
                if updated != previous and updated in active_files:
                    raise ProjectError(f"The managed file {updated} is already mapped to another entry.", 409)
                if updated not in prepared["files"]:
                    if state_path(self.root, updated).exists():
                        raise ProjectError(f"The managed file {updated} is already present without an index.", 409)
                    # A restart can discard an orphan staged by this transaction.
                    prepared["pending"] = {"file": updated, "sha256": digest}
                    self.update_manifest(prepared)
                self._stage(file, contents)
                entries[identifier] = updated

            retired = (previous,) if previous and previous != updated else ()
            if retired:
                manifest["pending"] = {"file": previous, "sha256": prepared["files"][previous]}
            self.update_manifest(manifest, added=(updated,) if updated else (), removed=retired)
        except Exception:
            if "pending" in prepared:
                try:
                    self.finish_pending(self.manifest())
                except (OSError, ProjectError):
                    LOG.warning("An OpenCapture state update will finish on restart.", exc_info=True)
            raise
        self.finish_pending(manifest)
