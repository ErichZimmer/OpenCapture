from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from threading import Event
from typing import Protocol, Self

import numpy as np
from PIL import Image

DEFAULT_DRAIN_TIMEOUT = 5.0


@dataclass(frozen=True)
class Frame:
    sample: int | None
    role: str | None
    pixels: np.ndarray
    device_frame_id: int | None = None
    device_timestamp_ticks: int | None = None


class StreamEvent(Enum):
    OVERTRIGGER = 'overtrigger'
    OVERFLOW = 'overflow'
    INPUT_GAP = 'input_gap'
    DISCONNECTED = 'disconnected'
    DRAINED = 'drained'


class CameraStream(Protocol):
    """
    Own one camera's frames from arm through close.

    arm() configures the camera and waits for trigger readiness.
    frame_size_bytes() reports the size of one unpacked frame in RAM.
    read() returns an owned Frame, an ordered StreamEvent, or None while
    waiting. Frame.sample counts from one and Frame.role comes from the
    supplied sequence. Use None for an unknown sample or role.
    read_event() reports pending faults even while frame reads are paused.

    finish() seals the input and lets read() deliver the remaining
    buffered frames, then DRAINED. It may return the final exposure
    count. close() releases the device and can be retried after failure.

    Optional hooks include verify_ready() just before synchronizer arm,
    begin_read() for one outstanding asynchronous SDK read, and
    stop_accepting_triggers() to stop exposures without dropping queued
    frames. finish_by(deadline) allows bounded transfer. A stream that
    can confirm frame identity only after comparing final counts sets
    requires_complete_sequence. Multi-camera calibration streams set
    identifies_trigger_edges when they can identify each common trigger.
    """

    slot: str
    serial: str

    def arm(self) -> None: ...

    def frame_size_bytes(self) -> int: ...

    def read_event(self) -> StreamEvent | None: ...

    def read(self) -> Frame | StreamEvent | None: ...

    def finish(self) -> int | None: ...

    def close(self) -> None: ...


class CameraAdapter(ABC):
    """
    Provide one assigned camera's capture stream and calibration session.

    Export the concrete class as camera_adapter from the registered file.
    Each slot receives its own instance. Constructing an adapter or stream
    must leave the camera idle. The controller owns the stream before it
    calls arm() and closes it even after a partially completed arm.
    """

    @classmethod
    @abstractmethod
    def scan(cls) -> tuple[list[dict], list[str]]:
        pass

    @abstractmethod
    def create_stream(
        self,
        assignment: dict,
        roles: Sequence[str],
        cancelled: Event | None = None,
    ) -> CameraStream:
        pass

    @contextmanager
    def open(self, assignment: dict) -> Iterator[Self]:
        try:
            self.connect(assignment)
            yield self
        finally:
            self.close()

    def connect(self, assignment: dict) -> None:
        raise NotImplementedError('This camera adapter does not support calibration.')

    def close(self) -> None:
        pass

    @property
    def exposure_us(self) -> float:
        raise NotImplementedError

    @property
    def exposure_limits(self) -> tuple[float, float]:
        raise NotImplementedError

    @property
    def pixel_format(self) -> str:
        raise NotImplementedError

    def set_exposure(self, exposure_us: float) -> None:
        raise NotImplementedError

    def preview(self) -> Image.Image:
        raise NotImplementedError
