from ..validation import (
    ADAPTER_ID,
    DEFAULT_EXPOSURE_US,
    SYNC_INPUT_FIELDS,
    ProjectError,
    camera_capabilities,
    camera_exposure,
    check_input_routing,
    check_trigger_limits,
    normalize_sync_profile,
    object_fields,
)
from .records import (
    CameraProfile,
    DiodeLaserProfile,
    FlashlampLaserProfile,
    LegacySynchronizerProfile,
    OscillatorTiming,
    SynchronizerProfile,
)

CAMERA_VALUES = (
    'triggerDelayUs',
    'minExposureUs',
    'maxExposureUs',
    'defaultExposureUs',
    'triggerJitterUs',
    'exposureJitterUs',
    'blindTimeUs',
)
LEGACY_CAMERA_TIMING = (
    'minInterframeUs',
    'maxFrameRateHz',
)
INPUT_CAPABILITIES = ('externalTrigger', 'externalGate')
TRIGGER_RATES = (
    'minInternalRateHz',
    'maxInternalRateHz',
    'minExternalRateHz',
    'maxExternalRateHz',
)
OSCILLATOR_VALUES = (
    'flashlampWidthUs',
    'qSwitchWidthUs',
    'qSwitchToLightDelayUs',
    'fullPowerDelayUs',
    'lowPowerDelayUs',
)
LASER_COMMON = ('minSeparationUs', 'maxSeparationUs', 'minFrequencyHz')
PROFILE_CATEGORIES = {
    'camera': 'cameraProfiles',
    'synchronizer': 'profiles',
    'laser': 'laserProfiles',
}
PROFILE_TYPES = tuple(PROFILE_CATEGORIES.values())


def parse_profile_record(category, record):
    if not isinstance(record, dict) or not isinstance(record.get('id'), str):
        raise ProjectError('Invalid profile ID.', 409)

    fields = {key: value for key, value in record.items() if key != 'id'}
    return parse_profile(category, fields, record['id'], reading=True)


def check_profile_record(category, record):
    return parse_profile_record(category, record).as_record()


def validate_profile(category, payload, identifier):
    return parse_profile(category, payload, identifier).as_record()


def _check_numbers(source, keys):
    for key in keys:
        value = source.get(key)
        if value is None:
            continue

        if type(value) not in (int, float) or not 0 <= value <= 1e308:
            message = f'{key} must be a finite, nonnegative number or blank.'
            raise ProjectError(message)


def _check_limits(source, low, high):
    minimum = source.get(low)
    maximum = source.get(high)

    if minimum is not None and maximum is not None and minimum > maximum:
        raise ProjectError(f'{low} cannot exceed {high}.')


def parse_profile(
    category, payload, identifier, *, reading=False, catalog=False,
):
    if category not in PROFILE_TYPES:
        raise ProjectError('Unknown profile type.', 404)
    if not isinstance(payload, dict):
        raise ProjectError('Expected a profile.')

    name = payload.get('name')
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ProjectError('Enter a profile name of up to 120 characters.')

    name = name.strip()
    if category == 'laserProfiles':
        return _laser_profile(payload, identifier, name)

    adapter = payload.get('adapter')
    adapter_id = adapter.lower() if isinstance(adapter, str) else ''
    if not ADAPTER_ID.fullmatch(adapter_id):
        raise ProjectError('Choose an installed adapter.')

    if category == 'profiles':
        payload = dict(payload)
        normalize_sync_profile(payload, legacy=reading)
        if not catalog:
            check_input_routing(payload)

        return _synchronizer_profile(payload, identifier, name, adapter_id)

    return _camera_profile(payload, identifier, name, adapter_id, reading)


def current_synchronizer_profile(saved, profiles):
    # Refresh input capabilities and rate limits while retaining saved outputs.
    for profile in profiles:
        if profile['id'] == saved['id']:
            current = {**saved, 'name': profile['name']}

            for capability, old in SYNC_INPUT_FIELDS:
                current.pop(capability, None)
                current.pop(old, None)
                key = old if old in profile else capability
                current[key] = profile[key]

            current.update({key: profile.get(key) for key in TRIGGER_RATES})
            return current

    return saved


