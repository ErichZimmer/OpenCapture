import csv
import os
import uuid
from io import BytesIO
from pathlib import Path

from filelock import Timeout
from flask import Flask, jsonify, render_template, request, send_file, url_for
from PIL import Image
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from .acquisition.api import acquisition_routes, frame_index, indexed_frame
from .adapters.discovery import DeviceInventory
from .adapters.cti import producer_paths
from .adapters.registry import AdapterRegistry
from .calibration.api import calibration_routes
from .calibration.hardware import hardware_rig_factory
from .calibration.rig import FixtureRig
from .calibration.service import CalibrationService
from .host import capture_host_lock, capture_lock_path
from .profiles.library import ProfileLibrary
from .projects.folder_picker import DesktopPicker
from .projects.folders import browse_directory, child_folders, default_project_root, outside_state
from .projects.store import MAX_RECORD_BYTES, ProjectStore
from .user_state import UserState
from .validation import ACQUISITION_DEFAULTS, ProjectError, object_fields

BROWSER_TYPES = {
    '.js': 'text/javascript',
    '.mjs': 'text/javascript',
    '.css': 'text/css',
    '.html': 'text/html',
    '.svg': 'image/svg+xml',
}


def project_payload():
    limit = request.max_content_length
    if request.is_json and request.content_length is None and limit is not None:
        # Werkzeug stops reading at its limit. Probe one extra byte to distinguish
        # an exact fit from a truncated stream, then let Flask parse the cached body.
        request.max_content_length = limit + 1
        if len(request.get_data()) > limit:
            raise RequestEntityTooLarge()

    return request.get_json()


def has_frame_index(directory):
    if not (directory / 'frames.csv').is_file():
        return False

    try:
        with frame_index(directory) as rows:
            fields = rows.fieldnames or ()
    except (csv.Error, UnicodeDecodeError):
        return False
    return {'path', 'camera_slot', 'acquisition_order'}.issubset(fields)


