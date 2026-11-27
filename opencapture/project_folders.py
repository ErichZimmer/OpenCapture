"""Capture-host folder browsing and portable project lookup inside the configured root."""

import os
import re
from pathlib import Path, PureWindowsPath

from .validation import ProjectError


def folder_part(name):
    if (not isinstance(name, str) or not name.strip() or name.startswith(".") or name.endswith((" ", "."))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or PureWindowsPath(name).is_reserved()
            or len(name) > 120):
        raise ProjectError("Choose a valid folder name.")
    return name


def safe_child(parent, name):
    folder_part(name)
    candidate = parent / name
    if candidate.is_symlink() or candidate.resolve() != candidate:
        raise ProjectError("The selected folder is outside the capture root.", 403)
    return candidate


def choose_parent(root, relative):
    if not isinstance(relative, str):
        raise ProjectError("Choose a capture-host parent folder.")
    path = root
    for part in relative.split("/") if relative else ():
        path = safe_child(path, part)
        if not path.is_dir() or (path / "project.json").exists():
            raise ProjectError("Choose an existing folder outside a project.")
    return path


def child_folders(root, relative):
    parent = choose_parent(root, relative)
    children = []
    for child in parent.iterdir():
        try:
            safe = safe_child(parent, child.name)
            if safe.is_dir() and not (safe / "project.json").exists():
                children.append(child.name)
        except (OSError, ProjectError):
            continue
    return {"path": relative, "folders": sorted(children, key=str.casefold)}


def project_directories(root):
    for parent, children, files in os.walk(root):
        folder = Path(parent)
        if folder != root and "project.json" in files:
            children.clear()
            yield folder
            continue
        allowed = []
        for name in children:
            try:
                safe_child(folder, name)
                allowed.append(name)
            except (OSError, ProjectError):
                continue
        children[:] = allowed