def _synchronizer_profile(payload, identifier, name, adapter):
    inputs = [old if old in payload else key for key, old in SYNC_INPUT_FIELDS]
    required = ('adapter', 'outputChannels', *inputs)
    object_fields(payload, ('name', *required, *TRIGGER_RATES), required)

    check_trigger_limits(payload)
    if any(old in payload for _, old in SYNC_INPUT_FIELDS):
        return LegacySynchronizerProfile(
            identifier, name, {**payload, 'adapter': adapter},
        )

    return SynchronizerProfile(
        id=identifier,
        name=name,
        adapter=adapter,
        output_channels=payload['outputChannels'],
        external_trigger=payload['externalTrigger'],
        external_gate=payload['externalGate'],
        min_internal_rate_hz=payload.get('minInternalRateHz'),
        max_internal_rate_hz=payload.get('maxInternalRateHz'),
        min_external_rate_hz=payload.get('minExternalRateHz'),
        max_external_rate_hz=payload.get('maxExternalRateHz'),
    )


def _shutter_settings(payload, depths):
    native = payload.get('pivShutter', False)
    if type(native) is not bool:
        raise ProjectError('PIV Shutter must be checked or unchecked.')

    fixed = native and payload.get('fixedExposures', False)
    if type(fixed) is not bool:
        raise ProjectError('Fixed Exposures must be checked or unchecked.')

    if 'timingByDepth' not in payload and not native:
        return {}

    table = payload.get('timingByDepth')
    if not depths or not isinstance(table, dict) or set(table) != set(depths):
        raise ProjectError('Provide timing for each enabled bit depth.')

    fields = ['minInterframeUs', 'maxFrameRateHz']
    if native:
        fields.append('maxPivRateHz')
    if fixed:
        fields.append('exposure1Us')

    timings = {}
    for depth in depths:
        row = table[depth]
        object_fields(row, fields, fields)
        _check_numbers(row, fields)
        for key in fields:
            if row[key] is None or (key != 'minInterframeUs' and row[key] == 0):
                raise ProjectError(f'Enter a valid {key} for {depth}.')
        timings[depth] = dict(row)

    exposure = None
    if native and not fixed:
        exposure = payload.get('pivExposure')
        bounds = ('minExposureUs', 'maxExposureUs', 'defaultExposureUs')
        object_fields(exposure, bounds, bounds)
        for key in ('minExposureUs', 'maxExposureUs'):
            camera_exposure(exposure[key], f'PIV {key}')
        camera_exposure(exposure['defaultExposureUs'], 'PIV default', exposure)

    return {
        'timing_by_depth': timings,
        'piv_shutter': native,
        'fixed_exposures': fixed,
        'piv_exposure': dict(exposure) if exposure is not None else None,
    }


