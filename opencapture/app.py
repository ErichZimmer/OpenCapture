"""Same-origin HTTP interface for the local project workspace."""

import os
import tempfile
import uuid
from pathlib import Path

from filelock import Timeout
from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from .store import MAX_RECORD_BYTES, ProjectStore
from .profile_library import ProfileLibrary
from .discovery import DeviceInventory, basler_producers
from .folder_picker import DesktopPicker
from .project_folders import browse_directory, child_folders, host_directory, project_parent
from .calibration import CalibrationService
from .calibration_api import calibration_routes
from .capture_rig import FixtureRig
from .validation import ACQUISITION_DEFAULTS, ProjectError, object_fields


BROWSER_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".svg": "image/svg+xml",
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


def workspace_response(workspace):
    project = workspace["project"]
    # Older files may surround the layout with whitespace the browser does not recognize.
    display_project = {**project, "imageLayout": project["imageLayout"].strip()}
    return jsonify({**workspace, "project": display_project})


def create_app(project_root=None, *, profile_root=None, demo=False, inventory=None, capture_rig=FixtureRig, capture_lock=None):
    app = Flask(__name__)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_RECORD_BYTES,
        TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"],
    )
    root = project_root or os.environ.get("OPENCAPTURE_PROJECT_ROOT") or Path.cwd() / ".opencapture" / "projects"
    profile_root = profile_root or os.environ.get("OPENCAPTURE_PROFILE_ROOT")
    if not profile_root:
        profile_root = Path(root) / ".profiles" if demo else Path.home() / ".opencapture" / "profiles"
    profiles = ProfileLibrary(profile_root)
    capture_lock = capture_lock or os.environ.get("OPENCAPTURE_HOST_LOCK") or Path(tempfile.gettempdir()) / "opencapture-acquisition.lock"
    inventory = inventory or DeviceInventory(capture_lock)
    projects = ProjectStore(root, profiles, inventory, demo=demo)
    picker = DesktopPicker()
    calibration = CalibrationService(projects, capture_rig, capture_lock)
    app.register_blueprint(calibration_routes(calibration, project_payload))

    @app.get("/")
    def workspace():
        return render_template("index.html", acquisition_defaults=ACQUISITION_DEFAULTS)

    @app.get("/api/projects")
    def list_projects():
        return jsonify(projects.list_projects())

    @app.get("/api/folders")
    def folders():
        return jsonify(child_folders(projects.root, request.args.get("path", "")))

    @app.post("/api/folders/pick")
    def open_folder_picker():
        body = project_payload()
        object_fields(body, ("initial", "id", "purpose"))
        purpose = body.get("purpose", "parent")
        if purpose not in ("parent", "load"):
            raise ProjectError("Unknown folder selection action.")
        token = body.get("id", str(uuid.uuid4()))
        try:
            if not isinstance(token, str) or str(uuid.UUID(token)) != token:
                raise ValueError
        except ValueError as error:
            raise ProjectError("Invalid desktop picker ID.") from error
        try:
            initial = host_directory(projects.root, body.get("initial", ""))
            if purpose == "load" and body.get("initial") and (initial / "project.json").is_file():
                initial = initial.parent
        except ProjectError:
            initial = projects.root

        try:
            return jsonify(id=picker.start(initial, token, purpose))
        except OSError as error:
            app.logger.warning("Cannot open the capture-host folder picker: %s", error)
            raise ProjectError("The desktop folder picker is unavailable on the capture host.", 503) from error

    @app.route("/api/folders/pick/<token>", methods=["GET", "DELETE"])
    def desktop_folder_result(token):
        if request.method == "DELETE":
            picker.cancel(token)
            return "", 204
        try:
            result = picker.result(token)
        except ProjectError:
            raise
        except (OSError, ValueError) as error:
            raise ProjectError("The desktop folder picker is unavailable on the capture host.", 503) from error
        purpose = result.pop("purpose", None)
        if purpose == "parent" and result.get("path"):
            result["path"] = str(project_parent(projects.root, result["path"]))
        return jsonify(result)

    @app.post("/api/folders/browse")
    def browse_parent_folders():
        body = project_payload()
        object_fields(body, ("path", "initial"))
        return jsonify(browse_directory(projects.root, body))

    @app.get("/api/profiles")
    def list_profiles():
        return jsonify(profiles.read())

    @app.route("/api/profiles/<category>/<identifier>", methods=["PUT", "DELETE"])
    def change_profile(category, identifier):
        return jsonify(profiles.change(category, identifier, project_payload(), request.method == "DELETE"))

    @app.get("/api/adapters")
    def adapters():
        result = inventory.snapshot(refresh=request.args.get("refresh") == "1")
        return jsonify(**result, producers=[str(path) for path in basler_producers()])

    @app.get("/api/projects/<identifier>/devices")
    def project_devices(identifier):
        if not demo:
            inventory.snapshot(refresh=True)
        return workspace_response(projects.load(identifier))

    @app.post("/api/projects/open")
    def open_project_directory():
        body = project_payload()
        object_fields(body, ("path",), ("path",))
        return workspace_response(projects.open_directory(body["path"]))

    @app.get("/api/projects/<identifier>")
    def load_project(identifier):
        return workspace_response(projects.load(identifier))

    @app.get("/api/projects/<identifier>/files")
    def list_files(identifier):
        return jsonify(entries=projects.files(identifier, request.args.get("path", "")))

    @app.get("/api/projects/<identifier>/file")
    def download_file(identifier):
        path = projects.data_path(identifier, request.args.get("path", ""))
        if not path.is_file() or path.suffix.lower() not in (".tif", ".tiff"):
            raise ProjectError("Unknown project image.", 404)
        return send_file(path, as_attachment=True)

    @app.post("/api/projects")
    def create_project():
        workspace, created = projects.create(project_payload())
        return workspace_response(workspace), 201 if created else 200

    @app.put("/api/projects/<identifier>/<section>")
    def update_project(identifier, section):
        return workspace_response(projects.update(identifier, section, project_payload()))

    @app.after_request
    def set_response_headers(response):
        if request.path.startswith("/api/"):
            response.cache_control.no_store = True
        elif request.endpoint == "static" and response.status_code in (200, 206):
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
        return jsonify(error="Project storage is busy. Try again."), 503

    @app.errorhandler(OSError)
    def storage_error(error):
        app.logger.error("Capture-host project storage error", exc_info=error)
        message = "The capture host could not access project storage. Check folder permissions and disk space."
        return jsonify(error=message), 500

    @app.errorhandler(HTTPException)
    def http_error(error):
        if not request.path.startswith("/api/"):
            return error
        response = error.get_response()
        response.data = app.json.dumps({"error": error.description})
        response.content_type = "application/json"
        return response

    return app
