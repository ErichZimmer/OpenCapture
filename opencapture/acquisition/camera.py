from dataclasses import dataclass

from ..profiles.definitions import parse_profile_record
from ..profiles.records import CameraProfile


@dataclass(frozen=True, slots=True)
class ResolvedCamera:
    alias: str
    serial: str
    profile: CameraProfile
    pixel_format: str
    exposure_us: int | float
    trigger_input: str
    trigger_edge: str
    device_id: str | None = None
    synchronizer_output: int | None = None
    expected_frames: int = 0
    roi: dict | None = None
    gain_db: float = 0
    sensor_binning: bool = False
    shutter_mode: str = 'single'

    @property
    def timing(self):
        return self.profile.timing(self.pixel_format)

    @property
    def rate_limit(self):
        if self.shutter_mode == 'single':
            return self.timing['maxFrameRateHz']
        return self.timing['maxPivRateHz']

    @classmethod
    def from_record(cls, record):
        return cls(
            alias=record['alias'],
            serial=record['serial'],
            profile=parse_profile_record('cameraProfiles', record['profile']),
            pixel_format=record['pixel_format'],
            gain_db=record.get('gain_db', 0),
            sensor_binning=record.get('sensor_binning', False),
            exposure_us=record['exposure_us'],
            trigger_input=record['trigger_input'],
            trigger_edge=record['trigger_edge'],
            shutter_mode=record.get('shutter_mode', 'single'),
            roi=record.get('roi'),
            device_id=record.get('device_id'),
            synchronizer_output=record['opensync_output'],
            expected_frames=record['expected_frames'],
        )

    def as_record(self):
        record = {
            'alias': self.alias,
            'serial': self.serial,
            'profile': self.profile.as_record(),
            'pixel_format': self.pixel_format,
            'gain_db': self.gain_db,
            'sensor_binning': self.sensor_binning,
            'exposure_us': self.exposure_us,
            'trigger_input': self.trigger_input,
            'trigger_edge': self.trigger_edge,
            'opensync_output': self.synchronizer_output,
            'expected_frames': self.expected_frames,
        }
        if self.profile.piv_shutter:
            record['shutter_mode'] = self.shutter_mode
        if self.roi is not None:
            record['roi'] = self.roi.copy()
        if self.device_id is not None:
            record['device_id'] = self.device_id

        return record
