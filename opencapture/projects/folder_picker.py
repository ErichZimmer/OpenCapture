import json
import os
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

from ..validation import ProjectError


def launch_picker(initial, output, title, *, select_file=False):
    executable = Path(sys.executable)
    startup = None

    if os.name == 'nt':
        gui_python = Path(sys.base_prefix) / 'pythonw.exe'
        if gui_python.is_file():
            executable = gui_python

        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1  # SW_SHOWNORMAL, including when Flask has a hidden console.

    script = Path(__file__).with_name('native_directory.py').resolve()
    command = [
        str(executable),
        '-I',
        str(script),
        str(initial),
        title,
    ]

    if select_file:
        command.append('file')

    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.DEVNULL,
        startupinfo=startup,
    )


class DesktopPicker:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}
        self.files = {}
        # A tab may send its cancellation before a slow initial path has finished resolving.
        self.cancelled = deque(maxlen=256)

    def start(self, initial, token, purpose='parent'):
        with self.lock:
            if token in self.cancelled:
                raise ProjectError('The desktop folder picker has closed.', 410)
           
            if token in self.jobs or token in self.files:
                return token

            if any(process.poll() is None for process, _, _, _ in self.jobs.values()):
                raise ProjectError('A picker is already open on the capture host.', 409)

            # A long Unicode path can exceed the capacity of a Windows anonymous pipe.
            output = tempfile.TemporaryFile()
            try:
                if purpose == 'adapter':
                    process = launch_picker(
                        initial, output, 'Choose Adapter File', select_file=True,
                    )
                else:
                    title = 'Load Project' if purpose == 'load' else 'Choose Parent Folder'
                    process = launch_picker(initial, output, title)
            except OSError:
                output.close()
                raise

            timer = threading.Timer(600, self.cancel, args=(token,))
            timer.daemon = True
            self.jobs[token] = (process, output, timer, purpose)
            timer.start()

            return token

    def result(self, token):
        with self.lock:
            if token in self.files:
                path, _ = self.files[token]
                return {'pending': False, 'path': path, 'purpose': 'adapter'}
           
            if token not in self.jobs:
                raise ProjectError('The desktop picker has closed.', 410)

            process, output, timer, purpose = self.jobs[token]
            code = process.poll()
            
            if code is None:
                return {'pending': True}

            del self.jobs[token]
            
            try:
                with output:
                    if code:
                        raise OSError('The desktop picker exited without a result.')

                    output.seek(0)
                    selected = json.load(output)

                if purpose == 'adapter' and selected:
                    self.files[token] = (selected, timer)

                return {'pending': False, 'path': selected, 'purpose': purpose}
            finally:
                if token not in self.files:
                    timer.cancel()

    def selected_file(self, token):
        with self.lock:
            selection = self.files.get(token) if isinstance(token, str) else None
            if selection is None:
                raise ProjectError('Choose an adapter file with Browse.', 410)

            return selection[0]

    def cancel(self, token):
        with self.lock:
            self.cancelled.append(token)
            selection = self.files.pop(token, None)
            if selection:
                selection[1].cancel()

            job = self.jobs.pop(token, None)
            if not job:
                return

            process, output, timer, _ = job
            timer.cancel()

            with output:
                if process.poll() is None:
                    process.kill()
                process.wait()
