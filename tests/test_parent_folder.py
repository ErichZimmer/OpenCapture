import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock, patch

from opencapture.app import create_app
from opencapture.store import write_record


class ParentFolderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "Default"
        self.lab = self.base / "Lab Ω"
        self.lab.mkdir()
        self.inventory = Mock()
        self.inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
        self.client = self.client_for(self.root)
        self.draft = {"name": "Flow A", "parent": str(self.lab), "creationId": "e6581f41-297d-4f4f-a07e-3bfd03dda36d"}

    def client_for(self, root):
        return create_app(root, profile_root=self.base / "profiles", inventory=self.inventory).test_client()

    def test_directory_browser_navigates_outside_root_and_lists_only_directories(self):
        (self.base / "instrument.txt").touch()
        endpoint = "/api/folders/browse"
        initial = self.client.post(endpoint, json={"path": str(self.root)}).get_json()
        self.assertEqual(Path(initial["parent"]), self.base)
        siblings = self.client.post(endpoint, json={"path": initial["parent"]}).get_json()["folders"]
        self.assertIn(self.lab.name, siblings)
        self.assertNotIn("instrument.txt", siblings)
        drives = self.client.post(endpoint, json={"path": None}).get_json()
        self.assertIn(self.base.anchor, drives["folders"])
        missing = {"path": str(self.lab / "not here")}
        self.assertEqual(self.client.post(endpoint, json=missing).status_code, 422)
        self.assertEqual(self.client.post(endpoint, json={**missing, "initial": True}).get_json()["path"], str(self.root))

    def test_selected_directory_is_persistent_and_never_scanned_for_other_projects(self):
        (self.lab / "project.json").write_text('{"tool": "lab planner"}', encoding="utf-8")
        created = self.client.post("/api/projects", json=self.draft)
        self.assertEqual(created.status_code, 201, created.get_json())
        workspace = created.get_json()
        folder = self.lab / self.draft["name"]
        self.assertEqual(Path(workspace["projectPath"]), folder)
        project = workspace["project"]
        other = self.lab / "Unselected"
        other.mkdir()
        write_record(other / "project.json", {**project, "id": "other-project"})

        restarted = self.client_for(self.root)
        listed = restarted.get("/api/projects").get_json()["projects"]
        self.assertEqual(listed, [{"id": project["id"], "name": "Flow A", "projectPath": str(folder)}])
        self.assertEqual(restarted.post("/api/projects", json=self.draft).status_code, 200)
        self.assertEqual(restarted.get("/api/projects/other-project").status_code, 404)
        self.assertFalse((self.root / self.draft["name"]).exists())
        self.assertEqual(restarted.post("/api/projects", json={"name": "Flow A", "parent": str(self.lab)}).status_code, 409)
        self.assertEqual(restarted.post("/api/projects", json={"name": "Nested", "parent": str(folder / "images")}).status_code, 422)

        alternate = self.client_for(self.lab)
        barrier = Barrier(2)
        url = "/api/projects/" + project["id"]

        def save(client, note):
            barrier.wait(timeout=5)
            return client.put(url + "/settings", json={"revision": 1, "settings": {"notes": note}}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(save, client, text) for client, text in ((restarted, "A"), (alternate, "B"))]
            self.assertEqual(sorted(result.result() for result in results), [200, 409])
        with (folder / "project.json").open(encoding="utf-8") as source:
            self.assertEqual(json.load(source)["revision"], 2)

    def test_index_failure_and_disconnected_external_folder(self):
        def cannot_save_location(path, value):
            if path.name == ".project-locations.json":
                raise OSError("location index write failed")
            write_record(path, value)

        with patch("opencapture.store.write_record", side_effect=cannot_save_location):
            with self.assertLogs("opencapture.app", level="ERROR"):
                self.assertEqual(self.client.post("/api/projects", json=self.draft).status_code, 500)
        self.assertEqual(list(self.lab.iterdir()), [])
        self.assertEqual(self.client.post("/api/projects", json=self.draft).status_code, 201)

        unplugged = self.base / "Disconnected"
        self.lab.rename(unplugged)
        self.assertEqual(self.client.get("/api/projects").get_json()["projects"], [])
        self.assertEqual(self.client.post("/api/projects", json={**self.draft, "parent": str(self.root)}).status_code, 409)
        unplugged.rename(self.lab)
        self.assertEqual(self.client.post("/api/projects", json=self.draft).status_code, 200)

    def test_picker_select_cancel_error_and_busy(self):
        route = "/api/folders/pick"
        self.assertEqual(self.client.get(route).status_code, 405)
        self.assertEqual(self.client.post(route, data="pick").status_code, 415)
        with patch("opencapture.app.pick_directory", side_effect=[str(self.lab), None,
                   subprocess.CalledProcessError(1, "picker"), None]) as pick:
            self.assertEqual(self.client.post(route, json={"initial": str(self.lab)}).get_json(), {"path": str(self.lab)})
            pick.assert_called_with(self.lab)
            self.assertEqual(self.client.post(route, json={"initial": str(self.lab / "missing")}).get_json(), {"path": None})
            pick.assert_called_with(self.root)
            with self.assertLogs("opencapture.app", level="WARNING"):
                self.assertEqual(self.client.post(route, json={}).status_code, 503)
            self.assertEqual(self.client.post(route, json={}).status_code, 200)

        opened, close = Event(), Event()

        def wait_for_operator(initial):
            opened.set()
            close.wait(5)

        with patch("opencapture.app.pick_directory", side_effect=wait_for_operator), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.client.post, route, json={})
            try:
                self.assertTrue(opened.wait(5))
                self.assertEqual(self.client.post(route, json={}).status_code, 409)
                self.assertEqual(self.client.get("/api/projects").status_code, 200)
            finally:
                close.set()
            self.assertEqual(pending.result().status_code, 200)
