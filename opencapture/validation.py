import re
from sys import float_info
from urllib.parse import unquote

from .projects.settings import AcquisitionSettings


class ProjectError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


SETTINGS = {
    'name': 120,
    'projectType': 30,
    'imageLayout': 40,
    'timeZone': 80,
    'experimentId': 120,
    'operator': 160,
    'notes': 16000,
}

CAMERA_FORMATS = ('Mono8', 'Mono10', 'Mono12')
OUTPUT_FIELDS = ('bitDepth', 'gainDb', 'sensorBinning')
DEFAULT_EXPOSURE_US = 300
ACQUISITION_DEFAULTS = AcquisitionSettings().as_record()

CATALOGS = (
    'devices',
    'profiles',
    'laserProfiles',
    'cameraDevices',
    'cameraProfiles',
    'outputFunctions',
    'triggerFunctions',
    'gateFunctions',
)

# Bound the number of input controls a catalog can ask the prototype to render.
MAX_PROFILE_CHANNELS = 256
ADAPTER_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,44}')

CAMERA_SLOTS = tuple(f'cam{index}' for index in range(8))
CAMERA_OUTPUT_FUNCTIONS = tuple(f'camera-{index}' for index in range(len(CAMERA_SLOTS)))


def object_fields(value, allowed, required=()):
    if not isinstance(value, dict):
        raise ProjectError('Expected a JSON object.')

    fields = set(value)
    if fields - set(allowed):
        raise ProjectError('The request contains an unsupported field.')
    
    if set(required) - fields:
        raise ProjectError('The request is missing a required field.')

    return value


def settings_changes(value):
    object_fields(value, SETTINGS)
    changes = {}

    for key, text in value.items():
        if not isinstance(text, str) or len(text) > SETTINGS[key]:
            message = f'Invalid value for {key}.'
            raise ProjectError(message)

        try:
            text.encode('utf-8')
        except UnicodeError as error:
            message = f'Invalid text encoding for {key}.'
            raise ProjectError(message) from error

        if key == 'notes':
            changes[key] = text
        else:
            changes[key] = text.strip()

    if 'name' in changes and not changes['name']:
        raise ProjectError('Enter a project name.')
    
    if 'projectType' in changes and changes['projectType'] not in ('Planar', 'Stereo'):
        raise ProjectError('Choose a supported project type.')
    
    if 'imageLayout' in changes and changes['imageLayout'] not in ('Single folder', 'Per camera'):
        raise ProjectError('Choose a supported image layout.')
    
    if 'timeZone' in changes and not changes['timeZone']:
        raise ProjectError('Enter a time zone.')

    return changes


def check_trigger_limits(profile):
    for source in ('Internal', 'External'):
        low = profile.get(f'min{source}RateHz')
        high = profile.get(f'max{source}RateHz')
        
        for value in (low, high):
            if value is not None and (
                type(value) not in (int, float)
                or not 0 < value <= float_info.max
            ):
                message = (
                    f'{source} Trigger limits must be positive finite '
                    'numbers in Hz or blank.'
                )
                raise ProjectError(message)

        if low is not None and high is not None and low > high:
            message = f'{source} Trigger minimum cannot exceed its maximum.'
            raise ProjectError(message)


def check_internal_rate(profile, rate):
    if profile is None or rate is None:
        return

    low = profile.get('minInternalRateHz')
    high = profile.get('maxInternalRateHz')

    if (low is None or low <= rate) and (high is None or rate <= high):
        return

    if low is None:
        permitted = f'at most {high} Hz'
    elif high is None:
        permitted = f'at least {low} Hz'
    else:
        permitted = f'{low} to {high} Hz'

    name = profile['name']
    message = (
        f'{rate} Hz is outside the Internal Trigger rate limits for '
        f'{name} ({permitted}).'
    )

    raise ProjectError(message)


