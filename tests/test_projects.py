import copy
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from opencapture.app import create_app


class ProjectAPITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "projects"
        self.app = create_app(self.root)
        self.client = self.app.test_client()
        self.url = "/api/projects/jet-experiment"
        self.folder = self.root / "jet-experiment"

    def test_assignment_survives_restart_and_catalog_is_unchanged(self):
        original_catalog = (self.folder / "opensync.json").read_bytes()
        project = self.client.get(self.url).get_json()["project"]
        assignment = project["synchronizer"]
        assignment.update(deviceId="sync-spare", profileId="sync-lab", laserProfileId="laser-openlds")
        assignment["outputs"][7] = "diode-1"
        assignment["trigger"] = "rising"

        result = self.client.put(self.url + "/synchronizer", json={
            "revision": project["revision"], "synchronizer": assignment,
        })
        self.assertEqual(result.status_code, 200)
        saved = result.get_json()["project"]
        self.assertEqual(saved["synchronizer"], assignment)
        self.assertEqual(saved["revision"], project["revision"] + 1)

        restarted = create_app(self.root).test_client()
        self.assertEqual(restarted.get(self.url).get_json()["project"], saved)
        self.assertEqual(json.loads((self.folder / "project.json").read_text("utf-8")), saved)
        self.assertEqual((self.folder / "opensync.json").read_bytes(), original_catalog)

    def test_browser_asset_mime_types_are_independent_of_host_associations(self):
        for path, expected in (
            ("/static/src/app.js", "text/javascript"),
            ("/static/vendor/arcane-os/browser-runtime/logging.mjs", "text/javascript"),
            ("/static/workspace.css", "text/css"),
        ):
            with self.subTest(path=path):
                with mock.patch("mimetypes.guess_type", return_value=("text/plain", None)):
                    response = self.client.get(path)
                try:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.mimetype, expected)
                finally:
                    response.close()

    def test_unknown_ids_and_inconsistent_or_incomplete_assignments_leave_disk_untouched(self):
        project = self.client.get(self.url).get_json()["project"]
        original = (self.folder / "project.json").read_bytes()
        invalid_changes = [
            {"deviceId": "COM7"}, {"profileId": "OpenSync"}, {"laserProfileId": "missing"},
            {"deviceId": "sync-spare", "profileId": "sync-standard"}, {"registrations": []},
            {"registrations": [{"deviceId": "sync-main", "profileId": "absent"}]},
            {"outputs": ["unassigned"] * 7}, {"outputs": ["unknown"] * 8},
            {"trigger": 1}, {"gate": ["active-high"]},
        ]
        for changes in invalid_changes:
            with self.subTest(changes=changes):
                assignment = {**project["synchronizer"], **changes}
                result = self.client.put(self.url + "/synchronizer", json={
                    "revision": project["revision"], "synchronizer": assignment,
                })
                self.assertEqual(result.status_code, 422)
                self.assertTrue(result.get_json()["error"])
        self.assertEqual((self.folder / "project.json").read_bytes(), original)

    def test_registering_sample_device_and_assigning_it_is_one_save(self):
        project = self.client.get(self.url).get_json()["project"]
        assignment = project["synchronizer"]
        assignment["registrations"].append({"deviceId": "sync-port-3", "profileId": "sync-lab"})
        assignment.update(deviceId="sync-port-3", profileId="sync-lab")

        saved = self.client.put(self.url + "/synchronizer", json={
            "revision": project["revision"], "synchronizer": assignment,
        })
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get(self.url).get_json()["project"]["synchronizer"], assignment)

    def test_damaged_external_profile_is_reported_without_changing_either_file(self):
        path = self.folder / "opensync.json"
        definitions = json.loads(path.read_text("utf-8"))
        del definitions["laserProfiles"][0]["oscillators"]
        path.write_text(json.dumps(definitions), encoding="utf-8")
        original_project = (self.folder / "project.json").read_bytes()
        original_catalog = path.read_bytes()

        read = self.client.get(self.url)
        self.assertEqual(read.status_code, 409)
        self.assertIn("oscillator", read.get_json()["error"])
        write = self.client.put(self.url + "/settings", json={"settings": {"notes": "draft"}, "revision": 1})
        self.assertEqual(write.status_code, 409)
        self.assertEqual((self.folder / "project.json").read_bytes(), original_project)
        self.assertEqual(path.read_bytes(), original_catalog)

    def test_concurrent_edits_across_instances_require_current_revision(self):
        other = create_app(self.root)
        revision = self.client.get(self.url).get_json()["project"]["revision"]
        gate = threading.Barrier(2)

        def save(app, name):
            client = app.test_client()
            gate.wait(timeout=5)
            return client.put(self.url + "/settings", json={
                "revision": revision, "settings": {"name": name},
            })

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(save, self.app, "First"), pool.submit(save, other, "Second")]
            responses = [future.result() for future in results]

        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        winner = next(response.get_json()["project"] for response in responses if response.status_code == 200)
        self.assertEqual(self.client.get(self.url).get_json()["project"], winner)

    def test_failed_file_replacement_preserves_project_and_releases_lock(self):
        original = (self.folder / "project.json").read_bytes()
        body = {"revision": 1, "settings": {"notes": "Retry this edit"}}
        with mock.patch("opencapture.store.os.replace", side_effect=PermissionError("test failure")):
            with self.assertLogs(self.app.logger, "ERROR"):
                result = self.client.put(self.url + "/settings", json=body)

        self.assertEqual(result.status_code, 500)
        self.assertTrue(result.get_json()["error"])
        self.assertEqual((self.folder / "project.json").read_bytes(), original)
        self.assertEqual(list(self.folder.glob(".write-*")), [])
        self.assertEqual(self.client.put(self.url + "/settings", json=body).status_code, 200)

    def test_project_creation_settings_and_camera_assignments(self):
        created = self.client.post("/api/projects", json={
            "rootId": "projects", "name": "Wake measurements", "notes": "First line\nSecond line",
        })
        self.assertEqual(created.status_code, 201)
        project = created.get_json()["project"]
        url = "/api/projects/" + project["id"]
        self.assertFalse(project["sampleFrames"])
        self.assertEqual(project["notes"], "First line\nSecond line")
        self.assertIn({"id": project["id"], "name": project["name"]}, self.client.get("/api/projects").get_json()["projects"])

        updated = self.client.put(url + "/settings", json={
            "revision": project["revision"], "settings": {"name": "New title", "projectType": "Stereo"},
        })
        self.assertEqual(updated.status_code, 200)
        renamed = updated.get_json()["project"]
        self.assertEqual(renamed["id"], project["id"])
        self.assertEqual(renamed["name"], "New title")

        cameras = [
            {"deviceId": "camera-device-02", "profileId": "camera-ace2", "slot": "cam1"},
            {"deviceId": "camera-device-07", "profileId": "camera-ace2", "slot": "cam8"},
        ]
        saved = self.client.put(url + "/cameras", json={"revision": renamed["revision"], "cameras": cameras})
        self.assertEqual(saved.status_code, 200)
        new_client = create_app(self.root).test_client()
        self.assertEqual(new_client.get(url).get_json()["project"]["cameras"], cameras)

        duplicate = copy.deepcopy(cameras)
        duplicate[1]["slot"] = "cam1"
        rejected = new_client.put(url + "/cameras", json={
            "revision": saved.get_json()["project"]["revision"], "cameras": duplicate,
        })
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(new_client.get(url).get_json()["project"]["cameras"], cameras)

    def test_invalid_body_folder_and_host_are_rejected(self):
        for identifier in ("..%5Coutside", "C:%5Cfolder", "CON", "nul", "x:stream"):
            with self.subTest(identifier=identifier):
                self.assertEqual(self.client.get("/api/projects/" + identifier).status_code, 404)
        self.assertEqual(self.client.get("/api/projects/excluded%2Fid").status_code, 405)
        for body in ([], {"name": "Test", "rootId": "../outside"}, {"name": "Test", "path": "C:/other"}):
            self.assertEqual(self.client.post("/api/projects", json=body).status_code, 422)

        self.assertEqual(self.client.post("/api/projects", data="name=wrong").status_code, 415)
        invalid_revision = self.client.put(self.url + "/settings", json={"revision": True, "settings": {}})
        self.assertEqual(invalid_revision.status_code, 422)
        self.assertEqual(self.client.get("/api/projects", headers={"Host": "untrusted.example"}).status_code, 400)

    def test_directory_link_cannot_load_an_external_project(self):
        outside = self.root.parent / "outside"
        self.folder.rename(outside)
        alias = self.root / "alias"
        if os.name == "nt":
            # NTFS junctions can be created by an unprivileged Windows user.
            import _winapi
            try:
                _winapi.CreateJunction(str(outside), str(alias))
            except PermissionError as error:
                self.skipTest(f"Windows policy prevents the temporary junction: {error}")
        else:
            alias.symlink_to(outside, target_is_directory=True)

        response = self.client.get("/api/projects/alias")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("opensync", response.get_json())
        listing = self.client.get("/api/projects").get_json()["projects"]
        self.assertNotIn("alias", {project["id"] for project in listing})

    def test_failed_project_creation_never_exposes_a_partial_folder(self):
        from opencapture import store

        write_record = store.write_record

        def fail_second_write(path, value):
            if path.name == "opensync.json":
                raise OSError("test storage failure")
            return write_record(path, value)

        original = self.client.get("/api/projects").get_json()
        with mock.patch("opencapture.store.write_record", side_effect=fail_second_write):
            with self.assertLogs(self.app.logger, "ERROR"):
                response = self.client.post("/api/projects", json={"name": "Unpublished"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.client.get("/api/projects").get_json(), original)
        self.assertEqual(list(self.root.glob(".create-*")), [])


if __name__ == "__main__":
    unittest.main()
