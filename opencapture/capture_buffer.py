import ctypes
import os

from .validation import ProjectError


MIB = 1024 * 1024


def _available_ram():
    if os.name == 'nt':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ('length', ctypes.c_uint32),
                ('load', ctypes.c_uint32),
                ('total_physical', ctypes.c_uint64),
                ('available_physical', ctypes.c_uint64),
                ('total_page_file', ctypes.c_uint64),
                ('available_page_file', ctypes.c_uint64),
                ('total_virtual', ctypes.c_uint64),
                ('available_virtual', ctypes.c_uint64),
                ('available_extended_virtual', ctypes.c_uint64),
            ]

        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available_physical
        return None

    try:
        pages = os.sysconf('SC_AVPHYS_PAGES')
        page_size = os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError):
        return None

    if pages > 0 and page_size > 0:
        return pages * page_size
    return None


class CaptureBuffer:
    def __init__(self, slots):
        self.frames = {slot: {} for slot in slots}
        available = _available_ram()
        # Leave room for the camera driver, the browser and array metadata.
        self.limit = None if available is None else available * 4 // 5
        self.bytes = 0
        self.count = 0
        self.complete = False
        self.removed = None
        self.pending_write = None
        self.saved = False

    def check_capacity(self, required):
        if self.limit is not None and required > self.limit:
            message = (
                f'RAM capture needs {required / MIB:.0f} MiB. '
                f'The capture memory budget is {self.limit / MIB:.0f} MiB.'
            )
            raise ProjectError(message)

    def append(self, slot, order, frame):
        size = self.bytes + frame.pixels.nbytes
        self.check_capacity(size)
        self.frames[slot][order] = frame
        self.bytes = size
        self.count += 1

    def clear(self):
        for frames in self.frames.values():
            frames.clear()

        self.bytes = 0
        self.count = 0
