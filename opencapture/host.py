"""
Share capture-host ownership and track outstanding device operations.
"""

import os
import tempfile
import threading
from concurrent.futures import Future
from pathlib import Path

from filelock import FileLock

from .projects.folders import app_data_root, outside_state


def capture_lock_path(path=None, state_root=None):
    selected = (
        path
        or os.environ.get('OPENCAPTURE_HOST_LOCK')
        or Path(tempfile.gettempdir()) / 'opencapture-acquisition.lock'
    )
    return outside_state(selected, state_root or app_data_root())


def capture_host_lock(path=None):
    return FileLock(
        capture_lock_path(path),
        thread_local=False,
        timeout=0,
        preserve_lock_file=os.name == 'nt',
    )


def start_device_operation(operation, name):
    future = Future()

    def execute():
        try:
            result = operation()
        except Exception as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    worker = threading.Thread(target=execute, name=name)
    try:
        worker.start()
    except RuntimeError as error:
        future.set_exception(error)

    return future