def _camera_profile(payload, identifier, name, adapter, reading):
    fields = (
        'name',
        'adapter',
        'triggerInput',
        'triggerTtlWidthUs',
        'bitDepth',
        'bitDepths',
        'pivShutter',
        'fixedExposures',
        'pivExposure',
        'timingByDepth',
        'minGainDb',
        'maxGainDb',
        'sensorBinning',
        *CAMERA_VALUES,
    )
    if 'timingByDepth' not in payload:
        fields += LEGACY_CAMERA_TIMING
    if reading:
        fields += ('pixelBinning',)
    object_fields(payload, fields, ('adapter',))
    _check_numbers(payload, (*CAMERA_VALUES, *LEGACY_CAMERA_TIMING))
    _check_limits(payload, 'minExposureUs', 'maxExposureUs')

    if not reading:
        for key in ('minExposureUs', 'maxExposureUs'):
            limit = payload.get(key)
            if limit is not None and (type(limit) is not int or limit < 1):
                message = f'{key} must be positive whole µs or blank.'
                raise ProjectError(message)

    # A legacy range may exclude 300. Check the actual camera setting
    # against that range without invalidating an independent YAML exposure.
    default = camera_exposure(
        payload.get('defaultExposureUs', DEFAULT_EXPOSURE_US),
        'Default exposure',
        None if reading else payload,
    )

    capabilities = camera_capabilities(payload, writing=not reading)
    pin = payload.get('triggerInput')
    if 'triggerInput' in payload and (
        type(pin) is not int or not 0 <= pin <= 7
    ):
        raise ProjectError('Choose a camera trigger input from 0 to 7.')

    return CameraProfile(
        id=identifier,
        name=name,
        adapter=adapter,
        trigger_input=pin,
        **capabilities,
        **_shutter_settings(payload, capabilities['bit_depths']),
        trigger_delay_us=payload.get('triggerDelayUs'),
        trigger_jitter_us=payload.get('triggerJitterUs'),
        exposure_jitter_us=payload.get('exposureJitterUs'),
        blind_time_us=payload.get('blindTimeUs'),
        min_interframe_us=payload.get('minInterframeUs'),
        min_exposure_us=payload.get('minExposureUs'),
        max_exposure_us=payload.get('maxExposureUs'),
        default_exposure_us=default,
        max_frame_rate_hz=payload.get('maxFrameRateHz'),
    )


def _oscillator(payload):
    object_fields(payload, OSCILLATOR_VALUES)
    _check_numbers(payload, OSCILLATOR_VALUES)
    return OscillatorTiming(
        flashlamp_width_us=payload.get('flashlampWidthUs'),
        q_switch_width_us=payload.get('qSwitchWidthUs'),
        q_switch_to_light_delay_us=payload.get('qSwitchToLightDelayUs') or 0,
        full_power_delay_us=payload.get('fullPowerDelayUs'),
        low_power_delay_us=payload.get('lowPowerDelayUs'),
    )


def _laser_profile(payload, identifier, name):
    kind = payload.get('kind')
    if kind == 'flashlamp':
        numbers = (*LASER_COMMON, 'fundamentalFrequencyHz')
        fields = ('name', 'kind', *numbers, 'oscillators')
    elif kind == 'diode':
        numbers = (
            *LASER_COMMON, 'minDurationUs', 'maxDurationUs', 'maxFrequencyHz',
        )
        fields = ('name', 'kind', *numbers)
    else:
        raise ProjectError('Select Flashlamp or Diode.')

    object_fields(payload, fields)
    _check_numbers(payload, numbers)
    _check_limits(payload, 'minSeparationUs', 'maxSeparationUs')

    if kind == 'flashlamp':
        timings = payload.get('oscillators')
        if not isinstance(timings, list) or len(timings) != 2:
            raise ProjectError('Set the timing for both oscillators.')

        _check_limits(payload, 'minFrequencyHz', 'fundamentalFrequencyHz')
        return FlashlampLaserProfile(
            id=identifier,
            name=name,
            min_separation_us=payload.get('minSeparationUs'),
            max_separation_us=payload.get('maxSeparationUs'),
            min_frequency_hz=payload.get('minFrequencyHz'),
            fundamental_frequency_hz=payload.get('fundamentalFrequencyHz'),
            oscillators=(_oscillator(timings[0]), _oscillator(timings[1])),
        )

    _check_limits(payload, 'minDurationUs', 'maxDurationUs')
    _check_limits(payload, 'minFrequencyHz', 'maxFrequencyHz')
    return DiodeLaserProfile(
        id=identifier,
        name=name,
        min_separation_us=payload.get('minSeparationUs'),
        max_separation_us=payload.get('maxSeparationUs'),
        min_frequency_hz=payload.get('minFrequencyHz'),
        min_duration_us=payload.get('minDurationUs'),
        max_duration_us=payload.get('maxDurationUs'),
        max_frequency_hz=payload.get('maxFrequencyHz'),
    )
