"""Same-origin HTTP interface for the local project workspace."""

import os
from pathlib import Path

from filelock import Timeout
from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from .store import MAX_RECORD_BYTES, ProjectStore
from .validation import ProjectError


BROWSER_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".svg": "image/svg+xml",
}


def create_app(project_root=None):
    app = Flask(__name__)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_RECORD_BYTES,
        TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"],
    )
    root = project_root or os.environ.get("OPENCAPTURE_PROJECT_ROOT") or Path.cwd() / ".opencapture" / "projects"
    projects = ProjectStore(root)

    @app.get("/")
    def workspace():
        return render_template("index.html")

    @app.get("/api/projects")
    def list_projects():
        return jsonify(projects.list_projects())

    @app.get("/api/projects/<identifier>")
    def load_project(identifier):
        return jsonify(projects.load(identifier))

    @app.post("/api/projects")
    def create_project():
        workspace, created = projects.create(request.get_json())
        return jsonify(workspace), 201 if created else 200

    @app.put("/api/projects/<identifier>/<section>")
    def update_project(identifier, section):
        return jsonify(projects.update(identifier, section, request.get_json()))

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
