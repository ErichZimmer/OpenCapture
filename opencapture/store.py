"""Capture-host project files. Each mutation is an atomic, revision-checked write."""

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import uuid
from copy import deepcopy
from pathlib import Path

from filelock import FileLock

from .profiles import PROFILE_TYPES
from .project_folders import choose_parent, folder_part, project_directories, safe_child
from .setup_catalog import DEVICE_TYPES, device_ids, remember_assignment, with_saved_records, workspace_catalog
from .validation import (
    SETTINGS, ProjectError, catalog_index, object_fields, settings_changes,
    validate_cameras, validate_synchronizer,
)


SAMPLES = Path(__file__).parent / "samples"
ROOT = {"id": "projects", "name": "Capture projects"}
DEFAULT_PROJECT = "jet-experiment"
MAX_RECORD_BYTES = 1024 * 1024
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
    path = root / ".opencapture.lock"
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        pass
    else:
        attributes = getattr(metadata, "st_file_attributes", 0)
        if not stat.S_ISREG(metadata.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProjectError("The capture-root lock must be a regular file.", 403)

    # The parent is canonical. Keep the Windows lock file in place across unlocks
    # so an instance starting concurrently never has to resolve a delete-pending name.
    return FileLock(path, timeout=5, preserve_lock_file=os.name == "nt")


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Project numbers must be finite.")
    return value


def read_record(path):
    try:
        with path.open("rb") as source:
            contents = source.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError as exc:
        raise ProjectError(f"The project is missing {path.name}.", 409) from exc
    if len(contents) > MAX_RECORD_BYTES:
        raise ProjectError(f"{path.name} exceeds the project file size limit.", 409)

    try:
        return json.loads(contents.decode("utf-8-sig"), parse_float=finite_number, parse_constant=finite_number)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ProjectError(f"Cannot read {path.name} as JSON.", 409) from exc


def write_record(path, value):
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    try:
        encoded = text.encode("utf-8")
    except UnicodeError as exc:
        raise ProjectError(f"{path.name} contains text that cannot be stored as UTF-8.") from exc
    if len(encoded) > MAX_RECORD_BYTES:
        raise ProjectError(f"Saving these changes would exceed the 1 MiB limit for {path.name}.")

    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=path.parent, prefix=".write-", delete=False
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
    def __init__(self, root, library, inventory=None, *, demo=False):
        self.root = Path(root).expanduser().resolve()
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
        folder = contained_path(self.root, identifier)
        if not self.demo:
            matches = [entry for entry, record in self._locations() if record.get("id") == identifier]
            if len(matches) > 1:
                raise ProjectError("Two project folders have the same project ID.", 409)
            if matches:
                return matches[0]
            raise ProjectError("Unknown project.", 404)
        if not folder.is_dir():
            raise ProjectError("Unknown project.", 404)
        return folder

    def _locations(self):
        for folder in project_directories(self.root):
            try:
                record = read_record(contained_path(folder, "project.json"))
                if isinstance(record, dict) and isinstance(record.get("id"), str) and valid_folder_id(record["id"]):
                    yield folder, record
            except (OSError, ProjectError):
                continue

    def list_projects(self):
        if not self.demo:
            with self.lock:
                locations = list(self._locations())
                projects = [{"id": data["id"], "name": data.get("name", folder.name),
                             "folder": folder.relative_to(self.root).as_posix()} for folder, data in locations]
                live_ids = {data["id"] for _, data in locations if data.get("setupVersion") == 2}
            projects.sort(key=lambda entry: str(entry["name"]).casefold())
            initial = next((entry["id"] for entry in projects if entry["id"] in live_ids), None)
            return {"projects": projects, "defaultId": initial,
                    "root": {**ROOT, "path": str(self.root)}, "demo": False}
        projects = []
        for folder in self.root.iterdir():
            if not valid_folder_id(folder.name):
                continue

            # An open read handle prevents atomic replacement on Windows. Release the lock between entries.
            with self.lock:
                try:
                    folder = contained_path(self.root, folder.name)
                    if not folder.is_dir():
                        continue
                    project_path = contained_path(folder, "project.json")
                    if not project_path.is_file():
                        continue
                    project = read_record(project_path)
                    name = project.get("name") if isinstance(project, dict) else None
                except ProjectError as error:
                    if error.status == 403:
                        continue
                    name = None
                except OSError:
                    # Preserve access to other projects; opening this entry reports its storage error.
                    name = None

            projects.append({"id": folder.name, "name": name if isinstance(name, str) else folder.name})

        return {"projects": sorted(projects, key=lambda item: item["name"].casefold()),
                "defaultId": DEFAULT_PROJECT, "root": ROOT, "demo": True}

    def _definitions(self, folder, project):
        legacy = contained_path(folder, "opensync.json")
        if project.get("setupVersion") != 2 or legacy.exists():
            return read_record(legacy)
        return deepcopy(self.default_definitions)

    def _records(self, identifier):
        folder = self._folder(identifier)
        project = read_record(contained_path(folder, "project.json"))
        if (
            not isinstance(project, dict) or type(project.get("schemaVersion")) is not int
            or project["schemaVersion"] != 1
            or project.get("id") != identifier or type(project.get("revision")) is not int
            or project["revision"] < 1 or type(project.get("sampleFrames")) is not bool
        ):
            raise ProjectError("Unsupported or inconsistent project.json.", 409)

        definitions = self._definitions(folder, project)
        try:
            stored = with_saved_records(definitions, project)
            ids = catalog_index(stored)
            settings_changes({key: project[key] for key in SETTINGS})
            validate_synchronizer(project["synchronizer"], ids, allow_legacy_inputs=True)
            validate_cameras(project["cameras"], ids, reading=True)
        except (ProjectError, KeyError, TypeError, AttributeError) as exc:
            raise ProjectError(f"Invalid project.json: {exc}", 409) from exc

        library = self.library.read()
        inventory = self.inventory.snapshot() if not self.demo else {"issues": []}
        catalog = workspace_catalog(stored, project, library, inventory, self.demo)
        return {"project": project, "opensync": catalog, "profileRevision": library["revision"],
                "projectPath": str(folder), "demo": self.demo, "inventoryIssues": inventory["issues"]}, catalog_index(catalog)

    def load(self, identifier):
        with self.lock:
            workspace, _ = self._records(identifier)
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

    def _create(self, identifier, settings, sample_frames=False, destination=None):
        project = read_record(SAMPLES / "project.json")
        project.update(settings)
        project.update(id=identifier, revision=1, sampleFrames=sample_frames)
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
            if not self.demo:
                (stage / "images").mkdir()
                (stage / "calibration").mkdir()
            write_record(stage / "project.json", project)
            if sample_frames:
                write_record(stage / "opensync.json", self.default_definitions)
            stage.rename(destination)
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
        parent = body.get("parent", "")
        intent = {**changes, "parent": parent} if parent else changes
        encoded = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        with self.lock:
            exists = (contained_path(self.root, identifier).exists() if self.demo else
                      any(data["id"] == identifier for _, data in self._locations()))
            if exists:
                workspace, _ = self._records(identifier)
                if workspace["project"].get("creationFingerprint") != fingerprint:
                    name = workspace["project"]["name"]
                    raise ProjectError(
                        f"This draft already created the project {name!r} with different settings. "
                        "Restore the original values and retry, or cancel and open it from Projects → Load Project.",
                        409,
                    )
                return workspace, False

            # Publish the fingerprint and project together so a lost success response can be retried after restart.
            destination = None
            if not self.demo:
                destination = safe_child(choose_parent(self.root, parent), folder_part(changes["name"]))
                if destination.exists():
                    raise ProjectError("A folder with this project name already exists in the selected parent.", 409)
            workspace = self._create(identifier, {**changes, "creationFingerprint": fingerprint}, destination=destination)
            return workspace, True

    def update(self, identifier, section, body):
        if section not in ("settings", "synchronizer", "cameras"):
            raise ProjectError("Unknown project operation.", 404)
        object_fields(body, ("revision", section, "profileRevision"), ("revision", section))
        if type(body["revision"]) is not int or body["revision"] < 1:
            raise ProjectError("A valid project revision is required.")

        with self.lock:
            workspace, ids = self._records(identifier)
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
                        stored = self._definitions(self._folder(identifier), project)
                        frozen = with_saved_records(stored, project)
                        ids["profiles"].update({p["id"]: p for p in frozen["profiles"] if p["id"] == changes["profileId"]})
                    validate_synchronizer(changes, ids, allow_legacy_inputs=registration_only)
                else:
                    validate_cameras(changes, ids)
                category = "devices" if section == "synchronizer" else "cameraDevices"
                added = device_ids({**project, section: changes})[category] - device_ids(project)[category]
                if added and not self.demo:
                    self.inventory.snapshot(refresh=True)
                    fresh, fresh_ids = self._records(identifier)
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
            path = contained_path(self._folder(identifier), "project.json")
            write_record(path, project)
            return self._records(identifier)[0]
