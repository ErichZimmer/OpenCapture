import math
from dataclasses import dataclass, replace
from fractions import Fraction

from ..adapters.opensync import pulse_buffer
from ..profiles.records import DiodeLaserProfile, FlashlampLaserProfile
from ..validation import CAMERA_OUTPUT_FUNCTIONS, CAMERA_SLOTS, ProjectError

SEQUENCE_PROFILE = 'piv-v1'


def _exact_number(value):
    if isinstance(value, float):
        # Whole settings retain all their integer bits, including above 2⁵³.
        if value.is_integer():
            return int(value)
        return Fraction(str(value))
    return value or 0


def _check_range(label, value, minimum, maximum):
    value = _exact_number(value)
    if minimum is not None and value < _exact_number(minimum):
        raise ProjectError(f'{label} is below the equipment profile minimum.')
    if maximum is not None and value > _exact_number(maximum):
        raise ProjectError(f'{label} exceeds the equipment profile maximum.')


def _validation_period(capture, cameras, laser):
    frequency = capture.repetition_frequency_hz
    minimum = laser.min_frequency_hz
    maximum = laser.max_frequency_hz
    if frequency is not None:
        _check_range('Sample frequency', frequency, minimum, maximum)
    elif capture.sample_count > 1:
        frame_rates = [row.rate_limit for row in cameras]
        if maximum == 0 or 0 in frame_rates:
            message = 'Repeated samples require a positive equipment rate.'
            raise ProjectError(message)

        # All recovery and between-sample spacing constraints ease as
        # the period grows. Test the longest period the laser permits.
        frequency = minimum

    if frequency is None or frequency == 0:
        return None
    return Fraction(1_000_000) / _exact_number(frequency)


@dataclass(frozen=True, slots=True)
class _ShutterWindow:
    earliest_open: int | Fraction
    latest_open: int | Fraction
    earliest_close: int | Fraction
    latest_close: int | Fraction


def _shutter_window(exposure, profile):
    exposure = _exact_number(exposure)
    delay = _exact_number(profile.trigger_delay_us)
    trigger_jitter = _exact_number(profile.trigger_jitter_us)
    exposure_jitter = _exact_number(profile.exposure_jitter_us)
    earliest_open = max(0, delay - trigger_jitter)
    latest_open = delay + trigger_jitter

    return _ShutterWindow(
        earliest_open=earliest_open,
        latest_open=latest_open,
        earliest_close=earliest_open + exposure - exposure_jitter,
        latest_close=latest_open + exposure + exposure_jitter,
    )


def camera_recovery_us(exposure_us, profile):
    window = _shutter_window(exposure_us, profile)
    return window.latest_close + _exact_number(profile.blind_time_us)


def minimum_single_interval_us(exposure_us, profile, timing):
    window = _shutter_window(exposure_us, profile)
    recovered = window.latest_close + _exact_number(profile.blind_time_us)
    gap = _exact_number(timing['minInterframeUs'])
    next_open = window.latest_close + gap
    return max(recovered, next_open - window.earliest_open)


def check_camera_interval(profile, exposure_us, interval_us, depth='Mono8'):
    if interval_us <= _exact_number(profile.trigger_ttl_width_us or 1):
        message = 'Camera trigger TTL width must fit between triggers.'
        raise ProjectError(message)

    timing = profile.timing(depth)
    if interval_us < minimum_single_interval_us(exposure_us, profile, timing):
        message = 'Camera recovery and the shutter gap must fit between triggers.'
        raise ProjectError(message)

    _check_range(
        'Camera frame rate',
        Fraction(1_000_000) / interval_us,
        None,
        timing['maxFrameRateHz'],
    )


