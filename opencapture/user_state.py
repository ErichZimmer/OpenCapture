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
from .store import MAX_RECORD_BYTES, contained_path, decode_record, encode_record, write_bytes, write_record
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


def tree_files(root, manifest_name):
    def walk_error(error):
        raise error

    result = set()
    for folder, children, files in os.walk(root, onerror=walk_error, followlinks=False):
        directory = Path(folder)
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
        # Serialization lives outside the hashed tree. The manifest can be replaced atomically.
        lock_key = hashlib.sha256(os.fsencode(os.path.normcase(str(self.root / self.manifest_name)))).hexdigest()
        self.lock = storage_lock(Path(tempfile.gettempdir()) / f"opencapture-state-{lock_key}.lock")
        if initialize:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.lock:
                if not self._manifest_path().exists():
                    if not profiles_only:
                        self._relocate_projects()
                    self._initialize(profiles_only, legacy_profiles)

    def _manifest_path(self):
        return contained_path(self.root, self.manifest_name)

    def manifest(self):
        return checked_manifest(self._manifest_path(), self.profile_prefix)

    def read(self, manifest, file):
        return verify_bytes(self.root, file, manifest["files"][file])

    def verify(self):
        with self.lock:
            expected = self.manifest()["files"]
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
        write_record(self._manifest_path(), manifest, limit=MAX_MANIFEST_BYTES)

    def profile_file(self, kind, record):
        identifier = re.sub(r"[^a-z0-9_-]+", "-", record["id"].lower())[:24]
        relative_file = f"{self.profile_prefix}{kind}-{identifier}.json"
        return relative_file, encode_record({"type": kind, **record}, relative_file)

    def _relocate_projects(self):
        previous = contained_path(self.root, "projects")
        if not previous.exists():
            return
        destination = default_project_root(self.root)
        if not previous.is_dir() or destination.exists() or destination.is_symlink():
            raise ProjectError(f"Move the old project folder from {previous} to a separate directory before opening OpenCapture.", 409)
        # On a normal upgrade, the previous server has stopped. Rename preserves project bytes and is all-or-nothing.
        previous.rename(destination)

    def _initialize(self, profiles_only, legacy_profiles):
        starter = checked_manifest(contained_path(STARTER, MANIFEST), "profiles/")
        profiles = self.root if profiles_only else contained_path(self.root, "profiles")
        profiles.mkdir(exist_ok=True)
        if not profiles_only:
            contained_path(self.root, "adapters").mkdir(exist_ok=True)

        legacy = contained_path(profiles, "catalog.json")
        if legacy_profiles is not None:
            candidate = Path(legacy_profiles).expanduser().resolve()
            if candidate.is_relative_to(self.root):
                previous = contained_path(candidate, "catalog.json")
                if previous.exists():
                    legacy = previous
        manifest = {"schemaVersion": 1, "algorithm": "sha256", "profileRevision": 1,
                    "profiles": {}, "adapters": {}, "files": {}}
        if legacy.exists():
            self._migrate_profiles(decode_record(read_regular_file(legacy), legacy.name), manifest)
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
            if legacy.exists():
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
                entries[identifier], _ = self._stage(file, contents)

    def _copy_starter(self, starter, file, prefix):
        path, contents = verify_bytes(STARTER, file, starter["files"][file])
        expected = prefix + path.name
        copy = state_path(self.root, expected)
        if not copy.exists():
            write_bytes(copy, contents)
        elif read_regular_file(copy) != contents:
            # Preserve the pre-existing file and index the bundled copy under its content-derived name.
            expected, _ = self._stage(expected, contents)
        return expected

    def _stage(self, file, contents):
        stem, suffix = file.rsplit(".", 1)
        digest = hashlib.sha256(contents).hexdigest()
        relative_file = f"{stem}-{digest}.{suffix}"
        path = state_path(self.root, relative_file)
        if path.exists():
            if read_regular_file(path) != contents:
                raise ProjectError(f"The existing copy of {relative_file} has unexpected contents.", 409)
            return relative_file, False
        write_bytes(path, contents)
        return relative_file, True

    def _remove(self, file):
        try:
            state_path(self.root, file).unlink(missing_ok=True)
        except (OSError, ProjectError) as error:
            LOG.warning("Could not clear the unindexed OpenCapture file %s: %s", file, error)

    def replace(self, manifest, entries, identifier, file, contents):
        """Publish a single change while the caller holds the state lock."""
        previous = entries.get(identifier)
        created = False
        updated = None
        if contents is None:
            del entries[identifier]
        else:
            updated, created = self._stage(file, contents)
            if updated in manifest["files"] and updated != previous:
                raise ProjectError(f"The managed file {updated} is already indexed.", 409)
            entries[identifier] = updated

        retired = (previous,) if previous and previous != updated else ()
        # The manifest is the commit point. Its previous files remain present if publication fails.
        try:
            self.update_manifest(manifest, added=(updated,) if updated else (), removed=retired)
        except Exception:
            if created:
                self._remove(updated)
            raise
        for file in retired:
            self._remove(file)
