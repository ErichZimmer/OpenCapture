"""Publish verified calibration groups and keep a durable, monotonically numbered index."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from PIL import Image

from .store import contained_path
from .validation import ProjectError


class CalibrationDataset:
    def __init__(self, folder):
        self.folder = folder
        self.index = contained_path(folder, "index.sqlite3")
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS captures (
                number INTEGER PRIMARY KEY AUTOINCREMENT, state TEXT NOT NULL, metadata TEXT)""")
            for parked in folder.glob(".removing_*"):
                suffix = parked.name.removeprefix(".removing_")
                if not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 18:
                    continue
                capture = int(suffix)
                state = db.execute("SELECT state FROM captures WHERE number=?", (capture,)).fetchone()
                if state == ("saved",) and not self._directory(capture).exists():
                    contained_path(folder, parked.name).rename(self._directory(capture))
            # Only the host-lock owner recovers a dataset. An incomplete group never becomes reviewable.
            for number, state in db.execute("SELECT number, state FROM captures WHERE state IN ('writing', 'removing')"):
                self._discard(number, parked=state == "removing")
                db.execute("UPDATE captures SET state='removed' WHERE number=?", (number,))

    def connect(self):
        for suffix in ("-journal", "-wal", "-shm"):
            contained_path(self.folder, self.index.name + suffix)
        return sqlite3.connect(contained_path(self.folder, self.index.name), timeout=5)

    def _directory(self, number):
        return contained_path(self.folder, f"capture_{number:05d}")

    def _discard(self, number, parked=False):
        folder = contained_path(self.folder, f".removing_{number:05d}") if parked else self._directory(number)
        if folder.exists():
            for file in folder.iterdir():
                if re.fullmatch(rf"cam(?:[0-9]|1[01])_cal_{number:05d}\.tiff", file.name):
                    contained_path(folder, file.name).unlink()
            if not any(folder.iterdir()):
                folder.rmdir()

    def groups(self):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT metadata FROM captures WHERE state='saved' ORDER BY number DESC")
            return [json.loads(row[0]) for row in rows]

    def save(self, cameras, frames, trigger_id, z, units, source, mode):
        if set(frames) != {camera["deviceId"] for camera in cameras}:
            raise ProjectError("A camera missed the trigger. The capture group was discarded.", 409)

        with closing(self.connect()) as db:
            with db:
                while True:
                    number = db.execute("INSERT INTO captures(state) VALUES ('writing')").lastrowid
                    folder = self._directory(number)
                    try:
                        folder.mkdir()
                        break
                    except FileExistsError:
                        db.execute("UPDATE captures SET state='removed' WHERE number=?", (number,))
            try:
                group = {"number": number, "triggerId": trigger_id, "mode": mode, "source": source,
                         "capturedAt": datetime.now(timezone.utc).isoformat(), "z": z,
                         "units": units if z is not None else None, "frames": []}
                for camera in cameras:
                    frame = frames[camera["deviceId"]]
                    image = frame["image"]
                    if frame["triggerId"] != trigger_id or image.mode not in ("L", "I;16", "I;16L"):
                        raise ProjectError("The camera frames do not form a verified monochrome trigger group.", 409)
                    filename = f"{camera['slot']}_cal_{number:05d}.tiff"
                    path = contained_path(folder, filename)
                    image.save(path, format="TIFF", compression="raw")
                    with path.open("rb") as source_file, Image.open(source_file) as stored:
                        if stored.size != image.size or stored.tobytes() != image.tobytes():
                            raise OSError(f"TIFF verification failed for {filename}.")

                    group["frames"].append({**camera, "exposureUs": frame["exposureUs"],
                                            "bitDepth": image.info.get("sensorBits", 8 if image.mode == "L" else 16),
                                            "path": path.relative_to(self.folder.parent).as_posix()})
                with db:
                    db.execute("UPDATE captures SET state='saved', metadata=? WHERE number=?",
                               (json.dumps(group, allow_nan=False), number))
                return group
            except Exception:
                self._discard(number)
                with db:
                    db.execute("UPDATE captures SET state='removed' WHERE number=?", (number,))
                raise

    def remove(self, number):
        with closing(self.connect()) as db:
            row = db.execute("SELECT state FROM captures WHERE number=?", (number,)).fetchone()
            if row is None or row[0] == "writing":
                raise ProjectError("Unknown calibration capture.", 404)
            if row[0] == "removed":
                return
            if row[0] == "saved":
                folder = self._directory(number)
                parked = contained_path(self.folder, f".removing_{number:05d}")
                folder.rename(parked)
                try:
                    with db:
                        db.execute("UPDATE captures SET state='removing' WHERE number=?", (number,))
                except Exception:
                    parked.rename(folder)
                    raise
            self._discard(number, parked=True)
            with db:
                db.execute("UPDATE captures SET state='removed' WHERE number=?", (number,))

    def frame(self, number, slot):
        if not re.fullmatch(r"cam(?:[0-9]|1[01])", slot):
            raise ProjectError("Unknown calibration camera.", 404)
        with closing(self.connect()) as db:
            row = db.execute("SELECT metadata FROM captures WHERE number=? AND state='saved'", (number,)).fetchone()
        entry = next((frame for frame in json.loads(row[0])["frames"] if frame["slot"] == slot), None) if row else None
        if entry is None:
            raise ProjectError("This frame is unavailable.", 404)
        path = contained_path(self._directory(number), f"{slot}_cal_{number:05d}.tiff")
        with path.open("rb") as source_file, Image.open(source_file) as image:
            original = image.copy()
        original.info["sensorBits"] = entry.get("bitDepth", 8 if original.mode == "L" else 16)
        return original
