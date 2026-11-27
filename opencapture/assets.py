"""Verify the files shipped with the application."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath


def verify_vendor(directory):
    manifest = directory / "manifest.sha256"
    records = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match:
            raise ValueError("Malformed vendor SHA-256 manifest entry.")
        digest, name = match.groups()
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or name in records or name != path.as_posix():
            raise ValueError(f"Unsafe or duplicate vendor asset name: {name}")
        records[name] = digest

    return verify_hashes(directory, manifest, records, "vendor")


def verify_starter(directory):
    manifest = directory / "manifest.json"
    data = json.loads(manifest.read_bytes())
    groups = [*data["profiles"].values(), data["adapters"]]
    records = {}
    for entries in groups:
        for entry in entries.values():
            name = entry["file"]
            if name in records:
                raise ValueError(f"Duplicate starter file: {name}")
            records[name] = entry["sha256"]
    return verify_hashes(directory, manifest, records, "starter", (".pyc", ".pyo", ".pyd"))


def verify_hashes(directory, manifest, records, label, excluded_suffixes=()):
    assets = {
        file.relative_to(directory).as_posix(): file for file in directory.rglob("*")
        if file.is_file() and file != manifest and file.suffix not in excluded_suffixes
    }
    if not records or assets.keys() != records.keys():
        raise ValueError(f"The {label} directory and SHA-256 manifest contain different files.")
    for name, file in assets.items():
        with file.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if digest != records[name]:
            raise ValueError(f"{label.capitalize()} SHA-256 mismatch: {name}")
    return len(assets)


if __name__ == "__main__":
    package = Path(__file__).parent
    vendor = verify_vendor(package / "static" / "vendor")
    starter = verify_starter(package / "defaults")
    print(f"Verified {vendor} vendor files and {starter} starter files.")
