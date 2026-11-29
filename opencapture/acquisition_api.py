"""
Expose project-scoped capture, idle apply and focus sessions to the workspace.
"""

import base64
import csv
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict
from functools import partial
from io import TextIOWrapper
from pathlib import Path

from filelock import Timeout
from flask import Blueprint, jsonify

from .acquisition import AcquisitionController
from .acquisition_hardware import HardwareDevices
from .dataset import open_dataset_input
from .experiment import load_project_plan, require_saved_synchronizer
from .host import capture_host_lock
from .project_folders import safe_child
from .sharpness import focus_plan, focus_preview
from .simulated_acquisition import SimulatedDevices
from .validation import ProjectError, object_fields


@contextmanager
def frame_index(folder):
    stream = open_dataset_input(safe_child(folder, 'frames.csv'))
    with TextIOWrapper(stream, encoding='utf-8', newline='') as index:
        yield csv.DictReader(index)


def indexed_frame(folder, *, latest=False, slot=None, order=None, relative=None):
    with frame_index(folder) as rows:
        selected = None
        for row in rows:
            if not row.get('path') or not row.get('acquisition_order'):
                continue
            if relative is not None and row['path'] != relative:
                continue
            identity = row['camera_slot'], row['acquisition_order']
            if slot is not None and (slot, order) != identity:
                continue

            selected = row
            if not latest:
                break

    if selected is None:
        raise ProjectError('The frame index has no matching saved image.', 404)

    parts = selected['path'].split('/')
    if parts[0] != 'images' or not parts[-1].endswith('.tif'):
        raise ProjectError('Invalid image path in the frame index.')

    image = folder
    for part in parts:
        image = safe_child(image, part)
    return image, selected


def require_profile_inputs(plan):
    for camera in plan['cameras']:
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
        first_image = result.pop('first_image')
        if self.scratch is None and any(camera.saved for camera in snapshot.cameras):
            folder = Path(snapshot.output_directory)
            result['image_folder'] = folder.relative_to(self.project_folder).as_posix()
            if first_image and Path(first_image).is_relative_to(folder):
                result['image'] = Path(first_image).relative_to(self.project_folder).as_posix()

        if self.scratch is not None and self.preview:
            result['focus'] = self.preview
        return result

    def focus_image(self, snapshot):
        count = sum(camera.saved for camera in snapshot.cameras)
        if count and self.preview_count != count:
            try:
                image, _ = indexed_frame(Path(snapshot.output_directory), latest=True)
                score, png = focus_preview(image)
            except FileNotFoundError as error:
                message = 'The selected Sharpness preview is no longer available.'
                raise ProjectError(message, 404) from error

            self.preview = {
                'score': score,
                'png': base64.b64encode(png).decode('ascii'),
            }
            self.preview_count = count
        return self.preview


