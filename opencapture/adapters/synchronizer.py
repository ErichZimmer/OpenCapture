from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Self


@dataclass(frozen=True)
class SynchronizerCapabilities:
    software_trigger: bool = False
    start_modes: tuple[str, ...] = ('software',)
    min_rate_hz: float | None = None
    max_rate_hz: float | None = None


class SynchronizerOpenError(RuntimeError):
    """
    Retain a partially connected adapter when open and cleanup both fail.
    """

    def __init__(self, adapter, cause, cleanup):
        super().__init__(f'{cause}. Synchronizer cleanup failed: {cleanup}')
        self.adapter = adapter


class SynchronizerAdapter(ABC):
    """
    Implement one vendor's synchronizer session.

    Export the concrete class as synchronizer_adapter in the registered
    Python file. Discovery returns (devices, issues). Each device has a
    stable id, a display name, a serial number and a port or address.

    Open one session per operation with open(device_id). load() accepts
    the clock and per-channel pulse dictionaries and leaves the device
    idle. Report an unsupported optional setting as unapplied in the
    transcript. Raise on other device rejections. Append actual exchanges
    as they occur so a failure preserves the preceding commands and replies.
    """

    def __init__(self, transcript=None):
        self.transcript = [] if transcript is None else transcript
        self.cancelled = None
        self.closed_status = None

    @classmethod
    @abstractmethod
    def scan(cls) -> tuple[list[dict], list[str]]:
        pass

    @classmethod
    def validate_selector(cls, device_id: str) -> None:
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError('Select a synchronizer identified during discovery.')

    @contextmanager
    def open(self, device_id: str) -> Iterator[Self]:
        try:
            self.connect(device_id)
        except BaseException as error:
            try:
                self.closed_status = self.close()
            except Exception as cleanup:
                raise SynchronizerOpenError(self, error, cleanup) from cleanup
            raise

        try:
            yield self
        finally:
            self.closed_status = self.close()

    @abstractmethod
    def connect(self, device_id: str) -> None:
        pass

    @abstractmethod
    def load(self, clock_params: dict, pulse_params: dict) -> None:
        pass

    @abstractmethod
    def arm(self) -> None:
        pass

    @abstractmethod
    def start(self) -> None:
        pass

    @abstractmethod
    def status(self) -> str:
        pass

    @abstractmethod
    def stop(self) -> str | None:
        pass

    @abstractmethod
    def close(self) -> str | None:
        pass

    def capabilities(self, wiring: dict | None = None) -> SynchronizerCapabilities:
        return SynchronizerCapabilities()

    def trigger(self) -> None:
        raise RuntimeError('Software trigger is unavailable on this device.')
