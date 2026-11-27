"""Install and maintain the capture host's indexed profile and adapter files."""

import hashlib
import logging
import re
import stat
from pathlib import Path

from .project_folders import storage_lock
from .profiles import PROFILE_CATEGORIES, check_profile_record
from .store import MAX_RECORD_BYTES, contained_path, decode_record, encode_record, project_lock, write_bytes, write_record
from .validation import ProjectError


STARTER = Path(__file__).resolve().parent / "defaults"
MANIFEST = "manifest.json"
PROFILES_MANIFEST = "profiles-manifest.json"
# Converting a legacy catalog adds a filename and digest for every profile.
MAX_MANIFEST_BYTES = 8 * MAX_RECORD_BYTES
LOG = logging.getLogger(__name__)


def checked_manifest(path, profile_prefix):
    contents = read_regular_file(path, limit=MAX_MANIFEST_BYTES)
    value = decode_record(contents, path.name, limit=MAX_MANIFEST_BYTES)
    if (not isinstance(value, dict) or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or type(value.get("profileRevision")) is not int or value["profileRevision"] < 1
            or not isinstance(value.get("profiles"), dict) or set(value["profiles"]) != set(PROFILE_CATEGORIES)
            or not isinstance(value.get("adapters"), dict) or (not profile_prefix and value["adapters"])):
        raise ProjectError("Invalid OpenCapture state manifest.", 409)

    groups = [(entries, profile_prefix, ".json") for entries in value["profiles"].values()]
    groups.append((value["adapters"], "adapters/", ".py"))
    paths = set()
    for entries, prefix, suffix in groups:
        if not isinstance(entries, dict):
            raise ProjectError("Invalid OpenCapture state manifest index.", 409)
        pattern = re.escape(prefix) + r"[a-z0-9][a-z0-9_-]{0,109}" + re.escape(suffix)
        for entry in entries.values():
            if (not isinstance(entry, dict) or not isinstance(entry.get("file"), str)
                    or not re.fullmatch(pattern, entry["file"]) or entry["file"] in paths or entry["file"] == path.name
                    or not isinstance(entry.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
                raise ProjectError("Invalid or duplicate file entry in the OpenCapture state manifest.", 409)
            paths.add(entry["file"])
    return value


def state_path(root, relative_file):
    folder, _, name = relative_file.rpartition("/")
    parent = contained_path(root, folder) if folder else root
    return contained_path(parent, name)


def read_regular_file(path, *, limit=MAX_RECORD_BYTES):
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProjectError(f"{path.name} must be a regular file.", 409)
        with path.open("rb") as source:
            contents = source.read(limit + 1)
    except FileNotFoundError as error:
        raise ProjectError(f"OpenCapture is missing {path.name}.", 409) from error
    if len(contents) > limit:
        raise ProjectError(f"{path.name} exceeds the {limit / MAX_RECORD_BYTES:g} MiB file size limit.", 409)
    return contents


def verified_file(root, entry):
    path = state_path(root, entry["file"])
    contents = read_regular_file(path)
    if hashlib.sha256(contents).hexdigest() != entry["sha256"]:
        raise ProjectError(f"SHA-256 mismatch for {entry['file']}. Restore the managed file before using it.", 409)
    return path, contents


class UserState:
    def __init__(self, root, *, profiles_only=False):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.profile_prefix = "" if profiles_only else "profiles/"
        self.manifest_name = PROFILES_MANIFEST if profiles_only else MANIFEST
        self.lock = storage_lock(self.root / f".{Path(self.manifest_name).stem}.lock")
        with self.lock:
            if not self._manifest_path().exists():
                self._initialize(profiles_only)

    def _manifest_path(self):
        return contained_path(self.root, self.manifest_name)

    def manifest(self):
        return checked_manifest(self._manifest_path(), self.profile_prefix)

    def read(self, entry):
        return verified_file(self.root, entry)

    def profile_file(self, kind, record):
        identifier = re.sub(r"[^a-z0-9_-]+", "-", record["id"].lower())[:24]
        relative_file = f"{self.profile_prefix}{kind}-{identifier}.json"
        return relative_file, encode_record({"type": kind, **record}, relative_file)

    def _initialize(self, profiles_only):
        starter = checked_manifest(contained_path(STARTER, MANIFEST), "profiles/")
        profiles = self.root if profiles_only else contained_path(self.root, "profiles")
        profiles.mkdir(exist_ok=True)
        if not profiles_only:
            contained_path(self.root, "adapters").mkdir(exist_ok=True)

        # A previous release uses a separate lock for catalog.json.
        with project_lock(profiles):
            legacy = contained_path(profiles, "catalog.json")
            manifest = {"schemaVersion": 1, "profileRevision": 1, "profiles": {}, "adapters": {}}
            if legacy.exists():
                self._migrate_profiles(decode_record(read_regular_file(legacy), legacy.name), manifest)
            else:
                for kind, entries in starter["profiles"].items():
                    manifest["profiles"][kind] = {
                        key: self._copy_starter(entry, self.profile_prefix) for key, entry in entries.items()
                    }
            if not profiles_only:
                manifest["adapters"] = {
                    key: self._copy_starter(entry, "adapters/") for key, entry in starter["adapters"].items()
                }
            write_record(self._manifest_path(), manifest, limit=MAX_MANIFEST_BYTES)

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

    def _copy_starter(self, entry, prefix):
        path, contents = verified_file(STARTER, entry)
        expected = prefix + path.name
        copy = state_path(self.root, expected)
        if not copy.exists():
            write_bytes(copy, contents)
        elif read_regular_file(copy) != contents:
            # An unindexed local file may use the starter's name.
            return self._stage(expected, contents)[0]
        return {"file": expected, "sha256": entry["sha256"]}

    def _stage(self, file, contents):
        stem, suffix = file.rsplit(".", 1)
        digest = hashlib.sha256(contents).hexdigest()
        entry = {"file": f"{stem}-{digest}.{suffix}", "sha256": digest}
        path = state_path(self.root, entry["file"])
        if path.exists():
            if read_regular_file(path) != contents:
                raise ProjectError(f"The existing copy of {entry['file']} has unexpected contents.", 409)
            return entry, False
        write_bytes(path, contents)
        return entry, True

    def _remove(self, entry):
        try:
            state_path(self.root, entry["file"]).unlink(missing_ok=True)
        except (OSError, ProjectError) as error:
            LOG.warning("Could not clear the unindexed OpenCapture file %s: %s", entry["file"], error)

    def replace(self, manifest, entries, identifier, file, contents):
        """Publish a single change while the caller holds the manifest lock."""
        previous = entries.get(identifier)
        created = False
        updated = None
        if contents is None:
            del entries[identifier]
        else:
            updated, created = self._stage(file, contents)
            entries[identifier] = updated

        # The manifest is the commit point. Old readers can still read the prior file
        # until the new index is published. Readers and writers take the same lock.
        try:
            write_record(self._manifest_path(), manifest, limit=MAX_MANIFEST_BYTES)
        except Exception:
            if created and updated != previous:
                self._remove(updated)
            raise
        if previous and previous != updated:
            self._remove(previous)