def acquisition_routes(projects, lock_path, demo, payload, registry=None):
    api = Blueprint('capture', __name__, url_prefix='/api/projects/<project>/capture')
    device_factory = SimulatedDevices if demo else partial(HardwareDevices, registry=registry)
    source = 'simulated' if demo else 'hardware'
    sessions = {}
    latest = {}
    pending_reports = set()
    guard = threading.Lock()
    admission = threading.Lock()
    handoff = threading.Lock()
    preparing = {}
    finished = {}
    apply_guard = threading.Lock()
    pending_apply = None

    def session(project, token):
        key = (project, token)
        if key not in sessions:
            raise ProjectError('Unknown project capture.', 404)
        return sessions[key]

    def release_apply(project, devices, owner):
        nonlocal pending_apply
        try:
            devices.close()
            owner.release()
        except Exception:
            pending_apply = project, devices, owner
            raise

        pending_apply = None

    def finish_apply(project):
        if pending_apply is None:
            return

        owner_project, devices, owner = pending_apply
        if project != owner_project:
            raise ProjectError('The capture host is reserved by another project.', 409)

        release_apply(project, devices, owner)

    @api.post('/apply/cleanup')
    def cleanup_apply(project):
        object_fields(payload(), ())
        if not apply_guard.acquire(blocking=False):
            raise ProjectError('The capture host is busy.', 409)

        try:
            finish_apply(project)
        except Exception as error:
            raise ProjectError(f'OpenSync cleanup remains pending: {error}', 409) from error
        finally:
            apply_guard.release()
        return '', 204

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

        if not demo:
            require_saved_synchronizer(plan)

        result = {'source': source, 'ready': False, 'commands': []}
        if plan['opensync']['laser_profile']['kind'] == 'diode':
            events = plan['sequence']['events_per_sample']
            width = next(e['illumination_duration_us'] for e in events if e['illumination_output'])
            result['illumination'] = (
                f'Diode pulse width: {width:g} µs. Pulse energy control is unsupported.'
            )

        if not apply_guard.acquire(blocking=False):
            raise ProjectError('The capture host is busy.', 409)

        try:
            finish_apply(project)

            owner = capture_host_lock(lock_path)
            owner.acquire()
            try:
                selector = plan['opensync']['device']
                if demo:
                    devices = device_factory(selector)
                else:
                    devices = device_factory(selector, result['commands'])
            except BaseException:
                owner.release()
                raise

            try:
                devices.program(plan)
            except Exception as error:
                result['error'] = str(error)
            finally:
                release_apply(project, devices, owner)

            result['ready'] = 'error' not in result
        except Timeout as error:
            raise ProjectError('The capture host is busy.', 409) from error
        except ProjectError:
            raise
        except Exception as error:
            if pending_apply is None:
                result['error'] = str(error)
            else:
                cause = result.get('error', '')
                result['error'] = f'{cause} Host reserved until cleanup succeeds: {error}'.strip()
                result['cleanup_required'] = True
        finally:
            apply_guard.release()

        return jsonify(result)

    @api.get('/current')
    def current(project):
        selected = {}
        captures = {}
        reservation = pending_apply
        if reservation is not None and reservation[0] == project:
            captures['apply_cleanup_required'] = True

        with guard:
            reports = [
                (token, session(project, token))
                for owner, token in pending_reports
                if owner == project
            ]
            for kind in ('run', 'sharpness'):
                key = project, kind
                if key in preparing:
                    captures[kind] = preparing[key]
                    continue

                token = latest.get(key)
                if token is not None:
                    selected[kind] = session(project, token), token

        for kind, (active, token) in selected.items():
            captures[kind] = active.response(active.controller.snapshot(token))

        if reports:
            captures['pending_reports'] = [
                active.response(active.controller.snapshot(token))
                for token, active in reports
            ]

        return jsonify(captures)

    def retire_focus(project, token):
        active = session(project, token)
        if active.scratch is None:
            raise ProjectError('This capture is a recorded project run.')

        snapshot = active.controller.snapshot(token)
        if snapshot.state != 'Finalized' or snapshot.cleanup_required:
            raise ProjectError('Wait for the camera and OpenSync to stop before closing.', 409)

        if snapshot.report_pending:
            active.controller.retry_cleanup(token)
            snapshot = active.controller.snapshot(token)

        active.scratch.cleanup()
        terminal = asdict(snapshot)
        terminal.pop('first_image')
        terminal['output_directory'] = None
        with guard:
            finished[project, token] = terminal
            del sessions[project, token]
            del latest[project, 'sharpness']

    def prepare_run(project, token, body, focusing):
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
                    resolved = plan.as_dict()
                    require_profile_inputs(resolved)

                controller = AcquisitionController(
                    roots,
                    device_factory,
                    lock_path,
                    capture_source=source,
                )
                active = ProjectRun(controller, folder, scratch)
                kind = 'sharpness' if focusing else 'run'

                # Project reads can block. Order just the hardware handoff
                # against cancellation of the submitted UUID.
                with handoff:
                    if (project, token) in finished:
                        if scratch is not None:
                            scratch.cleanup()
                        return jsonify(finished[project, token])

                    snapshot = controller.start(token, plan)
                    with guard:
                        previous = latest.get((project, 'run'))
                        if kind == 'run' and previous is not None:
                            earlier = session(project, previous)
                            if earlier.controller.snapshot(previous).report_pending:
                                pending_reports.add((project, previous))

                        sessions[project, token] = active
                        latest[project, kind] = token
            except BaseException:
                if scratch is not None:
                    scratch.cleanup()
                raise

        return jsonify(active.response(snapshot)), 201

    @api.post('/<uuid:run_id>')
    def start(project, run_id):
        body = payload()
        object_fields(body, ('revision', 'start', 'focus_camera'), ('revision',))
        token = str(run_id)
        key = project, token
        with admission:
            with guard:
                if key in finished:
                    return jsonify(finished[key])
                if key in sessions:
                    active = sessions[key]
                    return jsonify(active.response(active.controller.snapshot(token)))

            focusing = 'focus_camera' in body
            kind = 'sharpness' if focusing else 'run'
            project_key = project, kind
            previous = latest.get(project_key)
            if focusing and previous is not None:
                retire_focus(project, previous)

            try:
                if not focusing and previous is not None:
                    active = session(project, previous)
                    snapshot = active.controller.snapshot(previous)
                    if snapshot.state != 'Finalized' or snapshot.cleanup_required:
                        raise ProjectError('The capture host is busy.', 409)

                with guard:
                    if key in finished:
                        return jsonify(finished[key])

                    preparing[project_key] = {
                        'run_id': token,
                        'state': 'Preparing',
                        'cameras': [],
                    }

                return prepare_run(project, token, body, focusing)
            except Exception as error:
                with guard:
                    if key not in sessions and key not in finished:
                        finished[key] = {
                            'run_id': token,
                            'state': 'Finalized',
                            'outcome': 'failure',
                            'faults': [str(error)],
                            'cameras': [],
                        }
                raise
            finally:
                with guard:
                    preparing.pop(project_key, None)

    @api.get('/<uuid:run_id>')
    def status(project, run_id):
        token = str(run_id)
        with guard:
            if (project, token) in finished:
                return jsonify(finished[project, token])

            for kind in ('run', 'sharpness'):
                pending = preparing.get((project, kind))
                if pending and pending['run_id'] == token:
                    return jsonify(pending)

            active = session(project, token)

        return jsonify(active.response(active.controller.snapshot(token)))

    @api.post('/<uuid:run_id>/stop')
    def stop(project, run_id):
        body = payload()
        object_fields(body, ('sharpness',))
        focusing = body.get('sharpness', False)
        if type(focusing) is not bool:
            raise ProjectError('Expected a boolean Sharpness stop flag.')

        token = str(run_id)
        key = project, token

        with handoff:
            with guard:
                if key not in sessions:
                    if key not in finished:
                        finished[key] = {
                            'run_id': token,
                            'state': 'Finalized',
                            'outcome': 'abort',
                            'stop_requested': True,
                            'cleanup_required': False,
                            'cameras': [],
                        }

                    kind = 'sharpness' if focusing else 'run'
                    project_key = project, kind
                    pending = preparing.get(project_key)
                    if pending and pending['run_id'] == token:
                        del preparing[project_key]
                    return jsonify(finished[key])

                active = session(project, token)
                if focusing and active.scratch is None:
                    raise ProjectError('This capture is a recorded project run.', 409)

        snapshot = active.controller.stop(token)
        if snapshot.cleanup_required or snapshot.report_pending:
            active.controller.retry_cleanup(token)
            snapshot = active.controller.snapshot(token)
            if not snapshot.report_pending:
                with guard:
                    pending_reports.discard(key)

        return jsonify(active.response(snapshot))

    @api.get('/<uuid:run_id>/focus')
    def focus_image(project, run_id):
        token = str(run_id)
        with guard:
            active = session(project, token)
            if active.scratch is None:
                raise ProjectError('This run has no Sharpness preview.', 404)

        preview = active.focus_image(active.controller.snapshot(token))
        return jsonify(focus=preview)

    @api.post('/<uuid:run_id>/close')
    def close_focus(project, run_id):
        object_fields(payload(), ())
        token = str(run_id)
        with guard:
            if (project, token) in finished:
                return '', 204

        with admission:
            if (project, token) not in finished:
                retire_focus(project, token)

        return '', 204

    return api
