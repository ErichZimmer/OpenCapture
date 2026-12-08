from dataclasses import dataclass
from typing import ClassVar

from ..validation import DEFAULT_EXPOSURE_US

TimingValue = int | float | None


@dataclass(frozen=True, slots=True)
class CameraProfile:
    id: str
    name: str
    adapter: str
    trigger_input: int | None = None
    trigger_delay_us: TimingValue = None
    trigger_jitter_us: TimingValue = None
    exposure_jitter_us: TimingValue = None
    blind_time_us: TimingValue = None
    min_interframe_us: TimingValue = None
    min_exposure_us: TimingValue = None
    max_exposure_us: TimingValue = None
    max_frame_rate_hz: TimingValue = None
    bit_depth: str | None = None
    bit_depths: tuple[str, ...] | None = None
    min_gain_db: float = 0
    max_gain_db: float = 0
    sensor_binning: bool = False
    default_exposure_us: int = DEFAULT_EXPOSURE_US
    trigger_ttl_width_us: TimingValue = None

    timing_by_depth: dict | None = None
    piv_shutter: bool = False
    fixed_exposures: bool = False
    piv_exposure: dict | None = None

    def measured_margins(self):
        return {
            'triggerJitterUs': self.trigger_jitter_us,
            'exposureJitterUs': self.exposure_jitter_us,
            'blindTimeUs': self.blind_time_us,
        }

    def timing(self, depth):
        if self.timing_by_depth is not None:
            return self.timing_by_depth[depth]

        return {
            'minInterframeUs': self.min_interframe_us,
            'maxFrameRateHz': self.max_frame_rate_hz,
        }

    def as_record(self):
        record = {
            'id': self.id,
            'name': self.name,
            'adapter': self.adapter,
            'minGainDb': self.min_gain_db,
            'maxGainDb': self.max_gain_db,
            'sensorBinning': self.sensor_binning,
            'triggerDelayUs': self.trigger_delay_us,
            'minExposureUs': self.min_exposure_us,
            'maxExposureUs': self.max_exposure_us,
            'defaultExposureUs': self.default_exposure_us,
        }
        if self.timing_by_depth is None:
            record.update(
                minInterframeUs=self.min_interframe_us,
                maxFrameRateHz=self.max_frame_rate_hz,
                **self.measured_margins(),
            )
        else:
            for key, value in self.measured_margins().items():
                if value is not None:
                    record[key] = value
            record['timingByDepth'] = {
                depth: timing.copy() for depth, timing in self.timing_by_depth.items()
            }
            record['pivShutter'] = self.piv_shutter
            if self.piv_shutter:
                record['fixedExposures'] = self.fixed_exposures
            if self.piv_exposure is not None:
                record['pivExposure'] = self.piv_exposure.copy()

        if self.bit_depths is not None:
            record['bitDepths'] = list(self.bit_depths)
        if self.bit_depth is not None:
            record['bitDepth'] = self.bit_depth
        if self.trigger_input is not None:
            record['triggerInput'] = self.trigger_input
        if self.trigger_ttl_width_us is not None:
            record['triggerTtlWidthUs'] = self.trigger_ttl_width_us

        return record


@dataclass(frozen=True, slots=True)
class SynchronizerProfile:
    id: str
    name: str
    adapter: str
    output_channels: int
    external_trigger: bool
    external_gate: bool
    min_internal_rate_hz: TimingValue = None
    max_internal_rate_hz: TimingValue = None
    min_external_rate_hz: TimingValue = None
    max_external_rate_hz: TimingValue = None

    def as_record(self):
        return {
            'id': self.id,
            'name': self.name,
            'adapter': self.adapter,
            'outputChannels': self.output_channels,
            'externalTrigger': self.external_trigger,
            'externalGate': self.external_gate,
            'minInternalRateHz': self.min_internal_rate_hz,
            'maxInternalRateHz': self.max_internal_rate_hz,
            'minExternalRateHz': self.min_external_rate_hz,
            'maxExternalRateHz': self.max_external_rate_hz,
        }


@dataclass(frozen=True, slots=True)
class LegacySynchronizerProfile:
    id: str
    name: str
    settings: dict

    def as_record(self):
        return {**self.settings, 'id': self.id, 'name': self.name}


@dataclass(frozen=True, slots=True)
class OscillatorTiming:
    flashlamp_width_us: TimingValue = None
    q_switch_width_us: TimingValue = None
    q_switch_to_light_delay_us: TimingValue = 0
    full_power_delay_us: TimingValue = None
    low_power_delay_us: TimingValue = None

    def as_record(self):
        return {
            'flashlampWidthUs': self.flashlamp_width_us,
            'qSwitchWidthUs': self.q_switch_width_us,
            'qSwitchToLightDelayUs': self.q_switch_to_light_delay_us,
            'fullPowerDelayUs': self.full_power_delay_us,
            'lowPowerDelayUs': self.low_power_delay_us,
        }


@dataclass(frozen=True, slots=True)
class FlashlampLaserProfile:
    kind: ClassVar[str] = 'flashlamp'
    id: str
    name: str
    oscillators: tuple[OscillatorTiming, OscillatorTiming]
    min_separation_us: TimingValue = None
    max_separation_us: TimingValue = None
    min_frequency_hz: TimingValue = None
    fundamental_frequency_hz: TimingValue = None

    @property
    def max_frequency_hz(self):
        return self.fundamental_frequency_hz

    def as_record(self):
        return {
            'id': self.id,
            'name': self.name,
            'kind': self.kind,
            'minSeparationUs': self.min_separation_us,
            'maxSeparationUs': self.max_separation_us,
            'minFrequencyHz': self.min_frequency_hz,
            'fundamentalFrequencyHz': self.fundamental_frequency_hz,
            'oscillators': [timing.as_record() for timing in self.oscillators],
        }


@dataclass(frozen=True, slots=True)
class DiodeLaserProfile:
    kind: ClassVar[str] = 'diode'
    id: str
    name: str
    min_separation_us: TimingValue = None
    max_separation_us: TimingValue = None
    min_frequency_hz: TimingValue = None
    min_duration_us: TimingValue = None
    max_duration_us: TimingValue = None
    max_frequency_hz: TimingValue = None

    def as_record(self):
        return {
            'id': self.id,
            'name': self.name,
            'kind': self.kind,
            'minSeparationUs': self.min_separation_us,
            'maxSeparationUs': self.max_separation_us,
            'minFrequencyHz': self.min_frequency_hz,
            'minDurationUs': self.min_duration_us,
            'maxDurationUs': self.max_duration_us,
            'maxFrequencyHz': self.max_frequency_hz,
        }
