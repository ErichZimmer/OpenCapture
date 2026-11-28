from fractions import Fraction

from .validation import CAMERA_OUTPUT_FUNCTIONS, CAMERA_SLOTS, ProjectError

SEQUENCE_PROFILE = 'piv-v1'


def _exact_number(value):
    # Compare decimal profile values and derived trigger intervals exactly.
    if isinstance(value, float):
        return Fraction(str(value))
    return value or 0


def _check_range(label, value, minimum, maximum):
    value = _exact_number(value)
    if minimum is not None and value < _exact_number(minimum):
        raise ProjectError(f'{label} is below the equipment profile minimum.')
    if maximum is not None and value > _exact_number(maximum):
        raise ProjectError(f'{label} exceeds the equipment profile maximum.')


def _validation_period(capture, cameras, laser):
    frequency = capture['repetition_frequency_hz']
    minimum = laser['minFrequencyHz']
    maximum = laser.get('maxFrequencyHz', laser.get('fundamentalFrequencyHz'))
    if frequency is not None:
        _check_range('Sample frequency', frequency, minimum, maximum)
    elif capture['samples'] > 1:
        frame_rates = [row['profile']['maxFrameRateHz'] for row in cameras]
        if maximum == 0 or 0 in frame_rates:
            message = 'Repeated samples require a positive equipment rate.'
            raise ProjectError(message)

        # All recovery and between-sample spacing constraints ease as
        # the period grows. Test the longest period the laser permits.
        frequency = minimum

    if frequency is None or frequency == 0:
        return None
    return Fraction(1_000_000) / _exact_number(frequency)


def _exposure_window(camera, capture, period):
    profile = camera['profile']
    exposure = camera['exposure_us']
    _check_range(
        'Exposure',
        exposure,
        profile['minExposureUs'],
        profile['maxExposureUs'],
    )

    delay = _exact_number(profile['triggerDelayUs'])
    trigger_jitter = _exact_number(profile['triggerJitterUs'])
    exposure_jitter = _exact_number(profile['exposureJitterUs'])
    latest_open = delay + trigger_jitter
    earliest_close = max(0, delay - trigger_jitter) + exposure - exposure_jitter
    latest_close = latest_open + exposure + exposure_jitter

    paired = capture['mode'] == 'double_exposure_ab'
    last_trigger = capture['interframe_us'] if paired else 0
    intervals = [last_trigger] if paired else []
    if period is not None:
        if last_trigger + latest_close > period:
            raise ProjectError('The exposures exceed the sample period.')
        if capture['samples'] > 1:
            intervals.append(period - last_trigger)

    if intervals:
        shortest = min(intervals)
        ready = latest_close + _exact_number(profile['blindTimeUs'])
        if shortest < ready:
            message = 'The camera must finish recovery before its next trigger.'
            raise ProjectError(message)

        minimum = profile['minInterframeUs']
        _check_range('Camera trigger spacing', shortest, minimum, None)
        _check_range(
            'Camera frame rate',
            Fraction(1_000_000) / shortest,
            None,
            profile['maxFrameRateHz'],
        )

    return latest_open, earliest_close


def _output_routes(cameras, opensync, pulses):
    outputs = opensync['outputs']
    count = opensync['profile']['outputChannels']
    if not isinstance(outputs, list) or len(outputs) != count:
        raise ProjectError('Assign every output of the OpenSync profile.')

    routes = {}
    for channel, function in enumerate(outputs, 1):
        if function == 'unassigned':
            continue
        if not isinstance(function, str) or function in routes:
            raise ProjectError('Assign each output function exactly once.')
        routes[function] = channel

    expected = set()
    for camera in cameras:
        slot = CAMERA_SLOTS.index(camera['alias'])
        function = CAMERA_OUTPUT_FUNCTIONS[slot]
        if function not in routes:
            raise ProjectError(f'Missing OpenSync output for {function}.')
        expected.add(function)
        camera['opensync_output'] = routes[function]

    if opensync['laser_profile']['kind'] == 'diode':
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

    return [routes[function] for function in light]