def _pair_timing(camera):
    profile = camera.profile
    gap = camera.timing['minInterframeUs']
    if profile.trigger_delay_us is None or gap is None:
        message = (
            'Double Exposure requires trigger delay (triggerDelayUs) and '
            'minimum shutter gap (minInterframeUs) in the camera profile '
            f'for {camera.alias}.'
        )
        raise ProjectError(message)

    return (
        _exact_number(profile.trigger_delay_us),
        _exact_number(camera.exposure_us),
        _exact_number(gap),
    )


def _pair_offsets(cameras, spacing, width):
    timing = _pair_timing(cameras[0])
    if any(_pair_timing(camera) != timing for camera in cameras[1:]):
        message = (
            'Double Exposure requires identical camera trigger delays, '
            'exposures and minimum shutter gaps.'
        )
        raise ProjectError(message)

    delay, exposure, gap = timing
    width = _exact_number(width)
    if spacing < gap + width:
        message = (
            'Interframe time must cover the shutter gap plus the optical '
            f'pulse duration (at least {float(gap + width):g} µs).'
        )
        raise ProjectError(message)

    interval = exposure + gap
    midpoint = delay + exposure + Fraction(gap, 2)
    first = midpoint - Fraction(spacing + width, 2)
    second = first + spacing - interval

    for camera in cameras:
        window = _shutter_window(exposure, camera.profile)
        if (
            first < window.latest_open
            or first + width > window.earliest_close
            or second < window.latest_open
            or (
                camera.shutter_mode == 'single'
                and second + width > window.earliest_close
            )
        ):
            raise ProjectError('The light pulses must fit in every camera exposure.')

        available = interval + window.earliest_open - window.latest_close
        if available < _exact_number(camera.profile.blind_time_us):
            message = (
                f'The shutter gap for {camera.alias} must allow camera '
                'recovery after accounting for jitter.'
            )
            raise ProjectError(message)

    offsets = _recorded_offsets(0, [interval, first, first + spacing])
    if offsets is None:
        raise ProjectError('The Double Exposure offsets cannot be represented.')
    return offsets[0], offsets[1:]


def _check_camera_period(camera, capture, period, interval):
    spacing = _exact_number(interval)
    remaining = period - spacing
    exposure = camera.exposure_us
    profile = camera.profile
    window = _shutter_window(exposure, profile)
    if camera.shutter_mode != 'single':
        if period <= window.latest_open + spacing:
            raise ProjectError('The second exposure must open within the sample period.')
        if capture.sample_count > 1:
            _check_range('PIV pair rate', 1_000_000 / period, None, camera.rate_limit)
        return

    if window.latest_close > remaining:
        raise ProjectError('The exposures exceed the sample period.')
    if capture.sample_count == 1:
        return

    if interval is None:
        check_camera_interval(profile, exposure, remaining, camera.pixel_format)
        return

    if remaining < max(spacing, camera_recovery_us(exposure, profile)):
        raise ProjectError('The camera must finish recovery before the next pair.')

    _check_range(
        'Camera frame rate',
        2_000_000 / period,
        None,
        camera.rate_limit,
    )


def _output_routes(cameras, opensync, pulses):
    outputs = opensync['outputs']
    count = opensync['profile'].output_channels
    if not isinstance(outputs, list) or len(outputs) != count:
        raise ProjectError('Assign every output of the synchronizer profile.')

    routes = {}
    for channel, function in enumerate(outputs, 1):
        if function == 'unassigned':
            continue
        if not isinstance(function, str) or function in routes:
            raise ProjectError('Assign each output function exactly once.')
        routes[function] = channel

    expected = set()
    camera_outputs = []
    for camera in cameras:
        slot = CAMERA_SLOTS.index(camera.alias)
        function = CAMERA_OUTPUT_FUNCTIONS[slot]
        if function not in routes:
            raise ProjectError(f'Missing synchronizer output for {function}.')
        expected.add(function)
        camera_outputs.append(routes[function])

    if isinstance(opensync['laser_profile'], DiodeLaserProfile):
        light = ['diode-1'] * pulses
        expected.add('diode-1')
    else:
        light = ['q-switch-1', 'q-switch-2'][:pulses]
        expected.update(('flashlamp-1', 'q-switch-1'))
        if pulses == 2 or {'flashlamp-2', 'q-switch-2'} & routes.keys():
            expected.update(('flashlamp-2', 'q-switch-2'))

    if routes.keys() != expected:
        message = 'Outputs must match the camera slots and laser profile.'
        raise ProjectError(message)

    return camera_outputs, [routes[function] for function in light]


