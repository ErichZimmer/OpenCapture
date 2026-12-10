import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.fixtures.projects import open_examples, simulated_app
from opencapture.app import create_app
from opencapture.projects.folders import storage_lock
from opencapture.user_state import UserState
from opencapture.validation import ProjectError


class ProjectReadWriteTests(unittest.TestCase):
    def check_read_during_save(self, read_url, different_root=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Capture"
            reader = simulated_app(root)
            open_examples(reader.test_client(), root, "jet-experiment")
            inventory = mock.Mock()
            inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
            writer = create_app(
                directory if different_root else root,
                user_state=UserState(root / '.host'),
                inventory=inventory,
            )
            project_url = "/api/projects/jet-experiment"
            if read_url == '/api/projects':
                read_path = root / '.host' / 'projects' / 'locations.json'
            else:
                read_path = root / 'jet-experiment' / 'project.json'
            file_open = threading.Event()
            release_file = threading.Event()
            write_started = threading.Event()
            read_thread = threading.local()
            original_open = Path.open

            @writer.before_request
            def signal_write():
                write_started.set()

            def hold_real_project_file(path, *args, **kwargs):
                source = original_open(path, *args, **kwargs)
                if path == read_path and getattr(read_thread, "hold_file", False):
                    file_open.set()
                    if not release_file.wait(5):
                        source.close()
                        raise TimeoutError("Test did not release the project file.")
                return source

            def read():
                read_thread.hold_file = True
                return reader.test_client().get(read_url)

            def save():
                return writer.test_client().put(project_url + "/settings", json={
                    "revision": 1, "settings": {"name": "After concurrent save"},
                })

            with mock.patch.object(Path, "open", hold_real_project_file), ThreadPoolExecutor(max_workers=2) as pool:
                reading = pool.submit(read)
                try:
                    self.assertTrue(file_open.wait(3), "reader never opened the selected record")
                    saving = pool.submit(save)
                    self.assertTrue(write_started.wait(3), "writer never entered the HTTP request")
                    with self.assertRaises(TimeoutError, msg="the save finished while the read handle was open"):
                        saving.result(timeout=0.3)
                finally:
                    release_file.set()

                read_response = reading.result(timeout=3)
                saved_response = saving.result(timeout=3)

            self.assertEqual(read_response.status_code, 200)
            read_body = read_response.get_json()
            if "project" in read_body:
                self.assertEqual(read_body["project"]["name"], "Jet experiment")
            else:
                self.assertEqual(read_body["projects"][0]["name"], "Jet experiment")

            self.assertEqual(saved_response.status_code, 200)
            project = saved_response.get_json()["project"]
            self.assertEqual(project["revision"], 2)
            self.assertEqual(project["name"], "After concurrent save")
            self.assertEqual(reader.test_client().get(project_url).get_json()["project"], project)

    def test_save_waits_for_a_project_load(self):
        self.check_read_during_save("/api/projects/jet-experiment")

    def test_save_waits_for_a_project_listing(self):
        self.check_read_during_save("/api/projects")

    def test_save_waits_for_a_listing_from_another_root(self):
        self.check_read_during_save("/api/projects", different_root=True)


class ProjectStartupTests(unittest.TestCase):
    def test_new_instances_can_open_the_root_during_live_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            active = simulated_app(directory)
            open_examples(active.test_client(), directory, "jet-experiment", "wake-experiment")
            started = threading.Event()
            stop = threading.Event()

            def list_live_projects():
                client = active.test_client()
                count = 0
                while not stop.is_set():
                    result = client.get("/api/projects")
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(len(result.get_json()["projects"]), 2)
                    count += 1
                    started.set()
                return count

            startup_errors = []
            with ThreadPoolExecutor(max_workers=1) as pool:
                requests = pool.submit(list_live_projects)
                try:
                    self.assertTrue(started.wait(3))
                    for _ in range(20):
                        try:
                            simulated_app(directory)
                        except (OSError, ProjectError) as error:
                            startup_errors.append(str(error))
                finally:
                    stop.set()
                self.assertGreater(requests.result(timeout=5), 1)

            self.assertFalse(startup_errors, f"{len(startup_errors)} startup failures: {startup_errors[:1]}")

    @unittest.skipUnless(os.name == "nt", "Windows owns lock-file cleanup on release")
    def test_windows_lock_identity_survives_release_and_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / ".host" / "projects" / "locks" / "registry.lock"
            client = simulated_app(directory).test_client()
            original = lock_file.lstat()
            self.assertEqual(client.get("/api/projects").status_code, 200)
            simulated_app(directory)
            self.assertTrue(os.path.samestat(original, lock_file.lstat()))

    def test_storage_lock_rejects_a_directory_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            root.mkdir()
            outside = Path(directory) / "outside"
            outside.mkdir()
            lock_file = root / "registry.lock"
            if os.name == "nt":
                import _winapi
                try:
                    _winapi.CreateJunction(str(outside), str(lock_file))
                except PermissionError as error:
                    self.skipTest(f"Windows policy prevents the temporary junction: {error}")
            else:
                lock_file.symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ProjectError) as error:
                storage_lock(lock_file, persistent=True)
            self.assertEqual(error.exception.status, 403)
            self.assertEqual(list(outside.iterdir()), [])

    def test_lock_metadata_permission_errors_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / "registry.lock"
            original_lstat = Path.lstat

            def deny_lock_metadata(path):
                if path == lock_file:
                    raise PermissionError("test metadata access denied")
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", deny_lock_metadata):
                with self.assertRaisesRegex(PermissionError, "metadata access denied"):
                    storage_lock(lock_file, persistent=True)

    def test_regular_mode_cannot_mask_a_reparse_attribute(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / "registry.lock"
            original_lstat = Path.lstat

            def reparse_metadata(path):
                if path == lock_file:
                    return SimpleNamespace(
                        st_mode=stat.S_IFREG | 0o600,
                        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    )
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", reparse_metadata):
                with self.assertRaises(ProjectError) as error:
                    storage_lock(lock_file, persistent=True)
            self.assertEqual(error.exception.status, 403)
            self.assertFalse(lock_file.exists())
