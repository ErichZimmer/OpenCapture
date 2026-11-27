"""Manage the native folder picker independently of the Flask request threads."""

import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from .validation import ProjectError


def launch_picker(initial):
    executable = Path(sys.executable)
    startup = None
    if os.name == "nt":
        gui_python = Path(sys.base_prefix) / "pythonw.exe"
        if gui_python.is_file():
            executable = gui_python
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1  # SW_SHOWNORMAL, including when Flask has a hidden console.
    return subprocess.Popen(
        [str(executable), "-I", str(Path(__file__).with_name("native_directory.py").resolve()), str(initial)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", startupinfo=startup,
    )


class DesktopPicker:
    def __init__(self):
        self.lock = threading.Lock()
        self.token = None
        self.process = None
        self.timer = None

    def start(self, initial):
        with self.lock:
            if self.token is not None:
                raise ProjectError("A folder picker is already open on the capture host.", 409)
            self.process = launch_picker(initial)
            self.token = uuid.uuid4().hex
            # Recover a native window orphaned by a browser or network failure.
            self.timer = threading.Timer(600, self.cancel, args=(self.token,))
            self.timer.daemon = True
            self.timer.start()
            return self.token

    def result(self, token):
        with self.lock:
            if self.token != token:
                raise ProjectError("The desktop folder picker has closed.", 410)
            if self.process.poll() is None:
                return {"pending": True}
            try:
                output, _ = self.process.communicate()
                if self.process.returncode:
                    raise OSError("The desktop folder picker exited without a result.")
                return {"pending": False, "path": json.loads(output)}
            finally:
                self._clear()

    def cancel(self, token):
        with self.lock:
            if self.token == token:
                try:
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.communicate()
                finally:
                    self._clear()

    def _clear(self):
        self.timer.cancel()
        self.token = self.process = self.timer = None
