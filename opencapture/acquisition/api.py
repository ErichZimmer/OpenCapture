"""
Expose project-scoped capture, idle apply and focus sessions to the workspace.
"""

import base64
import csv
import tempfile
import threading
from concurrent.futures import wait
from contextlib import contextmanager
from dataclasses import asdict
from functools import cache, partial
from io import BytesIO
from pathlib import Path
from time import monotonic

from filelock import Timeout
from flask import Blueprint, jsonify, send_file
from PIL import Image

from ..adapters.registry import selected_synchronizer
from ..adapters.synchronizer import SynchronizerOpenError
from ..experiment import (
    load_project_plan,
    project_experiment,
    resolve_acquisition,
)
from ..host import capture_host_lock, start_device_operation
from ..projects.folders import project_capture_lock, safe_child
from ..projects.store import write_record
from ..validation import ProjectError, object_fields
from .controller import AcquisitionController
from .hardware import HardwareDevices
from .sharpness import focus_plan, focus_preview
from .simulated import SimulatedDevices

APPLY_CONNECT_TIMEOUT = 5.0
APPLY_PROGRAM_TIMEOUT = 60.0
APPLY_CLEANUP_TIMEOUT = 5.0


class IdleApply:
    def __init__(self, project, lock_path):
        self.project = project
        self.owner = capture_host_lock(lock_path)
        self.connected = threading.Event()
        self.cancelled = threading.Event()
        self.devices = None
        self.operation = None
        self.error = None
        self.commands = []

    def program(self, factory, plan, demo, connect_deadline):
        selector = plan['synchronizer']['device']
        try:
            if demo:
                self.devices = factory(selector)
            else:
                self.devices = factory(selector, transcript=self.commands)
            self.connected.set()

            if monotonic() >= connect_deadline:
                raise RuntimeError('Synchronizer discovery or connection timed out.')
            if self.cancelled.is_set():
                return

            if demo:
                self.devices.program(plan)
            else:
                self.devices.send(plan, self.cancelled)
        except SynchronizerOpenError as error:
            self.devices = error.adapter
            self.error = str(error)
        except Exception as error:
            self.error = str(error) or type(error).__name__
        finally:
            self.connected.set()
            self.close()

    def close(self):
        if self.devices is not None:
            self.devices.close()
            self.devices = None

        self.owner.release()

    def apply(self, factory, plan, demo):
        try:
            self.owner.acquire()
        except Timeout as error:
            raise ProjectError('The capture host is busy.', 409) from error

        deadline = monotonic() + APPLY_CONNECT_TIMEOUT
        self.operation = start_device_operation(
            partial(self.program, factory, plan, demo, deadline),
            'synchronizer-idle-apply',
        )
        if not self.connected.wait(max(0, deadline - monotonic())):
            self.cancelled.set()
            if self.operation.done():
                self.operation.result()
            raise RuntimeError('Synchronizer discovery or connection timed out.')

        done, _ = wait([self.operation], timeout=APPLY_PROGRAM_TIMEOUT)
        if not done:
            self.cancelled.set()
            raise RuntimeError('Synchronizer settings or cleanup timed out.')

        self.operation.result()

    def finish(self):
        if self.operation.done() and self.owner.is_locked:
            self.operation = start_device_operation(self.close, 'synchronizer-apply-cleanup')

        done, _ = wait([self.operation], timeout=APPLY_CLEANUP_TIMEOUT)
        if not done:
            raise RuntimeError('Waiting for the outstanding synchronizer operation.')

        self.operation.result()