def _output_widths(laser, count, requested):
    if isinstance(laser, DiodeLaserProfile):
        maximum = laser.max_duration_us
        width = requested
        if width is None:
            default = 1 if maximum is None else min(1, maximum)
            width = laser.min_duration_us or default

        _check_range(
            'Diode pulse duration',
            width,
            laser.min_duration_us,
            maximum,
        )
        durations = [width] * count
    else:
        durations = []
        for oscillator in laser.oscillators[:count]:
            width = oscillator.q_switch_width_us
            durations.append(1 if width is None else width)

    if any(width <= 0 for width in durations):
        raise ProjectError('Set a positive illumination pulse duration.')

    return durations


def _validate_light_timing(capture, laser, outputs, durations, period):
    spacing = capture.interframe_us
    minimum = laser.min_separation_us
    if len(outputs) == 2:
        maximum = laser.max_separation_us
        _check_range('Illumination pulse separation', spacing, minimum, maximum)
        if outputs[0] == outputs[1] and durations[0] >= spacing:
            raise ProjectError('The light output must go low between pulses.')

    repeated = period is not None and capture.sample_count > 1
    oscillators = (
        laser.oscillators if isinstance(laser, FlashlampLaserProfile) else ()
    )
    for oscillator in oscillators[:len(outputs)]:
        width = oscillator.flashlamp_width_us
        if width is None:
            width = 1
        if width <= 0:
            raise ProjectError('Set a positive flashlamp pulse width.')
        if repeated and _exact_number(width) >= period:
            message = 'The flashlamp output must go low before its next pulse.'
            raise ProjectError(message)

    if repeated:
        gap = period - spacing if len(outputs) == 2 else period
        _check_range('Between-sample pulse spacing', gap, minimum, None)
        reuse_gap = gap if outputs[-1] == outputs[0] else period
        if _exact_number(max(durations)) >= reuse_gap:
            raise ProjectError('A light output is still active at its next pulse.')


def _recorded_offsets(start, shifts):
    offsets = []
    for shift in shifts:
        exact = start + shift
        emitted = int(exact) if exact.denominator == 1 else float(exact)
        if _exact_number(emitted) != exact:
            return None
        offsets.append(emitted)

    return offsets


def _light_offsets(spacing, durations, window):
    earliest, close = window
    shifts = [0] if len(durations) == 1 else [0, spacing]
    latest = min(
        close - _exact_number(width) - shift
        for width, shift in zip(durations, shifts)
    )
    if earliest > latest:
        raise ProjectError('The light pulses must fit in every camera exposure.')

    offsets = _recorded_offsets(earliest, shifts)
    if offsets is not None:
        return offsets

    whole = math.ceil(earliest)
    if whole <= latest:
        return [whole + shift for shift in shifts]

    # No whole microsecond fits. The last offset has the coarsest float
    # resolution. Its serialized decimals determine the possible starts.
    # A 15-significant-digit decimal there round-trips at both offsets.
    span = shifts[-1]
    last = float(earliest + span)
    while (start := _exact_number(last) - span) <= latest:
        if start >= earliest:
            offsets = _recorded_offsets(start, shifts)
            if offsets is not None:
                return offsets
        last = math.nextafter(last, math.inf)

    message = 'The pulse offsets cannot be represented inside the exposure.'
    raise ProjectError(message)