def _pulse_durations(laser, count):
    if laser['kind'] == 'diode':
        maximum = laser['maxDurationUs']
        default = 1 if maximum is None else min(1, maximum)
        durations = [laser['minDurationUs'] or default] * count
    else:
        durations = []
        for oscillator in laser['oscillators'][:count]:
            width = oscillator['qSwitchWidthUs']
            durations.append(1 if width is None else width)

    if any(width <= 0 for width in durations):
        raise ProjectError('Set a positive illumination pulse duration.')

    return durations


def _validate_light_timing(capture, laser, outputs, durations, period):
    spacing = capture['interframe_us']
    minimum = laser['minSeparationUs']
    if len(outputs) == 2:
        maximum = laser['maxSeparationUs']
        _check_range('Illumination pulse separation', spacing, minimum, maximum)
        if outputs[0] == outputs[1] and durations[0] >= spacing:
            raise ProjectError('The light output must go low between pulses.')

    repeated = period is not None and capture['samples'] > 1
    for oscillator in laser.get('oscillators', [])[: len(outputs)]:
        width = oscillator['flashlampWidthUs']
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


def _pulse_offset(first, spacing):
    offset = first + spacing
    if offset.denominator == 1:
        return int(offset)

    # Fractional offsets are emitted as JSON decimals. Compare the two
    # serialized values in the same units as the equipment profiles.
    emitted = float(offset)
    separation = _exact_number(emitted) - _exact_number(float(first))
    if separation != spacing:
        message = 'The pulse offsets cannot represent the programmed spacing.'
        raise ProjectError(message)

    return emitted


def _sample_events(capture, cameras, light_outputs, durations, window):
    paired = capture['mode'] == 'double_exposure_ab'
    spacing = capture['interframe_us']
    triggers = {0: 'A', spacing: 'B'} if paired else {0: capture['mode']}
    camera_outputs = [camera['opensync_output'] for camera in cameras]

    shutter_open, shutter_close = window
    lights = {}
    for index, output in enumerate(light_outputs):
        offset = spacing if index else 0
        pulse_start = _pulse_offset(shutter_open, offset)

        trigger_offset = offset if paired else 0
        relative_start = _exact_number(pulse_start) - trigger_offset
        relative_end = relative_start + _exact_number(durations[index])
        if relative_start < shutter_open or relative_end > shutter_close:
            message = 'The light pulses must fit in every camera exposure.'
            raise ProjectError(message)

        lights[pulse_start] = output, durations[index]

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

    Supply validated capture settings, camera records and an OpenSync setup
    with resolved profiles. Annotates each camera with its output number and
    frame count. Returns sequence metadata. Raises ProjectError if the
    routing or timing cannot produce the requested sample.
    """
    mode = capture['mode']
    paired = mode == 'double_exposure_ab'
    pulses = 1 if mode == 'single_exposure' else 2
    light_outputs = _output_routes(cameras, opensync, pulses)

    laser = opensync['laser_profile']
    period = _validation_period(capture, cameras, laser)
    durations = _pulse_durations(laser, pulses)
    _validate_light_timing(capture, laser, light_outputs, durations, period)

    windows = [_exposure_window(camera, capture, period) for camera in cameras]
    common_window = (
        max(start for start, _ in windows),
        min(end for _, end in windows),
    )
    events = _sample_events(
        capture,
        cameras,
        light_outputs,
        durations,
        common_window,
    )
    emitted_pulses = sum(
        event['illumination_output'] is not None for event in events
    )
    if emitted_pulses != pulses:
        message = 'The sequence must emit one edge per illumination pulse.'
        raise ProjectError(message)

    for camera in cameras:
        edges = sum(
            camera['opensync_output'] in event['camera_outputs']
            for event in events
        )
        camera['expected_frames'] = capture['samples'] * edges

    roles = [event['frame_role'] for event in events if event['camera_outputs']]
    spacing = capture['interframe_us']
    return {
        'profile': SEQUENCE_PROFILE,
        'events_per_sample': events,
        'frame_roles': roles,
        'programmed_ab_spacing_us': spacing if paired else None,
        'programmed_illumination_separation_us': spacing if pulses == 2 else None,
    }