def acquisition_settings(value, profile=None):
    object_fields(value, ACQUISITION_DEFAULTS, ACQUISITION_DEFAULTS)

    mode = value['mode']
    if mode not in ('single_exposure', 'double_exposure_ab', 'autocorrelation'):
        raise ProjectError('Choose a supported acquisition mode.')
    
    if value['start'] not in ('software', 'physical'):
        raise ProjectError('Choose Software or Physical button for Start.')
    
    if value['triggerMode'] not in ('free', 'triggered'):
        raise ProjectError('Choose Free Run or Triggered.')
    
    if value['onOvertrigger'] not in ('stop', 'continue'):
        raise ProjectError('Choose stop or continue for frame count faults.')
    
    if type(value['keepIncompleteCapture']) is not bool:
        message = 'Choose whether to keep images from incomplete captures.'
        raise ProjectError(message)

    # Browser number inputs can represent integers exactly up to this limit.
    max_count = 2**53 - 1
    integer_fields = (
        ('interframeUs', 'Interframe time (µs)', 1, 1_000_000, mode == 'single_exposure'),
        ('pulseEnergyPercent', 'Pulse energy (%)', 0, 100, False),
        ('sampleCount', 'Sample count', 1, 1_000_000, False),
        ('triggerSkips', 'Trigger skips', 0, max_count, True),
        ('warmUpTriggers', 'Warm-up triggers', 0, max_count, True),
    )

    for key, label, minimum, maximum, optional in integer_fields:
        number = value[key]
        if optional and number is None:
            continue
        
        if type(number) is not int or not minimum <= number <= maximum:
            message = f'{label} must be a whole number from {minimum:,} to {maximum:,}.'
            raise ProjectError(message)

    duration = value.get('diodePulseDurationUs')
    if duration is not None and (
        type(duration) not in (int, float) or not 0 < duration <= float_info.max
    ):
        raise ProjectError('Diode pulse duration must be positive and finite.')

    rate = value['repetitionFrequencyHz']
    if rate is not None:
        if type(rate) in (int, float) and value['triggerMode'] == 'free':
            check_internal_rate(profile, rate)
        
        if type(rate) not in (int, float) or not 0 < rate <= float_info.max:
            message = 'Rep. frequency must be positive and finite or blank.'
            raise ProjectError(message)

    delay = value['triggerDelayUs']
    if delay is not None and (
        type(delay) not in (int, float) or not 0 <= delay <= float_info.max
    ):
        message = 'Trigger delay (µs) must be blank or finite and nonnegative.'
        raise ProjectError(message)

    for key, label in (('saveTiffs', 'Save TIFFs'), ('sendLive', 'Send live')):
        if type(value[key]) is not bool:
            message = f'{label} must be checked or unchecked.'
            raise ProjectError(message)

    return value


def read_acquisition_settings(record):
    record = acquisition_settings(record)
    
    return AcquisitionSettings.from_record(record)