def _sample_events(triggers, camera_outputs, offsets, light_outputs, durations):
    lights = {
        offset: (output, width)
        for offset, output, width in zip(offsets, light_outputs, durations)
    }

    events = []
    for offset in sorted(triggers.keys() | lights.keys()):
        role = triggers.get(offset)
        output, duration = lights.get(offset, (None, None))
        events.append(
            {
                'offset_us': offset,
                'camera_outputs': camera_outputs if role is not None else [],
                'frame_role': role,
                'illumination_output': output,
                'illumination_duration_us': duration,
            }
        )

    return events


def plan_sequence(capture, cameras, opensync):
    """
    Derive the nominal events and image ordering for one sample.

    Return the sequence and cameras with their routed outputs and frame
    counts. Invalid equipment timing or routing raises ProjectError.
    """
    mode = capture.mode
    paired = mode == 'double_exposure_ab'
    pulses = 1 if mode == 'single_exposure' else 2
    camera_outputs, light_outputs = _output_routes(cameras, opensync, pulses)

    laser = opensync['laser_profile']
    period = _validation_period(capture, cameras, laser)
    widths = _output_widths(laser, pulses, capture.diode_pulse_duration_us)
    _validate_light_timing(capture, laser, light_outputs, widths, period)

    spacing = capture.interframe_us
    interval = None
    durations = widths
    if paired:
        if isinstance(laser, FlashlampLaserProfile):
            durations = [0, 0]
        interval, offsets = _pair_offsets(cameras, spacing, durations[0])
        triggers = {0: 'A'}
        if any(camera.shutter_mode == 'single' for camera in cameras):
            if any(camera.shutter_mode != 'single' for camera in cameras):
                raise ProjectError('Double Exposure requires matching shutter modes.')
            triggers[interval] = 'B'
    else:
        windows = [
            _shutter_window(camera.exposure_us, camera.profile)
            for camera in cameras
        ]
        window = (
            max(row.latest_open for row in windows),
            min(row.earliest_close for row in windows),
        )
        offsets = _light_offsets(spacing, durations, window)
        triggers = {0: mode}

    if period is not None:
        for camera in cameras:
            _check_camera_period(camera, capture, period, interval)

    events = _sample_events(
        triggers,
        camera_outputs,
        offsets,
        light_outputs,
        durations,
    )
    emitted_pulses = sum(
        event['illumination_output'] is not None for event in events
    )
    if emitted_pulses != pulses:
        message = 'The sequence must emit one edge per illumination pulse.'
        raise ProjectError(message)

    roles = ['A', 'B'] if paired else [mode]
    expected = capture.sample_count * len(roles)
    resolved = [
        replace(camera, synchronizer_output=output, expected_frames=expected)
        for camera, output in zip(cameras, camera_outputs, strict=True)
    ]
    sequence = {
        'profile': SEQUENCE_PROFILE,
        'events_per_sample': events,
        'frame_roles': roles,
        'programmed_ab_spacing_us': interval,
        'programmed_illumination_separation_us': spacing if pulses == 2 else None,
    }
    return sequence, resolved


def camera_only_plan(cameras, outputs, mode, rate, max_width, level, profile):
    timed = mode == 'timed'
    channels = list(dict.fromkeys(row['opensync_output'] for row in cameras))
    events = _sample_events({0: 'single_exposure'}, channels, [], [], [])
    capture = {
        'mode': 'single_exposure',
        'timing': 'free_run' if timed else 'hardware',
        'interframe_us': None,
        'samples': None,
        'repetition_frequency_hz': rate if timed else None,
        'minimum_period_us': max(100, max_width + 10),
        'trigger_delay_us': 0,
        'trigger_skips': 0,
        'warm_up_triggers': 0,
    }
    return {
        'capture': capture,
        'cameras': cameras,
        'opensync': {
            'profile': profile,
            'laser_profile': None,
            'outputs': outputs,
            'trigger': ['disabled' if timed else 'rising'],
            'gate': ['disabled'],
            'output_level': level,
        },
        'sequence': {
            'events_per_sample': events,
            'frame_roles': ['single_exposure'],
        },
    }


