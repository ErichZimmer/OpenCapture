from .validation import CAMERA_OUTPUT_FUNCTIONS, CAMERA_SLOTS, ProjectError

SEQUENCE_PROFILE = 'piv-v1'


def _check_range(label, value, minimum, maximum):
    if minimum is not None and value < minimum:
        raise ProjectError(f'{label} is below the equipment profile minimum.')
    if maximum is not None and value > maximum:
        raise ProjectError(f'{label} exceeds the equipment profile maximum.')


def _validate_camera_timing(camera, capture):
    profile = camera['profile']
    exposure = camera['exposure_us']
    _check_range(
        'Exposure',
        exposure,
        profile['minExposureUs'],
        profile['maxExposureUs'],
    )

    mode = capture['mode']
    spacing = capture['interframe_us']
    if mode == 'autocorrelation' and exposure <= spacing:
        message = 'Both illumination pulses must fit in the camera exposure.'
        raise ProjectError(message)
    if mode == 'double_exposure_ab':
        _check_range('A–B spacing', spacing, profile['minInterframeUs'], None)

    frequency = capture['repetition_frequency_hz']
    if frequency is not None:
        frames_per_sample = 2 if mode == 'double_exposure_ab' else 1
        _check_range(
            'Camera frame rate',
            frequency * frames_per_sample,
            None,
            profile['maxFrameRateHz'],
        )
        last_start = spacing if mode == 'double_exposure_ab' else 0
        if last_start + exposure > 1_000_000 / frequency:
            raise ProjectError('The exposures exceed the sample period.')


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
    spacing = capture['interframe_us']
    if pulses == 2:
        _check_range(
            'Illumination pulse separation',
            spacing,
            laser['minSeparationUs'],
            laser['maxSeparationUs'],
        )

    frequency = capture['repetition_frequency_hz']
    if frequency is not None:
        maximum = laser.get('maxFrequencyHz', laser.get('fundamentalFrequencyHz'))
        _check_range('Sample frequency', frequency, laser['minFrequencyHz'], maximum)

    camera_outputs = [camera['opensync_output'] for camera in cameras]
    roles = ['A', 'B'] if paired else [mode]
    events = []
    for index, light_output in enumerate(light_outputs):
        triggers_camera = index < len(roles)
        events.append(
            {
                'offset_us': 0 if index == 0 else spacing,
                'camera_outputs': camera_outputs if triggers_camera else [],
                'frame_role': roles[index] if triggers_camera else None,
                'illumination_output': light_output,
            }
        )

    for camera in cameras:
        _validate_camera_timing(camera, capture)
        edges = sum(
            camera['opensync_output'] in event['camera_outputs']
            for event in events
        )
        camera['expected_frames'] = capture['samples'] * edges

    return {
        'profile': SEQUENCE_PROFILE,
        'events_per_sample': events,
        'frame_roles': roles,
        'programmed_ab_spacing_us': spacing if paired else None,
        'programmed_illumination_separation_us': spacing if pulses == 2 else None,
    }
