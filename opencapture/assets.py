"""Verify every checked-in vendor asset, including license and provenance files."""

import hashlib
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

    assets = {
        file.relative_to(directory).as_posix(): file
        for file in directory.rglob("*") if file.is_file() and file != manifest
    }
    if not records or assets.keys() != records.keys():
        raise ValueError("The vendor directory and SHA-256 manifest contain different files.")

    for name, file in assets.items():
        with file.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if digest != records[name]:
            raise ValueError(f"Vendor SHA-256 mismatch: {name}")
    return len(assets)


if __name__ == "__main__":
    directory = Path(__file__).parent / "static" / "vendor"
    print(f"Verified {verify_vendor(directory)} vendor files.")