@dataclass(frozen=True)
class FiniteWaveform:
    edges: dict
    event_shift_us: float
    end_us: float


def finite_waveform(plan):
    sync = plan['opensync']
    laser = sync['laser_profile']
    sequence = plan['sequence']
    events = sequence['events_per_sample']

    camera_triggers = {}
    for row in plan['cameras']:
        channel = row['opensync_output']
        width = _exact_number(row['profile'].get('triggerTtlWidthUs', 1))
        trigger = (width, row['trigger_edge'])
        if camera_triggers.setdefault(channel, trigger) != trigger:
            message = (
                f'Cameras sharing output {channel} must use the same '
                'trigger TTL width and edge.'
            )
            raise ProjectError(message)

    pulses = {}
    delay = _exact_number(plan['capture']['trigger_delay_us'])
    light_end = 0

    for event in events:
        at = _exact_number(event['offset_us'])
        for channel in event['camera_outputs']:
            width, edge = camera_triggers[channel]
            start = at - width if edge == 'falling' else at
            pulses.setdefault(channel, []).append((start, width))

        light = event['illumination_output']
        if light is None:
            continue

        width = _exact_number(event['illumination_duration_us'])
        light_end = max(light_end, at + width)
        if laser['kind'] == 'flashlamp':
            number = int(sync['outputs'][light - 1][-1])
            oscillator = laser['oscillators'][number - 1]
            full = oscillator['fullPowerDelayUs']
            low = oscillator['lowPowerDelayUs']
            if full is None or low is None:
                message = 'Set the flashlamp power delays in the laser profile.'
                raise ProjectError(message)

            at -= _exact_number(oscillator.get('qSwitchToLightDelayUs'))
            width = _exact_number(oscillator['qSwitchWidthUs']) or 1
            energy = Fraction(plan['capture']['pulse_energy_percent'], 100)
            low = _exact_number(low)
            pump_delay = low + (_exact_number(full) - low) * energy
            lead = math.floor(pump_delay + Fraction(1, 2))
            lamp = sync['outputs'].index(f'flashlamp-{number}') + 1
            lamp_width = _exact_number(oscillator['flashlampWidthUs']) or 1
            pulses.setdefault(lamp, []).append((at - lead, lamp_width))

        pulses.setdefault(light, []).append((at, width))

    first = min(at for output in pulses.values() for at, _ in output)
    if plan['capture']['timing'] == 'hardware':
        if first + delay < 0:
            lead = float(-first)
            message = f'External trigger delay must allow {lead:g} µs of pulse lead.'
            raise ProjectError(message)
        shift = delay
    else:
        shift = -min(0, first)

    edges = {}
    last_end = light_end + shift
    for channel, output in pulses.items():
        times = []
        for at, width in sorted(output):
            rising = at + shift
            falling = rising + width
            if rising < 0 or (times and rising <= times[-1]):
                message = f'Synchronizer output {channel} has overlapping pulses.'
                raise ProjectError(message)

            times.extend((rising, falling))

        seconds = [float(t / 1_000_000) for t in times]
        if channel in camera_triggers and any(
            a >= b for a, b in zip(seconds, seconds[1:])
        ):
            message = f'Camera pulse edges on output {channel} are too close.'
            raise ProjectError(message)

        edges[channel] = seconds
        last_end = max(times[-1], last_end)

    return FiniteWaveform(edges, float(shift), last_end)


def _check_opensync_camera_period(channel, edges, period_s):
    # Match :PULS0:PER in pulse_settings. Each buffer duration is
    # rounded separately, including delays before and between pulses.
    period_us = Fraction(f'{period_s * 1_000_000:.12g}')
    durations = pulse_buffer(channel, edges).split(',')[1::2]
    total_us = sum(Fraction(t.removesuffix('US')) for t in durations)
    if total_us >= period_us:
        message = (
            f'Camera output {channel} must end before the next '
            'OpenSync sample period.'
        )
        raise ProjectError(message)


