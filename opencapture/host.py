"""
Select the capture-host lock shared by discovery, calibration and runs.
"""

import os
import tempfile
from pathlib import Path

from filelock import FileLock

from .project_folders import app_data_root, outside_state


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
