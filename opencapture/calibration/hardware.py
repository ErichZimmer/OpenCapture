import json
import math
import re
from pathlib import Path

from ..experiment import camera_assignment
from ..projects.assignments import CameraAssignment
from .cameras import CalibrationCameras
from .rig import HardwareCaptureRig
from .synchronizer import CalibrationSynchronizer


def load_wiring(path):
    content = Path(path).read_text(encoding='utf-8-sig')
    config = json.loads(content)

    identity = config.get('syncIdentity') if isinstance(config, dict) else None
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError('Set syncIdentity to the identity reported by the wired synchronizer.')

    width = config.get('pulseWidthUs')
    if type(width) not in (int, float) or not 0.05 <= width <= 100000 or not math.isfinite(width):
        raise ValueError(
            'Set pulseWidthUs to a supported camera trigger width from 0.05 to 100000 µs.'
        )

    if config.get('outputLevel') not in ('LVTTL', 'TTL'):
        raise ValueError('Set outputLevel to the logic level supported by the wired camera inputs.')

    cameras = config.get('cameras')
    if not isinstance(cameras, dict) or not cameras:
        raise ValueError('Declare camera wiring by camera device ID or serial number.')

    for serial, wires in cameras.items():
        _validate_camera_wiring(serial, wires)

    builds = config.get('softwareTriggerBuilds', [])
    if not isinstance(builds, list) or any(
        not isinstance(pair, list)
        or len(pair) != 2
        or not all(isinstance(item, str) and item for item in pair)
        for pair in builds
    ):
        raise ValueError(
            'Each softwareTriggerBuilds entry must contain firmware and command versions.'
        )

    return config


def _validate_camera_wiring(serial, wires):
    message = f'Set an input line and positive synchronizer output for camera {serial}.'
    if not serial or not isinstance(wires, dict):
        raise ValueError(message)

    output = wires.get('output')
    input_line = wires.get('input')
    if type(output) is not int or output < 1:
        raise ValueError(message)
    if not isinstance(input_line, str) or not re.fullmatch(r'Line\d+', input_line):
        raise ValueError(message)


def project_cameras(workspace):
    catalog = workspace['opensync']
    devices = {row['id']: row for row in catalog['cameraDevices']}
    profiles = {row['id']: row for row in catalog['cameraProfiles']}
    assignments = {}
    for row in workspace['project']['cameras']:
        camera = CameraAssignment.from_record(row)
        device = devices[camera.device_id]
        assignments[device['id']] = camera_assignment(
            camera.slot,
            device,
            profiles[camera.profile_id],
            workspace.get('cameraFiles', {}),
        )

    return assignments


def project_calibration_wiring(assignments, synchronizer):
    channels = enumerate(synchronizer['outputs'], 1)
    outputs = {function: channel for channel, function in channels}
    cameras = {}
    for device, camera in assignments.items():
        trigger = camera['profile'].get('triggerInput')
        function = 'camera-' + camera['alias'][3:]
        cameras[device] = {
            'input': f'Line{trigger}' if trigger is not None else None,
            'output': outputs.get(function),
        }

    return {
        'pulseWidthUs': 1,
        'outputLevel': 'LVTTL',
        'cameras': cameras,
    }


def assigned_wiring(config, assignments):
    channels = {}
    used = set()
    for device, camera in assignments.items():
        serial = camera['serial']
        keys = (camera.get('device_id'), device, serial)
        key = next((key for key in keys if key in config['cameras']), None)
        if key is None:
            continue
        if key in used:
            message = (
                f'Serial {serial} identifies multiple cameras. '
                'Use their device IDs in the wiring file.'
            )
            raise ValueError(message)

        channels[device] = config['cameras'][key]
        used.add(key)

    return {**config, 'cameras': channels}


def hardware_rig_factory(path=None, registry=None):
    configured_wiring = load_wiring(path) if path is not None else None

    def create_rig(workspace):
        assignments = project_cameras(workspace)
        wiring = configured_wiring
        if wiring is None:
            wiring = project_calibration_wiring(
                assignments,
                workspace['project']['synchronizer'],
            )
        else:
            wiring = assigned_wiring(configured_wiring, assignments)

        cameras = CalibrationCameras(wiring, assignments, registry)
        synchronizer = CalibrationSynchronizer(
            wiring,
            workspace['opensync'],
            registry,
            assignments=assignments,
        )
        return HardwareCaptureRig(workspace, cameras, synchronizer)

    return create_rig