def synchronizer_config(plan):
    capture = plan['capture']
    sync = plan['opensync']
    waveform = finite_waveform(plan)
    frequency = capture['repetition_frequency_hz']

    if frequency:
        period_us = 1_000_000 / frequency
        if not math.isfinite(period_us):
            raise ProjectError('The sample period is too long to program.')
    else:
        period_us = max(
            math.ceil(waveform.end_us + 1),
            capture.get('minimum_period_us', 0),
        )

    rate = frequency
    if not rate and sync['laser_profile'] and capture['samples'] > 1:
        rate = sync['laser_profile']['minFrequencyHz']

    # The rounded clock period can exceed the exact interval.
    fills_interval = rate and waveform.end_us * _exact_number(rate) >= 1_000_000
    if fills_interval or period_us <= waveform.end_us:
        raise ProjectError('The waveform must fit in the sample period.')

    # Conversion to seconds can erase the gap before the next trigger.
    period_s = period_us / 1_000_000
    channels = {camera['opensync_output'] for camera in plan['cameras']}
    for channel in channels:
        edges = waveform.edges[channel]
        if edges[-1] >= period_s:
            message = f'Camera output {channel} must fit in the sample period.'
            raise ProjectError(message)

        if sync['profile']['adapter'] == 'opensync':
            _check_opensync_camera_period(channel, edges, period_s)

    warm_up = capture['warm_up_triggers'] or 0
    samples = capture['samples'] or 0
    skips = capture['trigger_skips'] or 0
    trigger = next((v for v in sync['trigger'] if v != 'disabled'), None)
    gate = next((v for v in sync['gate'] if v != 'disabled'), None)

    functions = sync['outputs']
    overrides = sync.get('gated', [None] * len(functions))
    gated = [
        role.startswith(('q-switch-', 'diode-')) if override is None
        else override
        for role, override in zip(functions, overrides, strict=True)
    ]
    channel_gate = bool(gate and any(gated))
    levels = sync.get('output_levels')
    if levels is None:
        levels = [sync.get('output_level', 'LVT')] * len(functions)

    clock = {
        'state': False,
        'divider': max(1, math.ceil(period_us / 10_000_000)),
        'period': period_s,
        'bcounter': (samples + warm_up) * (1 + skips),
        'pcounter': 1,
        'ocounter': 0,
        'trigger_mode': 'TRIG' if trigger else 'DIS',
        'trigger_edge': 'FALL' if trigger == 'falling' else 'RIS',
        'gate_mode': 'CHAN' if channel_gate else 'DIS',
        'gate_level': 'LOW' if gate == 'active-low' else 'HIGH',
    }
    for kind in ('trigger', 'gate'):
        voltage_key = f'{kind}_voltages'
        if voltage_key in sync:
            clock[voltage_key] = list(sync[voltage_key])

        inputs = sync[kind]
        active = [i for i, value in enumerate(inputs, 1) if value != 'disabled']
        if active and active != [1]:
            clock[f'{kind}_inputs'] = list(inputs)

    pulses = {}
    for channel in range(1, len(sync['outputs']) + 1):
        edges = waveform.edges.get(channel, [])
        pulse = {
            'state': bool(edges),
            'divider': 1,
            'data': edges,
            'wcounter': warm_up * (1 + skips) + skips,
            'bcounter': samples,
            'pcounter': 1,
            'ocounter': skips,
            'sync': 'T0',
            'output_level': levels[channel - 1],
        }
        if channel_gate:
            pulse['gate_mode'] = 'OUTP' if gated[channel - 1] else 'DIS'
            pulse['gate_level'] = clock['gate_level']

        pulses[f'channel_{channel}'] = pulse

    return clock, pulses
