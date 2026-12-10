import json
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from filelock import Timeout

from tests.fixtures.projects import JET_PROJECT
from opencapture.app import create_app
from opencapture.projects.store import write_record
from opencapture.user_state import UserState


class ParentFolderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "Default"
        self.state = UserState(self.base / ".opencapture")
        self.lab = self.base / "Lab Ω"
        self.lab.mkdir()
        self.home = self.base / "Operator home"
        self.home.mkdir()
        self.inventory = Mock()
        self.inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
        self.client = self.client_for(self.root)
        self.draft = {"name": "Flow A", "parent": str(self.lab), "creationId": "e6581f41-297d-4f4f-a07e-3bfd03dda36d"}

    def client_for(self, root, state=None):
        return create_app(
            root,
            profile_root=self.base / "profiles",
            inventory=self.inventory,
            user_state=state or self.state,
        ).test_client()

    def test_directory_browser_navigates_outside_root_and_lists_only_directories(self):
        self.root.mkdir(exist_ok=True)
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
        with patch.object(
            self.state, 'project_locations', side_effect=Timeout('busy registry'),
        ):
            busy = self.client.post("/api/projects", json={"name": "Busy"})
            self.assertEqual(busy.status_code, 503)
        self.assertFalse((folder / "images" / "Nested").exists())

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
        with patch.object(
            self.state,
            'save_project_locations',
            side_effect=OSError('location index write failed'),
        ):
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

    def test_open_an_existing_directory_and_reopen_after_a_move(self):
        source = self.client_for(self.lab, UserState(self.base / "second-host"))
        created = source.post("/api/projects", json={"name": "External project"}).get_json()
        folder = Path(created["projectPath"])
        identifier = created["project"]["id"]
        url = "/api/projects/" + identifier
        self.assertEqual(self.client.get(url).status_code, 404)

        selected = self.client.post("/api/projects/open", json={"path": str(folder)})
        self.assertEqual(selected.status_code, 200, selected.get_json())
        self.assertEqual(selected.get_json()["projectPath"], str(folder))
        self.assertEqual(self.client_for(self.root).get(url).get_json()["projectPath"], str(folder))

        duplicate = self.root / "Independent copy"
        shutil.copytree(folder, duplicate)
        original = (folder / "project.json").read_bytes()
        opened = self.client.post("/api/projects/open", json={"path": str(duplicate)})
        self.assertEqual(opened.status_code, 200, opened.get_json())
        self.assertEqual(self.client_for(self.root).get(url).get_json()["projectPath"], str(duplicate))
        self.assertEqual((folder / "project.json").read_bytes(), original)
        self.assertEqual((duplicate / "project.json").read_bytes(), original)
        self.assertEqual(self.state.project_locations(), {
            identifier: {'name': 'External project', 'path': str(duplicate)},
        })

    def test_duplicate_registered_names_conflict_across_parents_and_actions(self):
        first = self.client.post('/api/projects', json=self.draft).get_json()
        other = {'name': 'Other', 'parent': str(self.lab)}
        created = self.client.post('/api/projects', json=other).get_json()
        url = '/api/projects/' + created['project']['id'] + '/settings'
        folder = Path(created['projectPath'])
        manifest = folder / 'project.json'
        before = manifest.read_bytes()
        locations = self.state.project_locations()
        duplicate = {'name': self.draft['name'].swapcase()}

        response = self.client.post('/api/projects', json=duplicate)
        self.assertEqual(response.status_code, 409)
        response = self.client.put(url, json={'revision': 1, 'settings': duplicate})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(manifest.read_bytes(), before)

        copy_path = self.base / 'Unregistered copy'
        shutil.copytree(first['projectPath'], copy_path)
        record = {**first['project'], 'id': 'different-id', **duplicate}
        write_record(copy_path / 'project.json', record)
        response = self.client.post('/api/projects/open', json={'path': str(copy_path)})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.state.project_locations(), locations)
        self.state.verify()

    def test_open_rejects_an_unrecognized_directory_without_registering_it(self):
        manifest = self.lab / "project.json"
        for contents in (None, "broken json", '{"name": "unrelated"}', '{"schemaVersion": 1, "id": 5}'):
            with self.subTest(contents=contents):
                if contents is not None:
                    manifest.write_text(contents, encoding="utf-8")
                response = self.client.post("/api/projects/open", json={"path": str(self.lab)})
                self.assertEqual(response.status_code, 409)
                self.assertIn("does not appear to be an OpenCapture project", response.get_json()["error"])
                self.assertIn(str(self.lab), response.get_json()["error"])
                self.assertEqual(self.state.project_locations(), {})

    def test_open_portable_project_with_an_unknown_camera_model(self):
        shutil.copytree(JET_PROJECT / 'devices', self.lab / 'devices')
        catalog = self.lab / 'project.json'
        records = json.loads((JET_PROJECT / 'project.json').read_bytes())
        camera = records['setupRecords']['cameraDevices'][0]
        camera.update(model=None, defaultProfileId=None)
        write_record(catalog, records)
        response = self.client.post("/api/projects/open", json={"path": str(self.lab)})
        self.assertEqual(response.status_code, 200, response.get_json())

        camera["model"] = {"label": "invalid"}
        write_record(catalog, records)
        rejected = self.client.post("/api/projects/open", json={"path": str(self.lab)})
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("does not appear to be an OpenCapture project", rejected.get_json()["error"])

    def test_load_picker_starts_at_home_and_allows_the_selected_project_folder(self):
        created = self.client.post("/api/projects", json=self.draft).get_json()
        folder = Path(created["projectPath"])
        with (
            patch.object(Path, "home", return_value=self.home),
            patch("opencapture.projects.folder_picker.launch_picker") as launch,
        ):
            launch.return_value.poll.return_value = 0
            start = self.client.post("/api/folders/pick", json={"purpose": "load", "initial": str(folder)})
            self.assertEqual(start.status_code, 200, start.get_json())
            initial, output, title = launch.call_args.args
            self.assertEqual((initial, title), (self.home, "Load Project"))
            output.write(json.dumps(str(folder)).encode("ascii"))
            result = self.client.get("/api/folders/pick/" + start.get_json()["id"])
            self.assertEqual(result.get_json(), {"pending": False, "path": str(folder)})
            response = self.client.post("/api/projects/open", json={"path": result.get_json()["path"]})
            self.assertEqual(response.get_json()["project"], created["project"])
        self.assertEqual(self.client.post("/api/folders/pick", json={"purpose": "unexpected"}).status_code, 422)

    def test_picker_does_not_fall_back_to_the_project_root_when_home_is_unavailable(self):
        with patch("opencapture.projects.folder_picker.launch_picker") as launch:
            for home in (self.base / "missing home", Path(".")):
                with self.subTest(home=home), patch.object(Path, "home", return_value=home):
                    with self.assertLogs("opencapture.app", level="WARNING"):
                        result = self.client.post("/api/folders/pick", json={"initial": str(self.root)})
                    self.assertEqual(result.status_code, 503)
            launch.assert_not_called()

    def test_picker_select_cancel_error_and_busy(self):
        route = "/api/folders/pick"
        self.assertEqual(self.client.get(route).status_code, 405)
        self.assertEqual(self.client.post(route, data="pick").status_code, 415)
        with (
            patch.object(Path, "home", return_value=self.home),
            patch("opencapture.projects.folder_picker.launch_picker") as launch,
        ):
            process = launch.return_value
            process.poll.return_value = None
            token = self.client.post(route, json={"initial": str(self.lab / "missing")}).get_json()["id"]
            self.assertEqual(launch.call_args.args[0], self.home)
            self.assertEqual(launch.call_args.args[2], "Choose Parent Folder")
            url = route + "/" + token
            self.assertEqual(self.client.get(url).get_json(), {"pending": True})
            self.assertEqual(self.client.post(route, json={}).status_code, 409)
            self.assertEqual(self.client.get("/api/projects").status_code, 200)
            self.assertEqual(self.client.delete(url).status_code, 204)
            process.kill.assert_called_once()
            self.assertEqual(self.client.get(url).status_code, 410)
            self.assertEqual(self.client.post(route, json={"id": token}).status_code, 410)
            early = "09b8355a-6c73-42d1-b501-0e6f6db6e622"
            self.assertEqual(self.client.delete(route + "/" + early).status_code, 204)
            self.assertEqual(self.client.post(route, json={"id": early}).status_code, 410)

            process.poll.return_value = 0
            previous = self.client.post(route, json={"initial": str(self.lab)}).get_json()["id"]
            self.assertEqual(launch.call_args.args[0], self.home)
            launch.call_args.args[1].write(json.dumps(str(self.lab)).encode("ascii"))
            current = self.client.post(route, json={}).get_json()["id"]
            launch.call_args.args[1].write(b"null")
            for handle, answer in ((previous, str(self.lab)), (current, None)):
                self.assertEqual(self.client.get(route + "/" + handle).get_json(), {"pending": False, "path": answer})

            process.poll.return_value = 1
            token = self.client.post(route, json={}).get_json()["id"]
            self.assertEqual(self.client.get(route + "/" + token).status_code, 503)
            launch.side_effect = OSError("picker unavailable")
            with self.assertLogs("opencapture.app", level="WARNING"):
                self.assertEqual(self.client.post(route, json={}).status_code, 503)
