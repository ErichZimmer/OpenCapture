"""
Expose project-scoped capture, idle apply and focus sessions to the workspace.
"""

import base64
import csv
import tempfile
import threading
from dataclasses import asdict
from functools import partial
from io import TextIOWrapper
from pathlib import Path

from filelock import Timeout
from flask import Blueprint, jsonify

from .acquisition import AcquisitionController
from .acquisition_hardware import HardwareDevices
from .dataset import open_dataset_input
from .experiment import load_project_plan
from .host import capture_host_lock
from .project_folders import safe_child
from .sharpness import focus_plan, focus_preview
from .simulated_acquisition import SimulatedDevices
from .validation import ProjectError, object_fields


def indexed_image(folder, *, latest=False):
    stream = open_dataset_input(safe_child(folder, 'frames.csv'))
    with TextIOWrapper(stream, encoding='utf-8', newline='') as index:
        rows = csv.DictReader(index)
        row = next(rows, None)
        if latest:
            for following in rows:
                if following.get('acquisition_order'):
                    row = following

    if not row or not row.get('path'):
        raise ProjectError('The frame index has no saved image yet.', 404)

    parts = row['path'].split('/')
    if parts[0] != 'images' or not parts[-1].endswith('.tif'):
        raise ProjectError('Invalid image path in the frame index.')

    image = folder
    for part in parts:
        image = safe_child(image, part)
    return image


def require_profile_inputs(plan):
    for camera in plan.as_dict()['cameras']:
        if 'triggerInput' not in camera['profile']:
            slot = camera['alias']
            message = (
                f'Choose Trigger input in the Camera Profile for {slot}, '
                'then save its assignment before physical capture.'
            )
            raise ProjectError(message)


class ProjectRun:
    def __init__(self, controller, project_folder, scratch):
        self.controller = controller
        self.project_folder = project_folder
        self.scratch = scratch
        self.preview_count = 0
        self.preview = None

    def response(self, snapshot):
        result = asdict(snapshot)
        count = sum(camera.saved for camera in snapshot.cameras)
        if not count or not snapshot.output_directory:
            return result

        folder = Path(snapshot.output_directory)
        try:
            if self.scratch is None:
                image = indexed_image(folder)
                result['image'] = image.relative_to(self.project_folder).as_posix()
            elif self.preview_count != count:
                image = indexed_image(folder, latest=True)
                score, png = focus_preview(image)
                self.preview = {
                    'score': score,
                    'png': base64.b64encode(png).decode('ascii'),
                }
                self.preview_count = count
        except (OSError, ProjectError, csv.Error, UnicodeError) as error:
            result['preview_error'] = str(error)

        if self.scratch is not None:
            result['focus'] = self.preview
        return result


def acquisition_routes(projects, lock_path, demo, payload, registry=None):
    api = Blueprint('capture', __name__, url_prefix='/api/projects/<project>/capture')
    device_factory = SimulatedDevices if demo else partial(HardwareDevices, registry=registry)
    source = 'simulated' if demo else 'hardware'
    sessions = {}
    latest = {}
    guard = threading.RLock()

    def session(project, token):
        key = (project, token)
        if key not in sessions:
            raise ProjectError('Unknown project capture.', 404)
        return sessions[key]

    @api.post('/apply')
    def apply_settings(project):
        body = payload()
        object_fields(body, ('revision', 'start'), ('revision',))
        with projects.capture_project(project, body['revision']) as folder:
            plan = load_project_plan(
                folder,
                {'projects': folder},
                {'root': 'projects', 'folder': 'images'},
                start=body.get('start', 'software'),
            ).as_dict()

        result = {'source': source, 'ready': False, 'commands': []}
        try:
            with capture_host_lock(lock_path):
                selector = plan['opensync']['device']
                if demo:
                    devices = SimulatedDevices(selector)
                    try:
                        devices.program(plan)
                    finally:
                        devices.close()
                else:
                    devices = device_factory(selector, result['commands'])
                    devices.apply_idle(plan)

                result['ready'] = True
        except Timeout as error:
            raise ProjectError('The capture host is busy.', 409) from error
        except Exception as error:
            result['error'] = str(error)

        return jsonify(result)

    @api.get('/current')
    def current(project):
        selected = {}
        with guard:
            for kind in ('run', 'sharpness'):
                token = latest.get((project, kind))
                if token is not None:
                    selected[kind] = session(project, token), token

        captures = {}
        for kind, (active, token) in selected.items():
            captures[kind] = active.response(active.controller.snapshot(token))
        return jsonify(captures)

    @api.post('/<uuid:run_id>')
    def start(project, run_id):
        body = payload()
        object_fields(body, ('revision', 'start', 'focus_camera'), ('revision',))
        token = str(run_id)
        with guard:
            if (project, token) in sessions:
                active = session(project, token)
                return jsonify(active.response(active.controller.snapshot(token)))

            focusing = 'focus_camera' in body
            kind = 'sharpness' if focusing else 'run'
            previous = latest.get((project, kind))
            if focusing and previous is not None:
                old = session(project, previous)
                status = old.controller.snapshot(previous)
                if status.state != 'Finalized' or status.cleanup_required:
                    raise ProjectError('The capture host is busy.', 409)
                old.scratch.cleanup()
                del sessions[project, previous]
                del latest[project, kind]

            scratch = None
            with projects.capture_project(project, body['revision']) as folder:
                try:
                    if focusing:
                        scratch = tempfile.TemporaryDirectory(prefix='opencapture-focus-')
                        roots = {'projects': Path(scratch.name)}
                        plan = focus_plan(folder, roots, body['focus_camera'])
                    else:
                        roots = {'projects': folder}
                        destination = {'root': 'projects', 'folder': 'images'}
                        plan = load_project_plan(
                            folder,
                            roots,
                            destination,
                            start=body.get('start', 'software'),
                        )

                    if not demo:
                        require_profile_inputs(plan)

                    controller = AcquisitionController(
                        roots,
                        device_factory,
                        lock_path,
                        capture_source=source,
                    )
                    snapshot = controller.start(token, plan)
                except BaseException:
                    if scratch is not None:
                        scratch.cleanup()
                    raise

            active = ProjectRun(controller, folder, scratch)
            sessions[project, token] = active
            latest[project, kind] = token
            return jsonify(active.response(snapshot)), 201

    @api.get('/<uuid:run_id>')
    def status(project, run_id):
        token = str(run_id)
        with guard:
            active = session(project, token)

        return jsonify(active.response(active.controller.snapshot(token)))

    @api.post('/<uuid:run_id>/stop')
    def stop(project, run_id):
        object_fields(payload(), ())
        token = str(run_id)
        with guard:
            active = session(project, token)
            snapshot = active.controller.stop(token)
            if snapshot.cleanup_required:
                active.controller.retry_cleanup(token)
                snapshot = active.controller.snapshot(token)
            return jsonify(active.response(snapshot))

    @api.post('/<uuid:run_id>/close')
    def close_focus(project, run_id):
        object_fields(payload(), ())
        token = str(run_id)
        with guard:
            active = session(project, token)
            if active.scratch is None:
                raise ProjectError('This capture is a recorded project run.')
            snapshot = active.controller.snapshot(token)
            if snapshot.state != 'Finalized' or snapshot.cleanup_required:
                raise ProjectError('Wait for the camera and OpenSync to stop before closing.', 409)

            active.scratch.cleanup()
            del sessions[project, token]
            latest.pop((project, 'sharpness'), None)
        return '', 204

    return api
