import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from functools import partial
from opencapture.app import create_app as application_factory
from opencapture.validation import ProjectError


create_app = partial(application_factory, demo=True)


class ProjectReadWriteTests(unittest.TestCase):
    def check_read_during_save(self, read_url, different_root=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Capture"
            reader = create_app(root)
            inventory = mock.Mock()
            inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
            writer = application_factory(directory, profile_root=root / ".profiles", inventory=inventory) if different_root else create_app(root)
            project_url = "/api/projects/jet-experiment"
            project_path = root / "jet-experiment" / "project.json"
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
                if path == project_path and getattr(read_thread, "hold_file", False):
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
                    self.assertTrue(file_open.wait(3), "reader never opened the real project file")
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
                self.assertIn({"id": "jet-experiment", "name": "Jet experiment"}, read_body["projects"])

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
            active = create_app(directory)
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
                    for _ in range(160):
                        try:
                            create_app(directory)
                        except (OSError, ProjectError) as error:
                            startup_errors.append(str(error))
                finally:
                    stop.set()
                self.assertGreater(requests.result(timeout=5), 1)

            self.assertFalse(startup_errors, f"{len(startup_errors)} startup failures: {startup_errors[:1]}")

    @unittest.skipUnless(os.name == "nt", "Windows owns lock-file cleanup on release")
    def test_windows_lock_identity_survives_release_and_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / ".opencapture.lock"
            client = create_app(directory).test_client()
            original = lock_file.lstat()
            self.assertEqual(client.get("/api/projects").status_code, 200)
            create_app(directory)
            self.assertTrue(os.path.samestat(original, lock_file.lstat()))

    def test_root_lock_rejects_a_directory_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "projects"
            root.mkdir()
            outside = Path(directory) / "outside"
            outside.mkdir()
            lock_file = root / ".opencapture.lock"
            if os.name == "nt":
                import _winapi
                try:
                    _winapi.CreateJunction(str(outside), str(lock_file))
                except PermissionError as error:
                    self.skipTest(f"Windows policy prevents the temporary junction: {error}")
            else:
                lock_file.symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ProjectError) as error:
                create_app(root)
            self.assertEqual(error.exception.status, 403)
            self.assertEqual(list(outside.iterdir()), [])

    def test_lock_metadata_permission_errors_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / ".opencapture.lock"
            original_lstat = Path.lstat

            def deny_lock_metadata(path):
                if path == lock_file:
                    raise PermissionError("test metadata access denied")
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", deny_lock_metadata):
                with self.assertRaisesRegex(PermissionError, "metadata access denied"):
                    create_app(directory)

    def test_regular_mode_cannot_mask_a_reparse_attribute(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / ".opencapture.lock"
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
                    create_app(directory)
            self.assertEqual(error.exception.status, 403)
            self.assertFalse(lock_file.exists())