@contextmanager
def frame_index(folder):
    path = safe_child(folder, 'frames.csv')
    with path.open(encoding='utf-8', newline='') as index:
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
    suffix = Path(parts[-1]).suffix.lower()
    if parts[0] != 'images' or suffix not in ('.tif', '.tiff'):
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
                f'Choose Trigger input in the Camera Profile for {slot} '
                'before physical capture.'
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
        saved = any(camera.saved for camera in snapshot.cameras)
        if self.scratch is None and saved and not snapshot.review_pending:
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
                # Release the files before scoring so confirmation and Close
                # can replace or remove them while the preview is encoded.
                with self.controller.preview_lock:
                    folder = Path(snapshot.output_directory)
                    image, _ = indexed_frame(folder, latest=True)
                    contents = image.read_bytes()
                score, png = focus_preview(BytesIO(contents))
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
    # One server may still owe a report when it starts another run here.
    project_lock = cache(project_capture_lock)

    def device_factory(plan):
        if demo:
            return SimulatedDevices

        sync = plan['synchronizer']
        adapter = selected_synchronizer(sync['profile']['adapter'], registry)
        adapter.validate_selector(sync['device'])
        return partial(HardwareDevices, adapter_class=adapter, registry=registry)

    def session(project, token):
        key = (project, token)
        if key not in sessions:
            raise ProjectError('Unknown project capture.', 404)
        return sessions[key]

    def finish_apply(project):
        nonlocal pending_apply
        if pending_apply is None:
            return

        if pending_apply.owner.is_locked:
            if pending_apply.project != project:
                raise ProjectError('The capture host is reserved by another project.', 409)

            pending_apply.finish()

        pending_apply = None

    @api.get('/timing')
    def requested_timing(project):
        # capture_project also creates the output folder. Inspection only
        # needs the manifest lock and the same saved setup and profiles.
        with projects.lock:
            folder = projects._folder(project)
            saved, catalog = projects._project_data(project, folder)
            library = projects.library.read()
            document = project_experiment(
                folder,
                destination=None,
                synchronizer_profiles=library['profiles'],
                camera_profiles=library['cameraProfiles'],
            )
            plan = resolve_acquisition(document)

        sequence = plan['sequence']
        return jsonify(
            revision=saved['revision'],
            outputs=plan['synchronizer']['outputs'],
            functions=catalog['outputFunctions'],
            clock_params=sequence['clock_params'],
            pulse_params=sequence['pulse_params'],
            warm_up_triggers=plan['capture']['warm_up_triggers'] or 0,
            trigger_skips=plan['capture']['trigger_skips'] or 0,
        )

    @api.post('/apply/cleanup')
    def cleanup_apply(project):
        object_fields(payload(), ())
        if not apply_guard.acquire(blocking=False):
            raise ProjectError('The capture host is busy.', 409)

        try:
            finish_apply(project)
        except Exception as error:
            raise ProjectError(f'Synchronizer cleanup remains pending: {error}', 409) from error
        finally:
            apply_guard.release()
        return '', 204

    @api.post('/apply')
    def apply_settings(project):
        nonlocal pending_apply
        body = payload()
        object_fields(body, ('revision', 'start'), ('revision',))
        with projects.capture_project(project, body['revision']) as folder:
            library = projects.library.read()
            plan = load_project_plan(
                folder,
                {'projects': folder},
                {'root': 'projects', 'folder': 'images'},
                start=body.get('start', 'software'),
                synchronizer_profiles=library['profiles'],
                camera_profiles=library['cameraProfiles'],
            ).as_dict()

            sync = plan['synchronizer']
            timing = {
                'revision': body['revision'],
                'adapter': sync['profile']['adapter'],
                'device': sync['device'],
                'clock_params': plan['sequence']['clock_params'],
                'pulse_params': plan['sequence']['pulse_params'],
            }
            write_record(safe_child(folder, 'synchronizer-timing.json'), timing)

        result = {'source': source, 'ready': False, 'commands': []}
        if plan['synchronizer']['laser_profile']['kind'] == 'diode':
            events = plan['sequence']['events_per_sample']
            width = next(e['illumination_duration_us'] for e in events if e['illumination_output'])
            result['illumination'] = (
                f'Diode pulse width: {width:g} µs. Pulse energy control is unsupported.'
            )

        if not apply_guard.acquire(blocking=False):
            raise ProjectError('The capture host is busy.', 409)

        try:
            finish_apply(project)

            applying = IdleApply(project, lock_path)
            try:
                applying.apply(device_factory(plan), plan, demo)
            finally:
                result['commands'] = [
                    {**record, 'raw': list(record.get('raw', []))}
                    for record in applying.commands.copy()
                ]
                if applying.owner.is_locked:
                    pending_apply = applying
                if applying.error:
                    result['error'] = applying.error

            result['ready'] = 'error' not in result
        except ProjectError:
            raise
        except Exception as error:
            cause = result.get('error', '')
            result['error'] = f'{cause} {error}'.strip()
            if pending_apply is not None:
                result['error'] += ' Host reserved until cleanup succeeds.'
                result['cleanup_required'] = True
        finally:
            apply_guard.release()

        return jsonify(result)

    @api.get('/current')
    def current(project):
        selected = {}
        captures = {}
        reservation = pending_apply
        if reservation and reservation.project == project and reservation.owner.is_locked:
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
            raise ProjectError('Wait for the camera and synchronizer to stop before closing.', 409)

        if snapshot.report_pending:
            active.controller.retry_cleanup(token)
            snapshot = active.controller.snapshot(token)

        with active.controller.preview_lock:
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
                library = projects.library.read()
                if focusing:
                    scratch = tempfile.TemporaryDirectory(prefix='opencapture-focus-')
                    roots = {'projects': Path(scratch.name)}
                    plan = focus_plan(
                        folder,
                        roots,
                        body['focus_camera'],
                        library['profiles'],
                        library['cameraProfiles'],
                    )
                else:
                    roots = {'projects': folder}
                    destination = {'root': 'projects', 'folder': 'images'}
                    plan = load_project_plan(
                        folder,
                        roots,
                        destination,
                        start=body.get('start', 'software'),
                        synchronizer_profiles=library['profiles'],
                        camera_profiles=library['cameraProfiles'],
                    )

                if not demo:
                    resolved = plan.as_dict()
                    require_profile_inputs(resolved)

                controller = AcquisitionController(
                    roots,
                    device_factory(plan.as_dict()),
                    lock_path,
                    capture_source=source,
                    focus_preview=focusing,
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

                    snapshot = controller.start(
                        token, plan, project_lock=project_lock(folder),
                    )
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
        fields = ('revision', 'start', 'focus_camera')
        object_fields(body, fields, ('revision',))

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
            try:
                if focusing and previous is not None:
                    retire_focus(project, previous)
                elif previous is not None:
                    active = session(project, previous)
                    snapshot = active.controller.snapshot(previous)
                    if snapshot.state != 'Finalized' or snapshot.cleanup_required:
                        raise ProjectError('The capture host is busy.', 409)
                    if snapshot.review_pending:
                        raise ProjectError('Close and save the buffered capture first.', 409)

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

    @api.get('/<uuid:run_id>/review')
    def review(project, run_id):
        token = str(run_id)
        with guard:
            active = session(project, token)

        return jsonify(active.controller.review(token))

    @api.get('/<uuid:run_id>/review/<slot>/<int:order>')
    def review_frame(project, run_id, slot, order):
        token = str(run_id)
        with guard:
            active = session(project, token)

        pixels = active.controller.review_frame(token, slot, order)
        stream = BytesIO()
        Image.fromarray(pixels).save(stream, format='PNG')
        stream.seek(0)
        response = send_file(stream, mimetype='image/png', max_age=0)
        response.cache_control.no_store = True
        return response

    @api.post('/<uuid:run_id>/review/save')
    def save_review(project, run_id):
        body = payload()
        object_fields(body, ('removed_samples',), ('removed_samples',))
        token = str(run_id)
        with guard:
            active = session(project, token)

        snapshot = active.controller.save_review(token, body['removed_samples'])
        return jsonify(active.response(snapshot))

    @api.post('/<uuid:run_id>/close')
    def close_focus(project, run_id):
        object_fields(payload(), ())
        token = str(run_id)
        key = project, token
        with guard:
            finished_submission = key in finished

        if not finished_submission:
            with admission:
                if key not in finished:
                    retire_focus(project, token)

        with guard:
            project_key = project, 'sharpness'
            pending = preparing.get(project_key)
            if pending and pending['run_id'] != token:
                raise ProjectError('Another Sharpness session is preparing.', 409)

            current_token = latest.get(project_key)
            if current_token is not None and current_token != token:
                active = session(project, current_token)
                current = active.controller.snapshot(current_token)
                if current.state != 'Finalized' or current.cleanup_required:
                    raise ProjectError('The current Sharpness session is still active.', 409)

        return '', 204

    def busy_projects():
        with guard:
            busy = {project for project, _ in preparing}
            for (project, token), session_run in sessions.items():
                snapshot = session_run.controller.snapshot(token)
                if snapshot.uses_project:
                    busy.add(project)

        return busy

    return api, busy_projects
