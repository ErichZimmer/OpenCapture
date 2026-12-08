from types import SimpleNamespace

import numpy as np


class ImageBuffer:
    def __init__(self, pixels, frame_id, *, padding=0, offset=0):
        self.payload_type = 1
        self.pixel_format = 0x01080001 if pixels.itemsize == 1 else 0x01100007
        self.height, self.width = pixels.shape
        self.frame_id = frame_id
        self.timestamp = frame_id * 10
        self.pixel_endianness = 1
        self.padding_x = padding
        self.image_offset = offset
        self.raw_buffer = bytearray(offset)
        for row in pixels:
            self.raw_buffer.extend(row.tobytes())
            self.raw_buffer.extend(bytes([255]) * padding)
        self.size_filled = len(self.raw_buffer)
        self.queued = False
        self.parent = SimpleNamespace(queue_buffer=self.recycle)

    def recycle(self, buffer):
        assert buffer is self and not self.queued
        np.frombuffer(self.raw_buffer, dtype=np.uint8).fill(0)
        self.queued = True
