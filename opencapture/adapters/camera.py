from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from threading import Event
from typing import Protocol, Self

import numpy as np
from PIL import Image

from ..validation import check_sensor_binning

DEFAULT_DRAIN_TIMEOUT = 5.0


def sensor_requested(assignment):
    enabled = assignment.get('sensor_binning', False)
    if enabled is False:
        return False

    profile = assignment.get('profile') or {}
    check_sensor_binning(assignment['alias'], enabled, profile)
    return enabled


@dataclass(frozen=True)
class Frame:
    sample: int | None
    role: str | None
    pixels: np.ndarray
    device_frame_id: int | None = None
    device_timestamp_ticks: int | None = None


def validate_frame_pixels(pixels, pixel_format, roi):
    if not isinstance(pixels, np.ndarray):
        raise ValueError('Supply pixels as a NumPy array.')
    if pixels.ndim != 2 or pixels.size == 0:
        raise ValueError('Supply a nonempty two-dimensional frame.')

    sample_type = np.uint8 if pixel_format == 'Mono8' else np.uint16
    if pixels.dtype.type is not sample_type:
        message = f'{pixel_format} requires {sample_type.__name__} pixels.'
        raise ValueError(message)

    if roi is not None:
        width = roi['xEnd'] - roi['xStart']
        height = roi['yEnd'] - roi['yStart']
        if pixels.shape != (height, width):
            message = f'Region of interest requires {width} × {height} pixels.'
            raise ValueError(message)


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

    While open, configure_output applies binning, format and gain,
    measures effective resolution and applies the ROI. Streams borrow
    that device until closed. Session exit restores temporary settings.
    close() must support retry after incomplete cleanup.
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

    @abstractmethod
    def _check_bit_depth(self, pixel_format: str) -> None:
        """
        Select and verify the requested unpacked output format.
        """

    @abstractmethod
    def _check_resolution(self) -> tuple[int, int]:
        """
        Determine full width and height for the active format.
        """

    @abstractmethod
    def _check_roi(self, roi: dict | None, resolution: tuple) -> None:
        """
        Apply and verify the crop, or the full frame when cleared.
        """

    def _enable_sensor_binning(self):
        raise ValueError('Sensor Binning is unavailable on this adapter.')

    def _check_gain(self, gain_db):
        if gain_db != 0:
            raise ValueError('This adapter does not support manual gain.')

    def _verify_binning(self):
        pass

    def configure_shutter(self, mode):
        """
        Select single, piv_fixed or piv_adjustable on the open device.

        Native-capable adapters implement all supported modes and skip the
        stream exposure override for piv_fixed.
        """
        if mode != 'single':
            raise ValueError('This adapter does not support native PIV shutter.')

    def configure_output(self, assignment):
        slot = assignment['alias']
        sensor = sensor_requested(assignment)
        field = 'Shutter'
        try:
            self.configure_shutter(assignment.get('shutter_mode', 'single'))

            if sensor:
                field = 'Sensor Binning'
                self._enable_sensor_binning()

            field = 'Bit depth'
            self._check_bit_depth(assignment['pixel_format'])

            field = 'Region of interest'
            resolution = self._check_resolution()
            self._check_roi(assignment.get('roi'), resolution)

            field = 'Gain'
            self._check_gain(assignment.get('gain_db', 0))

            if sensor:
                field = 'Sensor Binning'
                self._verify_binning()

            field = 'Bit depth'
            if self.pixel_format != assignment['pixel_format']:
                raise ValueError(f'PixelFormat read back {self.pixel_format}.')
        except Exception as error:
            message = f'{slot} ({assignment["serial"]}) {field}: {error}'
            raise RuntimeError(message) from error

    @contextmanager
    def open(self, assignment: dict) -> Iterator[Self]:
        sensor_requested(assignment)
        try:
            self.connect(assignment)
            yield self
        finally:
            self.close()

    def connect(self, assignment: dict) -> None:
        raise NotImplementedError('Camera sessions are unsupported.')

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