def existing_id(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        message = f'Choose an existing {label}.'
        raise ProjectError(message)


SIGNAL_FIELDS = {
    'outputLevels': 'output_levels',
    'gated': 'gated',
    'triggerVoltages': 'trigger_voltages',
    'gateVoltages': 'gate_voltages',
}


def validate_signal_settings(settings, outputs, triggers, gates):
    counts = {
        'output_levels': outputs,
        'gated': outputs,
        'trigger_voltages': triggers,
        'gate_voltages': gates,
    }

    for field, values in settings.items():
        label = field.replace('_', ' ')
        if field in ('trigger_voltages', 'gate_voltages') and not counts[field]:
            raise ProjectError(f'{label} requires a supported input.')
        
        if not isinstance(values, list) or len(values) != counts[field]:
            raise ProjectError(f'Set {label} for every profile channel.')

        if field == 'output_levels':
            if any(level not in ('LVTTL', 'TTL') for level in values):
                raise ProjectError('Choose LVTTL or TTL for each output.')
        elif field == 'gated':
            # A null override follows the assigned function's default.
            if any(v is not None and type(v) is not bool for v in values):
                raise ProjectError('Choose a valid gate setting per output.')
        elif not all(
            type(v) in (int, float) and 1.6 <= v <= 20 for v in values
        ):
            raise ProjectError(f'Set {label} between 1.6 and 20 V.')


def validate_synchronizer(value, ids):
    fields = (
        'deviceId',
        'profileId',
        'laserProfileId',
        'outputs',
        'trigger',
        'gate',
        'registrations',
    )
    object_fields(value, (*fields, *SIGNAL_FIELDS), fields)

    device_id = value['deviceId']
    profile_id = value['profileId']
    laser_profile_id = value['laserProfileId']

    if device_id is not None:
        existing_id(device_id, ids['devices'], 'synchronizer')
    
    if profile_id is not None or device_id is not None:
        existing_id(profile_id, ids['profiles'], 'synchronizer profile')
    
    if laser_profile_id is not None:
        existing_id(laser_profile_id, ids['laserProfiles'], 'laser profile')

    registrations = value['registrations']
    if not isinstance(registrations, list) or len(registrations) > len(ids['devices']):
        raise ProjectError('The assignment must include the registered synchronizers.')

    profiles_by_device = {}
    registration_fields = ('deviceId', 'profileId')
    for entry in registrations:
        object_fields(entry, registration_fields, registration_fields)
        registered_device = entry['deviceId']
        registered_profile = entry['profileId']

        existing_id(registered_device, ids['devices'], 'synchronizer')
        existing_id(registered_profile, ids['profiles'], 'synchronizer profile')

        saved_synchronizer_selector(
            ids['devices'][registered_device],
            ids['profiles'][registered_profile]['adapter'],
        )

        if registered_device in profiles_by_device:
            raise ProjectError('A synchronizer can be registered only once.')
        
        profiles_by_device[registered_device] = registered_profile

    if device_id is not None and profiles_by_device.get(device_id) != profile_id:
        raise ProjectError('Register the selected synchronizer with its selected profile.')

    profile = ids['profiles'].get(profile_id, {})
    signals = {
        field: value[key]
        for key, field in SIGNAL_FIELDS.items() if key in value
    }
    validate_signal_settings(
        signals,
        profile.get('outputChannels', 0),
        1,
        1,
    )

    outputs = value['outputs']
    channel_count = profile.get('outputChannels', 0)

    if not isinstance(outputs, list) or len(outputs) != channel_count:
        message = f'Set a function for each of the {channel_count} output channels.'
        raise ProjectError(message)

    for output in outputs:
        existing_id(output, ids['outputFunctions'], 'output function')

    for kind in ('trigger', 'gate'):
        existing_id(value[kind], ids[f'{kind}Functions'], f'{kind} input')


def saved_synchronizer_selector(device, adapter):
    if device.get('adapter') != adapter:
        raise ProjectError('The selected profile uses a different device adapter.')

    identifier = device['id']
    if adapter == 'opensync':
        serial = device.get('serial')
        if (
            not isinstance(serial, str)
            or not serial.strip()
            or identifier != f'opensync:{serial}'
        ):
            raise ProjectError('The OpenSync ID conflicts with the saved serial number.')

    return identifier


def gentl_identity(identifier):
    if identifier.startswith('gentl-cti:'):
        parts = identifier.split(':')
        if len(parts) != 7 or not all(parts[1:]):
            raise ProjectError('Invalid managed GenTL camera ID.')

        return unquote(parts[-2]), unquote(parts[-1])

    if identifier.startswith('gentl:'):
        raise ProjectError('Use a managed GenTL camera ID.')

    return None


def camera_identity(device):
    if 'nativeId' in device:
        raise ProjectError('Use the discovery ID as the camera device ID.')

    vendor = device.get('vendor') or ''
    identifier = device['id']
    identity = gentl_identity(identifier)

    if not vendor and identity:
        vendor = identity[0]

    manufacturer = vendor.strip().casefold()
    serial = str(device.get('serial') or '').strip()

    return manufacturer, serial


def exposure_profile(profile, mode):
    if mode == 'double_exposure_ab' and profile.get('pivShutter'):
        return profile.get('pivExposure') or {}

    return profile


def camera_exposure(value, label, profile=None):
    if type(value) is not int or value < 1:
        raise ProjectError(f'{label} must be positive whole µs.')

    if profile is not None:
        low = profile.get('minExposureUs')
        high = profile.get('maxExposureUs')
        
        if low is not None and value < low:
            message = f'{label} is below the profile minimum ({low} µs).'
            raise ProjectError(message)
        
        if high is not None and value > high:
            message = f'{label} exceeds the profile maximum ({high} µs).'
            raise ProjectError(message)

    return value


def check_device_exposure(slot, value, limits):
    low, high = limits
    if not low <= value <= high:
        message = f'{slot} exposure must be between {low} and {high} µs.'
        raise ProjectError(message)


def gain_value(value, label):
    if type(value) not in (int, float) or not abs(value) <= float_info.max:
        raise ProjectError(f'{label} must be a finite number in dB.')

    return value


def camera_capabilities(payload):
    choices = payload.get('bitDepths')
    if (
        not isinstance(choices, list)
        or 'Mono8' not in choices
        or any(item not in CAMERA_FORMATS for item in choices)
        or len(set(choices)) != len(choices)
    ):
        raise ProjectError('Select Mono8 and optionally Mono10 and Mono12.')

    formats = tuple(item for item in CAMERA_FORMATS if item in choices)

    if ('minGainDb' in payload) != ('maxGainDb' in payload):
        raise ProjectError('Specify both gain limits in dB.')
    
    low = gain_value(payload.get('minGainDb', 0), 'Minimum gain')
    high = gain_value(payload.get('maxGainDb', 0), 'Maximum gain')
    
    if low > high:
        raise ProjectError('Minimum gain cannot exceed maximum gain.')

    if type(payload.get('sensorBinning', False)) is not bool:
        raise ProjectError('sensorBinning must be true or false.')

    width = payload.get('triggerTtlWidthUs')
    if 'triggerTtlWidthUs' in payload and (
        type(width) not in (int, float) or not 0 < width <= float_info.max
    ):
        message = (
            'Trigger TTL width (triggerTtlWidthUs) must be positive and finite.'
        )
        raise ProjectError(message)

    return {
        'trigger_ttl_width_us': width,
        'bit_depths': formats,
        'min_gain_db': low,
        'max_gain_db': high,
        'sensor_binning': payload.get('sensorBinning', False),
    }


def saved_camera_output(record):
    return {key: record[key] for key in OUTPUT_FIELDS}


def check_camera_output(slot, output, profile=None):
    depth = output['bitDepth']
    
    if not isinstance(depth, str):
        raise ProjectError(f'{slot}: Bit Depth must be a format name.')
    
    gain = gain_value(output['gainDb'], f'{slot} Gain')
    check_sensor_binning(slot, output['sensorBinning'], profile)

    # Allow a saved choice to be displayed even after capabilities change.
    if profile is None:
        return

    if depth not in profile['bitDepths']:
        message = f'{slot}: unsupported Bit Depth {depth!r} in this profile.'
        raise ProjectError(message)

    low = profile.get('minGainDb', 0)
    high = profile.get('maxGainDb', 0)
    
    if not low <= gain <= high:
        raise ProjectError(f'{slot}: Gain must be {low} to {high} dB.')


def check_sensor_binning(slot, enabled, profile):
    if type(enabled) is not bool:
        raise ProjectError(f'{slot}: sensorBinning must be true or false.')

    if not enabled or profile is None:
        return
    
    if profile.get('sensorBinning') is not True:
        message = f'{slot}: profile does not support Sensor Binning.'
        raise ProjectError(message)


def camera_roi(value, slot):
    if value is None:
        return None

    labels = {
        'xStart': 'X start',
        'yStart': 'Y start',
        'xEnd': 'X end',
        'yEnd': 'Y end',
    }
    if not isinstance(value, dict) or value.keys() - labels.keys():
        raise ProjectError(f'{slot}: invalid Region of interest fields.')

    for key, label in labels.items():
        bound = value.get(key)
        if type(bound) is not int or bound < 0:
            message = f'{slot}: {label} must be a nonnegative integer.'
            raise ProjectError(message)

    for axis in ('x', 'y'):
        if value[axis + 'End'] <= value[axis + 'Start']:
            name = axis.upper()
            message = f'{slot}: {name} end must exceed {name} start.'
            raise ProjectError(message)

    return value


def validate_cameras(value, ids):
    if not isinstance(value, list) or len(value) > len(CAMERA_SLOTS):
        raise ProjectError('Assign up to eight project cameras.')

    devices = set()
    slots = set()
    manufacturers = {}

    fields = ('deviceId', 'profileId', 'slot')
    for camera in value:
        object_fields(camera, fields, fields)
        device_id = camera['deviceId']
        slot = camera['slot']

        existing_id(device_id, ids['cameraDevices'], 'camera')
        existing_id(camera['profileId'], ids['cameraProfiles'], 'camera profile')

        if not isinstance(slot, str) or slot not in CAMERA_SLOTS:
            message = 'Choose an available camera slot from cam0 through cam7.'
            raise ProjectError(message)
        
        if slot in slots or device_id in devices:
            raise ProjectError('Assign each camera and project slot at most once.')

        vendor, serial = camera_identity(ids['cameraDevices'][device_id])
        vendors = manufacturers.setdefault(serial, set())
        
        if (
            serial
            and vendors
            and (not vendor or '' in vendors or vendor in vendors)
        ):
            raise ProjectError('Assign each physical camera to only one project slot.')

        vendors.add(vendor)
        slots.add(slot)
        devices.add(device_id)
