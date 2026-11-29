from .validation import MAX_PROFILE_CHANNELS, ProjectError, object_fields

CAMERA_VALUES = (
    'triggerDelayUs',
    'triggerJitterUs',
    'exposureJitterUs',
    'blindTimeUs',
    'minInterframeUs',
    'minExposureUs',
    'maxExposureUs',
    'maxFrameRateHz',
)
CHANNEL_COUNTS = ('outputChannels', 'triggerChannels', 'gateChannels')
OSCILLATOR_VALUES = ('flashlampWidthUs', 'qSwitchWidthUs', 'fullPowerDelayUs', 'lowPowerDelayUs')
LASER_COMMON = ('minSeparationUs', 'maxSeparationUs', 'minFrequencyHz')
PROFILE_CATEGORIES = {
    'camera': 'cameraProfiles',
    'synchronizer': 'profiles',
    'laser': 'laserProfiles',
}
PROFILE_TYPES = tuple(PROFILE_CATEGORIES.values())


def check_profile_record(category, record):
    if not isinstance(record, dict) or not isinstance(record.get('id'), str):
        raise ProjectError('Invalid profile ID.', 409)

    fields = {key: value for key, value in record.items() if key != 'id'}
    validate_profile(category, fields, record['id'])


def optional_numbers(source, keys):
    result = {}

    for key in keys:
        value = source.get(key)
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1e308):
            message = f'{key} must be a finite, nonnegative number or blank.'
            raise ProjectError(message)
        result[key] = value

    return result


def validate_profile(category, payload, identifier):
    if category not in PROFILE_TYPES:
        raise ProjectError('Unknown profile type.', 404)
    if not isinstance(payload, dict):
        raise ProjectError('Expected a profile.')

    name = payload.get('name')
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ProjectError('Enter a profile name of up to 120 characters.')

    base = {'id': identifier, 'name': name.strip()}

    if category == 'profiles':
        required = ('adapter', *CHANNEL_COUNTS)
        object_fields(payload, ('name', 'clockDriftPpm', *required), required)

        if payload['adapter'] != 'OpenSync':
            raise ProjectError('Choose the OpenSync adapter.')

        for key in CHANNEL_COUNTS:
            low = 1 if key == 'outputChannels' else 0
            count = payload[key]
            if type(count) is not int or not low <= count <= MAX_PROFILE_CHANNELS:
                message = f'{key} must be an integer from {low} to {MAX_PROFILE_CHANNELS}.'
                raise ProjectError(message)

        if 'clockDriftPpm' in payload:
            drift = optional_numbers(payload, ('clockDriftPpm',))['clockDriftPpm']
            if drift is not None and drift * 3 >= 1_000_000:
                raise ProjectError('The clock rate bound must distinguish adjacent triggers.')

        return {**payload, **base}

    if category == 'cameraProfiles':
        fields = ('name', 'adapter', 'triggerInput', 'clockDriftPpm', *CAMERA_VALUES)
        object_fields(payload, fields, ('adapter',))
        if payload['adapter'] != 'GenICam':
            raise ProjectError('Choose the GenICam adapter.')

        timing = optional_numbers(payload, CAMERA_VALUES)
        if 'clockDriftPpm' in payload:
            drift = optional_numbers(payload, ('clockDriftPpm',))['clockDriftPpm']
            if drift is not None and drift >= 1_000_000:
                raise ProjectError('The camera clock rate bound must be below 1000000 ppm.')
            timing['clockDriftPpm'] = drift

        result = {
            **base,
            'adapter': 'GenICam',
            **timing,
        }

        if 'triggerInput' in payload:
            number = payload['triggerInput']
            if type(number) is not int or not 0 <= number <= 7:
                raise ProjectError('Choose a camera trigger input from 0 to 7.')
            result['triggerInput'] = number
    else:
        result = _laser_profile(payload, base)

    for low, high in (
        ('minExposureUs', 'maxExposureUs'),
        ('minSeparationUs', 'maxSeparationUs'),
        ('minDurationUs', 'maxDurationUs'),
        ('minFrequencyHz', 'maxFrequencyHz'),
        ('minFrequencyHz', 'fundamentalFrequencyHz'),
    ):
        minimum = result.get(low)
        maximum = result.get(high)
        if minimum is not None and maximum is not None and minimum > maximum:
            message = f'{low} cannot exceed {high}.'
            raise ProjectError(message)

    return result


def _laser_profile(payload, base):
    kind = payload.get('kind')
    if kind not in ('flashlamp', 'diode'):
        raise ProjectError('Select Flashlamp or Diode.')

    if kind == 'flashlamp':
        numbers = (*LASER_COMMON, 'fundamentalFrequencyHz')
        allowed = ('name', 'kind', *numbers, 'oscillators')
    else:
        numbers = (*LASER_COMMON, 'minDurationUs', 'maxDurationUs', 'maxFrequencyHz')
        allowed = ('name', 'kind', *numbers)

    object_fields(payload, allowed)
    result = {
        **base,
        'kind': kind,
        **optional_numbers(payload, numbers),
    }

    if kind == 'flashlamp':
        oscillators = payload.get('oscillators')
        if not isinstance(oscillators, list) or len(oscillators) != 2:
            raise ProjectError('Set the timing for both oscillators.')

        timings = []
        for oscillator in oscillators:
            object_fields(oscillator, OSCILLATOR_VALUES)
            timings.append(optional_numbers(oscillator, OSCILLATOR_VALUES))

        result['oscillators'] = timings

    return result
