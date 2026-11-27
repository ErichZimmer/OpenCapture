"""Capture-host project files. Each mutation is an atomic, revision-checked write."""

import errno
import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from copy import deepcopy
from itertools import chain
from pathlib import Path

from filelock import Timeout

from .profiles import PROFILE_TYPES
from .project_folders import (
    browsable_project_path, default_project_root, host_directory, manifest_lock, outside_state,
    project_directories, project_parent, safe_child, storage_lock,
)
from .setup_catalog import DEVICE_TYPES, device_ids, remember_assignment, with_saved_records, workspace_catalog
from .validation import (
    ACQUISITION_DEFAULTS, SETTINGS, ProjectError, acquisition_settings, catalog_index, object_fields, settings_changes,
    validate_cameras, validate_synchronizer,
)


SAMPLES = Path(__file__).parent / "samples"
ROOT = {"id": "projects", "name": "Capture projects"}
DEFAULT_PROJECT = "jet-experiment"
MAX_RECORD_BYTES = 1024 * 1024
STATE_TEMP_PREFIX = ".opencapture-temporary-"
CREATION_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def valid_folder_id(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", value):
        return False
    return not re.fullmatch(r"(?:aux|con|nul|prn|com[1-9]|lpt[1-9])", value)


def contained_path(parent, name):
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise ProjectError("The selected entry is outside the managed project folder.", 403)
    return path


def project_lock(root):
    return storage_lock(root / ".opencapture.lock")


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Project numbers must be finite.")
    return value


def decode_record(contents, name, *, limit=MAX_RECORD_BYTES):
    if len(contents) > limit:
        raise ProjectError(f"{name} exceeds the project file size limit.", 409)
    try:
        return json.loads(contents.decode("utf-8-sig"), parse_float=finite_number, parse_constant=finite_number)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ProjectError(f"Cannot read {name} as JSON.", 409) from exc


def read_record(path):
    try:
        with path.open("rb") as source:
            contents = source.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError as exc:
        raise ProjectError(f"The project is missing {path.name}.", 409) from exc
    return decode_record(contents, path.name)


def encode_record(value, name, *, limit=MAX_RECORD_BYTES):
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    try:
        encoded = text.encode("utf-8")
    except UnicodeError as exc:
        raise ProjectError(f"{name} contains text that cannot be stored as UTF-8.") from exc
    if len(encoded) > limit:
        raise ProjectError(f"Saving these changes would exceed the {limit / MAX_RECORD_BYTES:g} MiB limit for {name}.")
    return encoded


def write_record(path, value, *, limit=MAX_RECORD_BYTES, staging_dir=None):
    write_bytes(path, encode_record(value, path.name, limit=limit), staging_dir=staging_dir)


def write_bytes(path, encoded, *, staging_dir=None):
    prefix = STATE_TEMP_PREFIX if staging_dir is not None else ".write-"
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
            "wb", dir=staging_dir, prefix=prefix, delete=False
        ) as target:
            staged = Path(target.name)
            target.write(encoded)
            target.flush()
            os.fsync(target.fileno())

        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


