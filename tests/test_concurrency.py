import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest import mock

from opencapture.app import create_app


class ProjectReadWriteTests(unittest.TestCase):
    def check_read_during_save(self, read_url):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reader = create_app(root)
            writer = create_app(root)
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