def create_app(
    project_root=None,
    *,
    profile_root=None,
    demo=False,
    inventory=None,
    capture_rig=None,
    capture_lock=None,
    user_state=None,
):
    app = Flask(__name__)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_RECORD_BYTES,
        TRUSTED_HOSTS=['localhost', '127.0.0.1', '[::1]'],
    )

    home_state = (
        user_state.root if user_state is not None else (Path.home() / '.opencapture').resolve()
    )
    default_root = default_project_root(home_state)
    requested_root = project_root or os.environ.get('OPENCAPTURE_PROJECT_ROOT') or default_root
    root = outside_state(requested_root, home_state)

    capture_lock = capture_lock_path(capture_lock, home_state)

    profile_root = profile_root or os.environ.get('OPENCAPTURE_PROFILE_ROOT')

    profile_root = Path(profile_root).expanduser().resolve() if profile_root else None
    home_profiles = profile_root is None or profile_root == home_state / 'profiles'

    if not home_profiles and profile_root.is_relative_to(home_state):
        message = 'Choose a separate profile library outside the OpenCapture app-data folder.'
        raise ProjectError(message, 409)

    if user_state is None:
        user_state = UserState(home_state)
    user_state.verify()

    registry = AdapterRegistry(user_state)
    if inventory is None and not demo:
        inventory = DeviceInventory(capture_lock, registry)
    elif isinstance(inventory, DeviceInventory) and inventory.adapters is not None:
        registry = inventory.adapters

    profiles = ProfileLibrary(
        profile_root,
        state=user_state if home_profiles else None,
        adapters=registry,
    )
    projects = ProjectStore(root, profiles, inventory, demo=demo, user_state=user_state)
    picker = DesktopPicker()
    
    if capture_rig is None:
        capture_rig = FixtureRig if demo else hardware_rig_factory(registry=registry)

    calibration = CalibrationService(projects, capture_rig, capture_lock)
    app.register_blueprint(calibration_routes(calibration, project_payload))
    capture, busy_projects = acquisition_routes(
        projects, capture_lock, demo, project_payload, registry,
    )
    app.register_blueprint(capture)

    @app.get('/')
    def workspace():
        return render_template('index.html', acquisition_defaults=ACQUISITION_DEFAULTS)

    @app.get('/api/projects')
    def list_projects():
        return jsonify(projects.list_projects())

    @app.get('/api/projects/registry/entries')
    def registered_projects():
        return jsonify(projects=projects.registered_projects())

    @app.post('/api/projects/remove')
    def remove_projects():
        body = project_payload()
        reservation = capture_host_lock(capture_lock)
        try:
            reservation.acquire()
        except Timeout as error:
            message = 'Finish the active capture or camera utility first.'
            raise ProjectError(message, 409) from error

        try:
            return jsonify(projects.remove(body, busy_projects()))
        finally:
            reservation.release()

    @app.get('/api/folders')
    def folders():
        return jsonify(child_folders(projects.root, request.args.get('path', '')))

    @app.post('/api/folders/pick')
    def open_folder_picker():
        body = project_payload()
        # Accept the former path field from clients that have not refreshed yet.
        object_fields(body, ('id', 'purpose', 'initial'))

        purpose = body.get('purpose', 'parent')
        if purpose not in ('parent', 'load', 'adapter'):
            raise ProjectError('Unknown desktop picker action.')

        token = body.get('id', str(uuid.uuid4()))
        try:
            if not isinstance(token, str) or str(uuid.UUID(token)) != token:
                raise ValueError
        except ValueError as error:
            raise ProjectError('Invalid desktop picker ID.') from error

        try:
            home = Path.home()
            if not home.is_absolute() or not home.is_dir():
                raise OSError("The capture host user's home directory is unavailable.")
            picker_id = picker.start(home, token, purpose)
        except (OSError, RuntimeError) as error:
            app.logger.warning('Cannot open the capture-host picker: %s', error)
            message = 'The desktop picker is unavailable on the capture host.'
            raise ProjectError(message, 503) from error

        return jsonify(id=picker_id)

    @app.route('/api/folders/pick/<token>', methods=['GET', 'DELETE'])
    def desktop_folder_result(token):
        if request.method == 'DELETE':
            picker.cancel(token)
            return '', 204

        try:
            result = picker.result(token)
        except ProjectError:
            raise
        except (OSError, ValueError) as error:
            message = 'The desktop picker is unavailable on the capture host.'
            raise ProjectError(message, 503) from error

        purpose = result.pop('purpose', None)
        if purpose == 'parent' and result.get('path'):
            result['path'] = str(projects.parent(result['path']))

        return jsonify(result)

    @app.post('/api/folders/browse')
    def browse_parent_folders():
        body = project_payload()
        object_fields(body, ('path', 'initial'))

        return jsonify(browse_directory(projects.root, body))

    @app.get('/api/profiles')
    def list_profiles():
        return jsonify(profiles.read())

    @app.route('/api/profiles/<category>/<identifier>', methods=['PUT', 'DELETE'])
    def change_profile(category, identifier):
        body = project_payload()
        delete = request.method == 'DELETE'
        library = profiles.change(category, identifier, body, delete)

        return jsonify(library)

    @app.get('/api/adapters')
    def adapters():
        refresh = request.args.get('refresh') == '1'
        if inventory is None:
            return jsonify(devices=[], cameraDevices=[], issues=[], producers=[])
        result = inventory.snapshot(refresh=refresh)
        if 'producers' not in result:
            state = registry.state if registry is not None else None
            producers = [str(path) for path in producer_paths(state)]
            result = {**result, 'producers': producers}

        return jsonify(result)

    def adapter_library():
        return registry or AdapterRegistry(UserState(home_state))

    @app.get('/api/adapters/library')
    def list_managed_adapters():
        return jsonify(adapter_library().catalog())

    @app.put('/api/adapters/library/<identifier>')
    def save_managed_adapter(identifier):
        body = project_payload()
        required = ('name', 'revision')
        object_fields(body, (*required, 'fileSelection'), required)

        token = body.get('fileSelection')
        source = picker.selected_file(token) if token is not None else None
        result = adapter_library().save(
            identifier,
            body['name'],
            body['revision'],
            source,
        )
        
        if token is not None:
            picker.cancel(token)

        return jsonify(result)

    @app.get('/api/projects/<identifier>/devices')
    def project_devices(identifier):
        if not demo:
            inventory.snapshot(refresh=True)

        return jsonify(projects.load(identifier))

    @app.post('/api/projects/open')
    def open_project_directory():
        body = project_payload()
        object_fields(body, ('path',), ('path',))
        return jsonify(projects.open_directory(body['path']))

    @app.get('/api/projects/<identifier>')
    def load_project(identifier):
        return jsonify(projects.load(identifier))

    @app.get('/api/projects/<identifier>/files')
    def list_files(identifier):
        path = request.args.get('path', '')
        entries = projects.files(identifier, path)
        run, separator, subfolder = (path + '/').partition('/images/')
        
        if not separator or not run.startswith('images/'):
            return jsonify(entries=entries)

        directory = projects.data_path(identifier, run)
        if not has_frame_index(directory):
            return jsonify(entries=entries)

        folders = [entry for entry in entries if entry['directory']]
        images = []
        parent = 'images/' + subfolder
        with frame_index(directory) as rows:
            for row in rows:
                relative = row.get('path') or ''
                prefix, _, name = relative.rpartition('/')
                if prefix + '/' != parent or not row.get('acquisition_order'):
                    continue

                view = url_for(
                    'download_file',
                    identifier=identifier,
                    folder=run,
                    camera=row['camera_slot'],
                    order=row['acquisition_order'],
                    view=1,
                )
                images.append({'name': name, 'directory': False, 'view': view})

        images.sort(key=lambda entry: entry['name'].casefold())
        return jsonify(entries=folders + images)

    @app.get('/api/projects/<identifier>/file')
    def download_file(identifier):
        relative = request.args.get('path', '')
        folder = request.args.get('folder')
        view = request.args.get('view') == '1'
        if folder is None:
            path = projects.data_path(identifier, relative)
            if not path.is_file() or path.suffix.lower() not in ('.tif', '.tiff'):
                raise ProjectError('Unknown project image.', 404)

            selection = {'path': relative}
            if relative.startswith('images/'):
                root = projects.data_path(identifier, 'images')
                canonical = path.resolve().relative_to(root).as_posix()
                run, separator, name = canonical.rpartition('/images/')
                directory = root / run
                if separator and has_frame_index(directory):
                    # The index publishes a TIFF once its write has closed.
                    _, row = indexed_frame(directory, relative='images/' + name)
                    selection = {
                        'folder': 'images/' + run,
                        'camera': row['camera_slot'],
                        'order': row['acquisition_order'],
                    }
            if view:
                return render_template('image.html', filename=path.name, selection=selection)
            stream = path.open('rb')
        else:
            directory = projects.data_path(identifier, folder)
            slot = request.args.get('camera')
            order = request.args.get('order')
            path, row = indexed_frame(directory, slot=slot, order=order)
            slot, order = row['camera_slot'], row['acquisition_order']
            
            if view:
                selection = {'folder': folder, 'camera': slot, 'order': order}
                return render_template('image.html', filename=path.name, selection=selection)

            try:
                stream = path.open('rb')
            except FileNotFoundError:
                # Confirmation may have replaced the provisional name
                # between reading its index row and opening the file.
                path, _ = indexed_frame(directory, slot=slot, order=order)
                stream = path.open('rb')

        if request.args.get('preview') == '1':
            with stream, Image.open(stream) as image:
                image.thumbnail((1280, 960))
                encoded = BytesIO()
                image.save(encoded, format='PNG')
            encoded.seek(0)
            return send_file(encoded, mimetype='image/png')

        try:
            info = os.fstat(stream.fileno())
            response = send_file(
                stream,
                download_name=path.name,
                as_attachment=True,
                last_modified=info.st_mtime,
                etag=f'{info.st_ino}-{info.st_mtime_ns}-{info.st_size}',
                conditional=False,
            )
            response.content_length = info.st_size
            return response.make_conditional(
                request,
                accept_ranges=True,
                complete_length=info.st_size,
            )
        except BaseException:
            stream.close()
            raise

    @app.post('/api/projects')
    def create_project():
        body = project_payload()
        workspace, created = projects.create(body)
        status = 201 if created else 200

        return jsonify(workspace), status

    @app.put('/api/projects/<identifier>/<section>')
    def update_project(identifier, section):
        body = project_payload()
        workspace = projects.update(identifier, section, body)

        return jsonify(workspace)

    @app.after_request
    def set_response_headers(response):
        if request.path.startswith('/api/'):
            response.cache_control.no_store = True
        elif request.endpoint == 'static' and response.status_code in (200, 206):
            # Windows file associations can otherwise serve ES modules as text/plain.
            media_type = BROWSER_TYPES.get(Path(request.path).suffix.lower())
            if media_type:
                response.mimetype = media_type

        return response

    @app.errorhandler(ProjectError)
    def project_error(error):
        return jsonify(error=str(error)), error.status

    @app.errorhandler(Timeout)
    def busy_project(_error):
        return jsonify(error='Project storage is busy. Try again.'), 503

    @app.errorhandler(OSError)
    def storage_error(error):
        app.logger.error('Capture-host project storage error', exc_info=error)
        message = (
            'The capture host could not access project storage. '
            'Check folder permissions and disk space.'
        )

        return jsonify(error=message), 500

    @app.errorhandler(HTTPException)
    def http_error(error):
        if not request.path.startswith('/api/'):
            return error

        response = error.get_response()
        response.data = app.json.dumps({'error': error.description})
        response.content_type = 'application/json'

        return response

    return app
