"""The operator's reusable, revision-checked profile library."""

import re
from pathlib import Path

from .profiles import PROFILE_TYPES, validate_profile
from .store import SAMPLES, contained_path, project_lock, read_record, write_record
from .validation import ProjectError, object_fields


class ProfileLibrary:
    def __init__(self, folder):
        self.folder = Path(folder).expanduser().resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = project_lock(self.folder)
        with self.lock:
            path = contained_path(self.folder, "catalog.json")
            if not path.exists():
                defaults = read_record(SAMPLES / "opensync.json")
                write_record(path, {"revision": 1, **{key: defaults[key] for key in PROFILE_TYPES}})

    def read(self):
        with self.lock:
            value = read_record(contained_path(self.folder, "catalog.json"))
            if not isinstance(value, dict) or type(value.get("revision")) is not int or value["revision"] < 1:
                raise ProjectError("Invalid profile library revision.", 409)
            for category in PROFILE_TYPES:
                records = value.get(category)
                if not isinstance(records, list):
                    raise ProjectError("Invalid profile library.", 409)
                ids = set()
                for record in records:
                    if not isinstance(record, dict) or not isinstance(record.get("id"), str) or record["id"] in ids:
                        raise ProjectError("Invalid or duplicate profile ID.", 409)
                    ids.add(record["id"])
                    validate_profile(category, {k: v for k, v in record.items() if k != "id"}, record["id"])
            return value

    def change(self, category, identifier, body, delete=False):
        if category not in PROFILE_TYPES or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,119}", identifier):
            raise ProjectError("Unknown profile.", 404)
        keys = ("revision",) if delete else ("revision", "profile")
        object_fields(body, keys, keys)
        if type(body["revision"]) is not int or body["revision"] < 1:
            raise ProjectError("A valid profile library revision is required.")
        with self.lock:
            library = self.read()
            records = library[category]
            previous = next((item for item in records if item["id"] == identifier), None)
            updated = None if delete else validate_profile(category, body["profile"], identifier)
            if updated == previous:
                return library
            if body["revision"] != library["revision"]:
                raise ProjectError("Another save changed the profile library. Reopen Profiles to load the latest version.", 409)
            if updated and any(item["id"] != identifier and item["name"].casefold() == updated["name"].casefold()
                               for item in records):
                raise ProjectError("A profile with this name already exists.")
            if previous is None:
                records.append(updated)
            elif delete:
                records.remove(previous)
            else:
                records[records.index(previous)] = updated
            library["revision"] += 1
            write_record(contained_path(self.folder, "catalog.json"), library)
            return library
