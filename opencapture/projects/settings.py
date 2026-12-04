from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AcquisitionSettings:
    exposure_us: int = 300
    interframe_us: int | None = 60
    pulse_energy_percent: int = 25
    sample_count: int = 100
    trigger_mode: str = 'free'
    repetition_frequency_hz: int | float | None = None
    trigger_skips: int | None = None
    trigger_delay_us: int | float | None = None
    warm_up_triggers: int | None = None
    mode: str = 'double_exposure_ab'
    on_overtrigger: str = 'stop'
    keep_incomplete_capture: bool = False
    save_tiffs: bool = True
    send_live: bool = False
    start: str = 'software'

    @classmethod
    def from_record(cls, record):
        return cls(
            exposure_us=record['exposureUs'],
            interframe_us=record['interframeUs'],
            pulse_energy_percent=record['pulseEnergyPercent'],
            sample_count=record['sampleCount'],
            trigger_mode=record['triggerMode'],
            repetition_frequency_hz=record['repetitionFrequencyHz'],
            trigger_skips=record['triggerSkips'],
            trigger_delay_us=record['triggerDelayUs'],
            warm_up_triggers=record['warmUpTriggers'],
            mode=record['mode'],
            start=record.get('start', 'software'),
            save_tiffs=record['saveTiffs'],
            send_live=record['sendLive'],
            on_overtrigger=record.get('onOvertrigger', 'stop'),
            keep_incomplete_capture=record.get('keepIncompleteCapture', False),
        )

    def as_record(self):
        return {
            'exposureUs': self.exposure_us,
            'interframeUs': self.interframe_us,
            'pulseEnergyPercent': self.pulse_energy_percent,
            'sampleCount': self.sample_count,
            'triggerMode': self.trigger_mode,
            'repetitionFrequencyHz': self.repetition_frequency_hz,
            'triggerSkips': self.trigger_skips,
            'triggerDelayUs': self.trigger_delay_us,
            'warmUpTriggers': self.warm_up_triggers,
            'mode': self.mode,
            'start': self.start,
            'onOvertrigger': self.on_overtrigger,
            'keepIncompleteCapture': self.keep_incomplete_capture,
            'saveTiffs': self.save_tiffs,
            'sendLive': self.send_live,
        }

    def as_capture(self, start, *, include_energy):
        timing = 'free_run' if self.trigger_mode == 'free' else 'hardware'
        capture = {
            'mode': self.mode,
            'samples': self.sample_count,
            'timing': timing,
            'start': start,
            'interframe_us': self.interframe_us,
            'repetition_frequency_hz': self.repetition_frequency_hz,
            'trigger_skips': self.trigger_skips,
            'trigger_delay_us': self.trigger_delay_us,
            'warm_up_triggers': self.warm_up_triggers,
            'on_overtrigger': self.on_overtrigger,
            'keep_incomplete_capture': self.keep_incomplete_capture,
            'save_tiffs': self.save_tiffs,
        }
        if include_energy:
            capture['pulse_energy_percent'] = self.pulse_energy_percent

        return capture
