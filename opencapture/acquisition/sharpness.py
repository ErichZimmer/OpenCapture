"""
Resolve a finite focus sequence and measure contrast in its latest frame.
"""

from fractions import Fraction
from io import BytesIO
from math import nextafter

import numpy as np
from PIL import Image

from ..dataset import open_dataset_input
from ..experiment import project_experiment, resolve_experiment
from ..profiles.definitions import parse_profile_record
from ..validation import ProjectError
from .sequence import camera_recovery_us


def focus_plan(
    folder,
    roots,
    slot,
    synchronizer_profiles=(),
    camera_profiles=(),
):
    destination = {'root': 'projects', 'folder': ''}
    document = project_experiment(
        folder,
        destination,
        synchronizer_profiles=synchronizer_profiles,
        camera_profiles=camera_profiles,
        camera_slot=slot,
    )
    cameras = [row for row in document['cameras'] if row['alias'] == slot]
    if len(cameras) != 1:
        raise ProjectError('Choose an assigned camera for Sharpness.')

    sync = document['opensync']
    laser = parse_profile_record('laserProfiles', sync['laser_profile'])
    light = (
        {'diode-1'} if laser.kind == 'diode' else {'flashlamp-1', 'q-switch-1'}
    )
    keep = light | {'camera-' + slot[3:]}
    sync['outputs'] = [role if role in keep else 'unassigned' for role in sync['outputs']]
    sync['trigger'] = ['disabled'] * len(sync['trigger'])
    sync['gate'] = ['disabled'] * len(sync['gate'])

    camera = cameras[0]
    profile = parse_profile_record('cameraProfiles', camera['profile'])
    timing = profile.timing(camera['pixel_format'])
    minimum_spacing = Fraction(str(timing['minInterframeUs'] or 0))
    recovery = camera_recovery_us(camera['exposure_us'], profile)
    interval_us = max(recovery, minimum_spacing)
    maximum_rate = Fraction(1_000_000) / interval_us
    if timing['maxFrameRateHz'] is not None:
        profile_rate = Fraction(str(timing['maxFrameRateHz']))
        maximum_rate = min(maximum_rate, profile_rate)

    light_spacing = laser.min_separation_us
    if light_spacing:
        light_rate = Fraction(1_000_000) / Fraction(str(light_spacing))
        maximum_rate = min(maximum_rate, light_rate)

    rate_limit = float(maximum_rate)
    if Fraction(str(rate_limit)) > maximum_rate:
        rate_limit = nextafter(rate_limit, 0)

    synchronizer = parse_profile_record('profiles', sync['profile'])
    frequency = max(
        2,
        laser.min_frequency_hz or 0,
        synchronizer.min_internal_rate_hz or 0,
    )
    if synchronizer.max_internal_rate_hz is not None:
        frequency = min(frequency, synchronizer.max_internal_rate_hz)
    frequency = min(frequency, rate_limit)
    if laser.max_frequency_hz is not None:
        frequency = min(frequency, laser.max_frequency_hz)

    document['capture'].update(
        mode='single_exposure',
        samples=60,
        timing='free_run',
        repetition_frequency_hz=frequency,
        trigger_skips=None,
        trigger_delay_us=None,
        warm_up_triggers=0,
        save_tiffs=True,
    )
    document['cameras'] = cameras
    return resolve_experiment(document, roots)


def focus_preview(path):
    with open_dataset_input(path) as stream, Image.open(stream) as image:
        pixels = np.asarray(image, dtype=float)
        gradients = []
        for axis in (0, 1):
            if pixels.shape[axis] > 1:
                changes = np.diff(pixels, axis=axis)
                gradients.append(np.mean(changes ** 2))
        score = float(np.mean(gradients)) if gradients else 0.0

        low = pixels.min()
        span = max(1, pixels.max() - low)
        preview = Image.fromarray(((pixels - low) * (255 / span)).astype('uint8'))
        preview.thumbnail((768, 512))
        encoded = BytesIO()
        preview.save(encoded, format='PNG')

    return score, encoded.getvalue()
