"""
Resolve a finite focus sequence and measure contrast in its latest frame.
"""

from fractions import Fraction
from io import BytesIO
from math import nextafter

import numpy as np
from PIL import Image

from .dataset import open_dataset_input
from .experiment import project_experiment, resolve_experiment
from .sequence import camera_recovery_us, sync_period_tolerance
from .validation import ProjectError


def focus_plan(folder, roots, slot):
    destination = {'root': 'projects', 'folder': ''}
    document = project_experiment(folder, destination)
    cameras = [row for row in document['cameras'] if row['alias'] == slot]
    if len(cameras) != 1:
        raise ProjectError('Choose an assigned camera for Sharpness.')

    sync = document['opensync']
    laser = sync['laser_profile']
    light = {'diode-1'} if laser['kind'] == 'diode' else {'flashlamp-1', 'q-switch-1'}
    keep = light | {'camera-' + slot[3:]}
    sync['outputs'] = [role if role in keep else 'unassigned' for role in sync['outputs']]
    sync['trigger'] = ['disabled'] * len(sync['trigger'])
    sync['gate'] = ['disabled'] * len(sync['gate'])

    camera = cameras[0]
    profile = camera['profile']
    minimum_spacing = Fraction(str(profile.get('minInterframeUs') or 0))
    interval_us = max(camera_recovery_us(camera), minimum_spacing)
    maximum_rate = Fraction(1_000_000) / interval_us
    if profile.get('maxFrameRateHz') is not None:
        maximum_rate = min(maximum_rate, Fraction(str(profile['maxFrameRateHz'])))

    maximum_rate *= 1 - sync_period_tolerance(sync['profile'])
    light_spacing = laser.get('minSeparationUs')
    if light_spacing:
        light_rate = Fraction(1_000_000) / Fraction(str(light_spacing))
        maximum_rate = min(maximum_rate, light_rate)

    rate_limit = float(maximum_rate)
    if Fraction(str(rate_limit)) > maximum_rate:
        rate_limit = nextafter(rate_limit, 0)

    frequency = max(2, laser.get('minFrequencyHz') or 0)
    limits = (
        laser.get('maxFrequencyHz'),
        laser.get('fundamentalFrequencyHz'),
        rate_limit,
    )
    frequency = min(frequency, *(value for value in limits if value is not None))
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