class ProjectStore:
    def __init__(self, root, library, inventory=None, *, demo=False, state_root=None):
        self.state_root = state_root
        self.root = outside_state(root, state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = project_lock(self.root)
        self.library = library
        self.inventory = inventory
        self.demo = demo

        self.default_definitions = read_record(SAMPLES / "opensync.json")
        if not demo:
            # Live projects keep their own assignment records and share only the default routing choices.
            for category in DEVICE_TYPES + PROFILE_TYPES:
                self.default_definitions[category] = []

        with self.lock:
            if not demo:
                return
            for identifier, name in ((DEFAULT_PROJECT, "Jet experiment"), ("wake-experiment", "Wake experiment")):
                folder = self.root / identifier
                if not folder.exists() and not folder.is_symlink():
                    self._create(identifier, {"name": name}, sample_frames=True)

    def _folder(self, identifier):
        if not valid_folder_id(identifier):
            raise ProjectError("Unknown project.", 404)
        matches = [entry for entry, record in self._locations(identifier) if record["id"] == identifier]
        if len(matches) > 1:
            raise ProjectError("Two project folders have the same project ID.", 409)
        if matches:
            return matches[0]
        folder = contained_path(self.root, identifier)
        if self.demo and folder.is_dir():
            return folder
        raise ProjectError("Unknown project or unavailable project folder.", 404)

    def _saved_locations(self):
        index = contained_path(self.root, ".project-locations.json")
        locations = read_record(index) if index.exists() else {}
        if not isinstance(locations, dict) or any(
            not valid_folder_id(key) or not isinstance(path, str) or "\x00" in path or not Path(path).is_absolute()
            for key, path in locations.items()
        ):
            raise ProjectError("Invalid saved project locations.", 409)
        if self.state_root is not None:
            previous_root = self.state_root / "projects"
            relocated_root = default_project_root(self.state_root)
            for key, value in locations.items():
                if (path := Path(value)).is_relative_to(previous_root):
                    locations[key] = str(relocated_root / path.relative_to(previous_root))
        return locations

    @contextmanager
    def _locked_folder(self, identifier):
        folder = self._folder(identifier)
        with manifest_lock(folder):
            yield folder

    def _locations(self, identifier=None):
        local = ((None, folder) for folder in project_directories(self.root))
        linked = ((key, Path(path)) for key, path in self._saved_locations().items()
                  if identifier is None or key == identifier)
        seen = set()
        for expected, folder in chain(local, linked):
            try:
                folder = outside_state(folder, self.state_root)
                if folder in seen:
                    continue
                with manifest_lock(folder):
                    record = read_record(contained_path(folder, "project.json"))
                if (isinstance(record, dict) and isinstance(record.get("id"), str) and valid_folder_id(record["id"])
                        and (expected is None or expected == record["id"])):
                    seen.add(folder)
                    yield folder, record
            except Timeout:
                raise
            except (OSError, ProjectError, RuntimeError) as error:
                if (self.demo and expected is None and folder.parent == self.root and valid_folder_id(folder.name)
                        and getattr(error, "status", None) != 403):
                    yield folder, {"id": folder.name, "name": folder.name}

    def list_projects(self):
        projects = []
        live_ids = set()
        with self.lock:
            for folder, record in self._locations():
                entry = {"id": record["id"], "name": record.get("name", folder.name)}
                relative = browsable_project_path(self.root, folder)
                if relative is None:
                    entry["projectPath"] = str(folder)
                elif not self.demo or relative != record["id"]:
                    entry["folder"] = relative
                if record.get("setupVersion") == 2:
                    live_ids.add(record["id"])
                projects.append(entry)

        projects.sort(key=lambda entry: str(entry["name"]).casefold())
        initial = DEFAULT_PROJECT if self.demo else next((p["id"] for p in projects if p["id"] in live_ids), None)
        return {"projects": projects, "defaultId": initial, "root": {**ROOT, "path": str(self.root)}, "demo": self.demo}

    def _definitions(self, folder, project):
        legacy = contained_path(folder, "opensync.json")
        if project.get("setupVersion") != 2 or legacy.exists():
            if legacy.exists() and not legacy.is_file():
                raise ProjectError("The project's opensync.json must be a regular file.", 409)
            return read_record(legacy)
        return deepcopy(self.default_definitions)

    def _project_data(self, identifier, folder):
        manifest = contained_path(folder, "project.json")
        if not manifest.is_file():
            raise ProjectError("The project directory must contain a project.json file.", 409)
        project = read_record(manifest)
        if (
            not isinstance(project, dict) or type(project.get("schemaVersion")) is not int
            or project["schemaVersion"] != 1
            or not isinstance(project.get("id"), str) or not valid_folder_id(project["id"])
            or (identifier is not None and project["id"] != identifier) or type(project.get("revision")) is not int
            or project["revision"] < 1 or type(project.get("sampleFrames")) is not bool
        ):
            raise ProjectError("Unsupported or inconsistent project.json.", 409)

        definitions = self._definitions(folder, project)
        try:
            stored = with_saved_records(definitions, project)
            ids = catalog_index(stored)
            settings_changes({key: project[key] for key in SETTINGS})
            if "acquisition" in project:
                acquisition_settings(project["acquisition"])
            validate_synchronizer(project["synchronizer"], ids, allow_legacy_inputs=True)
            validate_cameras(project["cameras"], ids, reading=True)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ProjectError(f"Invalid project.json: {exc}", 409) from exc

        return project, stored

    def _records(self, identifier, folder):
        try:
            project, stored = self._project_data(identifier, folder)
        except ProjectError as error:
            if identifier is not None:
                raise
            raise ProjectError(f"The selected directory does not appear to be an OpenCapture project.\n{folder}\n{error}",
                               error.status) from error

        library = self.library.read()
        inventory = self.inventory.snapshot() if not self.demo else {"issues": []}
        catalog = workspace_catalog(stored, project, library, inventory, self.demo)
        return {"project": project, "opensync": catalog, "profileRevision": library["revision"],
                "projectPath": str(folder), "demo": self.demo, "inventoryIssues": inventory["issues"]}, catalog_index(catalog)

    def load(self, identifier):
        with self.lock, self._locked_folder(identifier) as folder:
            workspace, _ = self._records(identifier, folder)
        return workspace

    def parent(self, value):
        return outside_state(project_parent(self.root, value), self.state_root)

    def open_directory(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ProjectError("Select an OpenCapture project directory.")
        folder = outside_state(host_directory(self.root, value), self.state_root)
        with self.lock:
            with manifest_lock(folder):
                workspace, _ = self._records(None, folder)
            identifier = workspace["project"]["id"]
            known = False
            for other, record in self._locations(identifier):
                if record["id"] != identifier:
                    continue
                if other != folder:
                    raise ProjectError(f"Another project directory already has this project ID: {other}", 409)
                known = True

            locations = self._saved_locations()
            previous = locations.get(identifier)
            if not known or (previous and Path(previous) != folder):
                # A project explicitly reopened after a move may now be discoverable under the default root.
                if known:
                    del locations[identifier]
                else:
                    locations[identifier] = str(folder)
                write_record(contained_path(self.root, ".project-locations.json"), locations)
        return workspace

    def data_path(self, identifier, relative):
        parts = relative.split("/")
        if parts[0] not in ("images", "calibration"):
            raise ProjectError("Choose the project's images or calibration folder.")
        with self.lock:
            path = self._folder(identifier)
            for part in parts:
                path = safe_child(path, part)
            return path

    def files(self, identifier, relative):
        folder = self.data_path(identifier, relative)
        if not folder.exists() and relative in ("images", "calibration"):
            return []
        if not folder.is_dir():
            raise ProjectError("Unknown project folder.", 404)
        entries = []
        for child in folder.iterdir():
            try:
                path = safe_child(folder, child.name)
            except ProjectError:
                continue
            if path.is_dir() or (path.is_file() and path.suffix.lower() in (".tiff", ".tif")):
                entries.append({"name": child.name, "directory": path.is_dir()})
        return sorted(entries, key=lambda entry: (not entry["directory"], entry["name"].casefold()))

    def calibration_folder(self, identifier):
        with self.lock:
            folder = contained_path(self._folder(identifier), "calibration")
            folder.mkdir(exist_ok=True)
            return folder

    def _publish(self, stage, destination, identifier):
        if browsable_project_path(self.root, destination) is not None:
            stage.rename(destination)
            return

        # Record just this project before publishing it, so a restart can find the committed directory.
        index = contained_path(self.root, ".project-locations.json")
        locations = self._saved_locations()
        write_record(index, {**locations, identifier: str(destination)})
        try:
            stage.rename(destination)
        except OSError:
            write_record(index, locations)
            raise

    def _create(self, identifier, settings, sample_frames=False, destination=None):
        project = read_record(SAMPLES / "project.json")
        project.update(settings)
        project.update(id=identifier, revision=1, sampleFrames=sample_frames, acquisition=ACQUISITION_DEFAULTS.copy())
        if not sample_frames:
            project["setupVersion"] = 2
            project["cameras"] = []
            project["synchronizer"] = {"deviceId": None, "profileId": None, "laserProfileId": None,
                                       "outputs": [], "trigger": [], "gate": [], "registrations": []}
            self.library.read()
        destination = destination or self.root / identifier

        # Publish the completed directory in one rename.
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".create-") as staging:
            stage = Path(staging)
            if not sample_frames:
                (stage / "images").mkdir()
                (stage / "calibration").mkdir()
            write_record(stage / "project.json", project)
            if sample_frames:
                write_record(stage / "opensync.json", self.default_definitions)
            self._publish(stage, destination, identifier)
        return self.load(identifier)

    def create(self, body):
        object_fields(body, (*SETTINGS, "rootId", "creationId", "parent"), ("name",))
        if body.get("rootId", ROOT["id"]) != ROOT["id"]:
            raise ProjectError("Choose the capture host's project root.")

        changes = settings_changes({key: body[key] for key in SETTINGS if key in body})
        token = body["creationId"] if "creationId" in body else str(uuid.uuid4())
        if not isinstance(token, str) or not CREATION_UUID.fullmatch(token):
            raise ProjectError("The project creation ID must be a canonical UUID.")

        identifier = "p-" + token.replace("-", "")
        parent = self.parent(body.get("parent", ""))
        parent_key = parent.relative_to(self.root).as_posix() if parent.is_relative_to(self.root) else os.path.normcase(str(parent))
        intent = changes if parent == self.root else {**changes, "parent": parent_key}
        encoded = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        with self.lock:
            exists = any(data["id"] == identifier for _, data in self._locations(identifier))
            if exists:
                workspace = self.load(identifier)
                if workspace["project"].get("creationFingerprint") != fingerprint:
                    name = workspace["project"]["name"]
                    raise ProjectError(
                        f"This draft already created the project {name!r} with different settings. "
                        "Restore the original values and retry, or cancel and open it from Projects → Load Project.",
                        409,
                    )
                return workspace, False

            # Publish the fingerprint and project together so a lost success response can be retried after restart.
            destination = self.root / identifier if self.demo and "parent" not in body else safe_child(parent, changes["name"])
            recorded = self._saved_locations().get(identifier)
            if recorded and Path(recorded) != destination:
                raise ProjectError("This draft already belongs to a project in another folder.", 409)
            if destination.exists():
                raise ProjectError("A folder with this project name already exists in the selected parent.", 409)
            workspace = self._create(identifier, {**changes, "creationFingerprint": fingerprint}, destination=destination)
            return workspace, True

    def update(self, identifier, section, body):
        if section not in ("settings", "acquisition", "synchronizer", "cameras"):
            raise ProjectError("Unknown project operation.", 404)
        object_fields(body, ("revision", section, "profileRevision"), ("revision", section))
        if type(body["revision"]) is not int or body["revision"] < 1:
            raise ProjectError("A valid project revision is required.")

        # The selected directory can also be opened by an instance with a different capture root.
        with self.lock, self._locked_folder(identifier) as folder:
            workspace, ids = self._records(identifier, folder)
            project = workspace["project"]
            if body["revision"] != project["revision"]:
                raise ProjectError("Another save changed this project. Reopen it to load the latest revision.", 409)

            changes = body[section]
            if section == "settings":
                settings = settings_changes(changes)
                requested_layout = settings.pop("imageLayout", None)
                if requested_layout is not None and requested_layout != project["imageLayout"].strip():
                    raise ProjectError("Image layout can only be set when creating a project.")
                project.update(settings)
            elif section == "acquisition":
                project["acquisition"] = acquisition_settings(changes)
            else:
                if "profileRevision" in body and (type(body["profileRevision"]) is not int
                        or body["profileRevision"] != workspace["profileRevision"]):
                    raise ProjectError("The profile library changed. Reopen the assignment to load the latest profiles.", 409)
                registration_only = False
                if section == "synchronizer":
                    registration_only = isinstance(changes, dict) and changes.keys() == {"deviceId", "registrations"}
                    if registration_only:
                        if changes["deviceId"] is not None and changes["deviceId"] != project[section]["deviceId"]:
                            raise ProjectError("Select a synchronizer with a complete assignment.")
                        # Preserve the saved channel plan, including valid legacy input representations.
                        changes = {**project[section], **changes}
                    if registration_only:
                        stored = self._definitions(folder, project)
                        frozen = with_saved_records(stored, project)
                        ids["profiles"].update({p["id"]: p for p in frozen["profiles"] if p["id"] == changes["profileId"]})
                    validate_synchronizer(changes, ids, allow_legacy_inputs=registration_only)
                else:
                    validate_cameras(changes, ids)
                category = "devices" if section == "synchronizer" else "cameraDevices"
                added = device_ids({**project, section: changes})[category] - device_ids(project)[category]
                if added and not self.demo:
                    self.inventory.snapshot(refresh=True)
                    fresh, fresh_ids = self._records(identifier, folder)
                    if fresh["profileRevision"] != workspace["profileRevision"]:
                        raise ProjectError("The profile library changed during discovery. Reopen the assignment.", 409)
                    if any(not fresh_ids[category].get(key, {}).get("connected") for key in added):
                        raise ProjectError("Refresh and select a connected device before making a new assignment.", 409)
                    workspace["opensync"][category] = fresh["opensync"][category]
                assigned = changes if section == "cameras" else changes["registrations"]
                previous = project["cameras"] if section == "cameras" else project["synchronizer"]["registrations"]
                profile_kind = "cameraProfiles" if section == "cameras" else "profiles"
                retained = {(row["deviceId"], row["profileId"]) for row in previous}
                archived = {record["id"] for record in workspace["opensync"][profile_kind] if record.get("archived")}
                for row in assigned:
                    if (row["profileId"] in archived and
                            (row["deviceId"], row["profileId"]) not in retained):
                        raise ProjectError("Choose a current shared profile for a new assignment.")
                project[section] = changes
                if not self.demo or project.get("setupVersion") == 2 or workspace["profileRevision"] > 1:
                    catalog = {**workspace["opensync"], "profiles": list(ids["profiles"].values())}
                    remember_assignment(project, section, catalog, registration_only=registration_only)

            project["revision"] += 1
            path = contained_path(folder, "project.json")
            write_record(path, project)
            return self._records(identifier, folder)[0]
