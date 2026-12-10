import copy
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests.fixtures.assignments import assignment_request
from tests.fixtures.projects import open_examples, simulated_app
from opencapture.adapters.discovery import DeviceInventory
from opencapture.app import create_app as application_factory
from opencapture.host import capture_host_lock
from opencapture.user_state import UserState


class ProjectAPITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "projects"
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('OPENCAPTURE_PROFILE_ROOT', None)

        self.capture_lock = self.root.parent / 'host.lock'
        self.app = simulated_app(self.root, capture_lock=self.capture_lock)
        self.client = self.app.test_client()
        open_examples(self.client, self.root, "jet-experiment", "wake-experiment")
        self.url = "/api/projects/jet-experiment"
        self.folder = self.root / "jet-experiment"

    def test_remove_offline_registration_and_reopen_its_files(self):
        relocated = self.folder.with_name('moved jet')
        self.folder.rename(relocated)
        registered = self.client.get('/api/projects/registry/entries').json['projects']
        self.assertEqual(registered[0], {
            'id': 'jet-experiment',
            'name': 'Jet experiment',
            'path': str(self.folder),
        })

        response = self.client.post(
            '/api/projects/remove', json={'ids': ['jet-experiment']},
        )
        self.assertEqual(response.json, {'removed': ['jet-experiment'], 'errors': []})
        restarted = simulated_app(self.root).test_client()
        projects = restarted.get('/api/projects/registry/entries').json['projects']
        self.assertEqual([row['id'] for row in projects], ['wake-experiment'])
        reopened = restarted.post('/api/projects/open', json={'path': str(relocated)})
        self.assertEqual(reopened.json['project']['id'], 'jet-experiment')

    def test_failed_deletion_keeps_registration_and_allows_retry(self):
        captures = self.folder / 'images'
        captures.mkdir()
        locked = captures / 'locked.tif'
        locked.write_bytes(b'frame')
        original = (self.folder / 'project.json').read_bytes()
        paths = {
            'jet-experiment': str(self.folder),
            'wake-experiment': str(self.root / 'wake-experiment'),
        }
        body = {'ids': list(paths), 'paths': paths, 'removeData': True}
        rmtree = shutil.rmtree

        def fail_locked_directory(path):
            if path == captures:
                raise PermissionError(13, 'file in use', str(locked))
            rmtree(path)

        with mock.patch(
            'opencapture.projects.store.shutil.rmtree',
            side_effect=fail_locked_directory,
        ):
            result = self.client.post('/api/projects/remove', json=body).json

        self.assertEqual(result['removed'], ['wake-experiment'])
        error, = result['errors']
        self.assertEqual(error['id'], 'jet-experiment')
        self.assertEqual(error['path'], str(self.folder))
        self.assertIn('file in use', error['message'])
        self.assertFalse((self.root / 'wake-experiment').exists())
        self.assertEqual((self.folder / 'project.json').read_bytes(), original)
        registered = self.client.get('/api/projects/registry/entries').json['projects']
        self.assertEqual([row['id'] for row in registered], ['jet-experiment'])

        del paths['wake-experiment']
        body['ids'] = list(paths)
        retry = self.client.post('/api/projects/remove', json=body)
        self.assertEqual(retry.json, {'errors': [], 'removed': ['jet-experiment']})
        self.assertFalse(self.folder.exists())

    def test_delete_requires_confirmed_path_and_matching_manifest(self):
        body = {'ids': ['jet-experiment'], 'removeData': True}
        for fields in ({}, {'paths': []}, {'removeData': 'yes'}):
            result = self.client.post('/api/projects/remove', json={**body, **fields})
            self.assertEqual(result.status_code, 422)

        path = self.folder / 'project.json'
        body['paths'] = {'jet-experiment': str(self.root / 'formerly registered')}
        stale = self.client.post('/api/projects/remove', json=body)
        self.assertEqual(stale.json['removed'], [])
        self.assertTrue(path.exists())

        body['paths']['jet-experiment'] = str(self.folder)
        changed = json.loads(path.read_bytes())
        changed['id'] = 'different-project'
        path.write_text(json.dumps(changed), encoding='utf-8')
        result = self.client.post('/api/projects/remove', json=body)
        self.assertEqual(result.json['removed'], [])
        self.assertIn('project.json', result.json['errors'][0]['message'])
        self.assertEqual(json.loads(path.read_bytes()), changed)

    def test_registry_error_after_deletion_explains_how_to_retry(self):
        identifier = 'jet-experiment'
        body = {
            'ids': [identifier],
            'removeData': True,
            'paths': {identifier: str(self.folder)},
        }
        with mock.patch.object(
            UserState,
            'save_project_locations',
            side_effect=PermissionError('Registry is read-only'),
        ):
            response = self.client.post('/api/projects/remove', json=body)

        error, = response.json['errors']
        self.assertIn('Registry is read-only', error['message'])
        self.assertIn('uncheck Remove data', error['message'])
        self.assertFalse(self.folder.exists())
        self.assertEqual(response.json['removed'], [])

        retry = self.client.post(
            '/api/projects/remove', json={'ids': [identifier]},
        )
        self.assertEqual(retry.json, {'removed': [identifier], 'errors': []})

    def test_busy_capture_host_keeps_the_project_registered(self):
        with capture_host_lock(self.capture_lock):
            response = self.client.post(
                '/api/projects/remove', json={'ids': ['jet-experiment']},
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('capture', response.json['error'])
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_deletion_protects_nested_projects(self):
        child = self.folder / 'experiments'
        child.mkdir()
        open_examples(self.client, child, 'wake-experiment')
        body = {
            'ids': ['jet-experiment'],
            'paths': {'jet-experiment': str(self.folder)},
            'removeData': True,
        }
        blocked = self.client.post('/api/projects/remove', json=body)
        self.assertEqual(blocked.json['removed'], [])
        self.assertTrue((child / 'wake-experiment' / 'project.json').is_file())

    def test_assignment_survives_restart_and_catalog_is_unchanged(self):
        created = self.client.put(
            '/api/profiles/laserProfiles/test-diode',
            json={
                'revision': 1,
                'profile': {'name': 'Test diode', 'kind': 'diode'},
            },
        )
        self.assertEqual(created.status_code, 200, created.get_json())

        project = self.client.get(self.url).get_json()["project"]
        assignment = project["synchronizer"]
        assignment["laserProfileId"] = "test-diode"
        assignment["outputs"][7] = "diode-1"
        assignment["trigger"] = "rising"
        assignment.update(
            outputLevels=['LVTTL'] * 5 + ['TTL', 'LVTTL', 'LVTTL'],
            gated=[True, False] + [None] * 6,
            triggerVoltages=[5.0],
            gateVoltages=[3.3],
        )

        result = self.client.put(self.url + "/synchronizer", json={
            "revision": project["revision"], "synchronizer": assignment,
        })
        self.assertEqual(result.status_code, 200)
        saved = result.get_json()["project"]
        self.assertEqual(saved["synchronizer"], assignment)
        self.assertEqual(saved["revision"], project["revision"] + 1)

        restarted = simulated_app(self.root).test_client()
        self.assertEqual(restarted.get(self.url).get_json()["project"], saved)
        self.assertEqual(json.loads((self.folder / "project.json").read_text("utf-8")), saved)
        self.assertFalse((self.folder / "opensync.json").exists())

    def test_creation_retry_after_restart_returns_the_original_project_without_overwriting_edits(self):
        intent = {"creationId": "8ab74476-b90d-492d-baf1-08e86253588d", "name": "Flow test", "notes": "first"}
        created = self.client.post("/api/projects", json=intent)
        self.assertEqual(created.status_code, 201)
        original = created.get_json()["project"]
        project_url = "/api/projects/" + original["id"]
        edited = self.client.put(project_url + "/settings", json={"revision": 1, "settings": {"notes": "later edit"}})
        self.assertEqual(edited.status_code, 200)
        project_file = Path(created.get_json()["projectPath"]) / "project.json"
        saved_bytes = project_file.read_bytes()

        restarted = simulated_app(self.root).test_client()
        retry = restarted.post("/api/projects", json={
            "notes": "first", "name": " Flow test ", "creationId": intent["creationId"],
        })
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.get_json(), edited.get_json())
        self.assertEqual(project_file.read_bytes(), saved_bytes)

        changed = restarted.post("/api/projects", json={**intent, "notes": "different intent"})
        self.assertEqual(changed.status_code, 409)
        self.assertIn("already created", changed.get_json()["error"])
        self.assertEqual(project_file.read_bytes(), saved_bytes)
        projects = restarted.get("/api/projects").get_json()["projects"]
        self.assertEqual([item["id"] for item in projects if item["name"] == "Flow test"], [original["id"]])

        for invalid in (None, "../elsewhere", {"id": "bad"}):
            with self.subTest(invalid=invalid):
                response = restarted.post("/api/projects", json={**intent, "creationId": invalid})
                self.assertEqual(response.status_code, 422)

    def test_concurrent_creation_retries_publish_one_folder(self):
        second = simulated_app(self.root)
        intent = {"creationId": "c4a18cbf-b649-41aa-9dce-c571bb0b18e2", "name": "Concurrent project"}
        start = threading.Barrier(2)

        def submit(app):
            with app.test_client() as client:
                start.wait(timeout=5)
                response = client.post("/api/projects", json=intent)
                return response.status_code, response.get_json()["project"]["id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, retry = list(pool.map(submit, (self.app, second)))
        self.assertEqual({first[0], retry[0]}, {200, 201})
        self.assertEqual(first[1], retry[1])
        self.assertTrue((self.root / intent["name"] / "project.json").is_file())

    def test_missing_acquisition_rejects_save_without_rewriting(self):
        path = self.folder / 'project.json'
        legacy = json.loads(path.read_text(encoding='utf-8'))
        defaults = legacy.pop('acquisition')
        path.write_text(json.dumps(legacy), encoding='utf-8')
        before = path.read_bytes()

        self.assertEqual(self.client.get(self.url).status_code, 409)
        saved = self.client.put(
            self.url + '/acquisition',
            json={'revision': legacy['revision'], 'acquisition': defaults},
        )
        self.assertEqual(saved.status_code, 409)
        self.assertEqual(path.read_bytes(), before)

    def test_offline_acquisition_save_is_local_to_the_open_project(self):
        other = self.folder / 'project.json'
        original = other.read_bytes()
        created = self.client.post('/api/projects', json={'name': 'Offline'})
        project = created.get_json()['project']
        self.assertFalse(project['cameras'])
        self.assertIsNone(project['synchronizer']['deviceId'])

        url = '/api/projects/' + project['id']
        settings = {
            **project['acquisition'],
            'start': 'physical',
            'interframeUs': 116,
        }

        inventory = DeviceInventory(self.root / 'host.lock')
        live = application_factory(
            self.root,
            profile_root=self.root / '.profiles',
            inventory=inventory,
            user_state=UserState(self.root / ".host"),
        ).test_client()
        self.assertIsNone(inventory.latest)

        with mock.patch.object(
            inventory,
            'refresh',
            side_effect=AssertionError('Save started device discovery'),
        ) as discover:
            saved = live.put(
                url + '/acquisition',
                json={'revision': project['revision'], 'acquisition': settings},
            )
            discover.assert_not_called()

        self.assertEqual(saved.status_code, 200, saved.get_json())
        current = live.get(url + '/capture/current').get_json()
        self.assertEqual(current, {})
        self.assertEqual(other.read_bytes(), original)

        restarted = simulated_app(self.root).test_client()
        reopened = restarted.get(url).get_json()['project']
        self.assertEqual(reopened['acquisition'], settings)

    def test_saved_send_live_is_disabled_only_on_acquisition_save(self):
        path = self.folder / 'project.json'
        project = json.loads(path.read_text(encoding='utf-8'))
        project['acquisition']['sendLive'] = True
        path.write_text(json.dumps(project), encoding='utf-8')
        original = path.read_bytes()

        restarted = simulated_app(self.root).test_client()
        loaded = restarted.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        self.assertEqual(loaded.get_json()['project'], project)
        self.assertEqual(path.read_bytes(), original)

        settings = {**project['acquisition'], 'interframeUs': 520}
        saved = restarted.put(
            self.url + '/acquisition',
            json={
                'revision': project['revision'],
                'acquisition': settings,
            },
        )
        expected = {
            **project,
            'revision': project['revision'] + 1,
            'acquisition': {**settings, 'sendLive': False},
        }

        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(saved.get_json()['project'], expected)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), expected)

    def test_invalid_and_stale_acquisition_saves_leave_the_manifest_unchanged(self):
        project = self.client.get(self.url).get_json()["project"]
        path = self.folder / "project.json"
        before = path.read_bytes()
        values = project["acquisition"]
        for changes in (
            {"unknownField": 1}, {"exposureUs": 0}, {"interframeUs": None}, {"pulseEnergyPercent": True},
            {"sampleCount": 2.5}, {"repetitionFrequencyHz": float("nan")}, {"triggerDelayUs": -1},
            {"triggerSkips": -1}, {"warmUpTriggers": 2**53}, {"mode": "double-pulse"}, {"triggerMode": "auto"},
            {'start': 'automatic'},
            {'start': None},
            {"saveTiffs": "yes"}, {"sendLive": 1},
        ):
            with self.subTest(changes=changes):
                result = self.client.put(self.url + "/acquisition", json={
                    "revision": project["revision"], "acquisition": {**values, **changes},
                })
                self.assertEqual(result.status_code, 422, result.get_json())
        self.assertEqual(path.read_bytes(), before)

        single = {**values, "mode": "single_exposure", "interframeUs": None}
        saved = self.client.put(self.url + "/acquisition", json={"revision": project["revision"], "acquisition": single})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        persist = path.read_bytes()
        stale = self.client.put(self.url + "/acquisition", json={"revision": project["revision"], "acquisition": values})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(path.read_bytes(), persist)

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
            {"deviceId": "opensync:SYNC003", "profileId": "sync-standard"}, {"registrations": []},
            {"registrations": [{"deviceId": "opensync:SYNC001", "profileId": "absent"}]},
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
        workspace = self.client.get(self.url + "/devices").get_json()
        project = workspace["project"]
        assignment = copy.deepcopy(project["synchronizer"])
        assignment["registrations"].append({"deviceId": "opensync:SYNC003", "profileId": "sync-standard"})
        assignment.update(deviceId="opensync:SYNC003", profileId="sync-standard")

        saved = self.client.put(self.url + "/synchronizer", json=assignment_request(
            workspace, "synchronizer", assignment,
        ))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get(self.url).get_json()["project"]["synchronizer"], assignment)

    def test_unregister_preserves_routing_and_can_remove_the_last_device(self):
        workspace = self.client.get(self.url + "/devices").get_json()
        assignment = copy.deepcopy(workspace["project"]["synchronizer"])
        main, = assignment["registrations"]
        spare = {"deviceId": "opensync:SYNC002", "profileId": main["profileId"]}
        assignment["registrations"].append(spare)

        registered = self.client.put(
            self.url + "/synchronizer",
            json=assignment_request(workspace, "synchronizer", assignment),
        )
        self.assertEqual(registered.status_code, 200, registered.get_json())
        project = registered.get_json()["project"]
        original = project["synchronizer"]
        self.assertEqual(original["registrations"], [main, spare])

        def save(revision, device_id, registrations):
            return self.client.put(self.url + "/synchronizer", json={
                "revision": revision, "synchronizer": {"deviceId": device_id, "registrations": registrations},
            })

        revision = project["revision"]
        active = save(revision, main["deviceId"], [main])
        self.assertEqual(active.status_code, 200)
        self.assertEqual(active.get_json()["project"]["synchronizer"], {**original, "registrations": [main]})
        self.assertEqual(save(revision, None, []).status_code, 409)
        revision = active.get_json()["project"]["revision"]
        path = self.folder / "project.json"
        before = path.read_bytes()
        for device, registrations in ((main["deviceId"], []), (None, [main, main]), (spare["deviceId"], [spare])):
            self.assertEqual(save(revision, device, registrations).status_code, 422)
        self.assertEqual(path.read_bytes(), before)

        cleared = save(revision, None, [])
        self.assertEqual(cleared.status_code, 200)
        reopened = simulated_app(self.root).test_client().get(self.url).get_json()["project"]
        self.assertEqual(reopened["synchronizer"], {**original, "deviceId": None, "registrations": []})
        self.assertEqual(reopened["cameras"], project["cameras"])

    def test_damaged_saved_profile_is_reported_without_changing_project(self):
        path = self.folder / "project.json"
        definitions = json.loads(path.read_text("utf-8"))
        del definitions["setupRecords"]["laserProfiles"][0]["oscillators"]
        path.write_text(json.dumps(definitions), encoding="utf-8")
        original_project = (self.folder / "project.json").read_bytes()

        listing = self.client.get("/api/projects")
        self.assertEqual(listing.status_code, 200)
        self.assertIn("wake-experiment", {item["id"] for item in listing.get_json()["projects"]})
        self.assertEqual(self.client.get("/api/projects/wake-experiment").status_code, 200)
        read = self.client.get(self.url)
        self.assertEqual(read.status_code, 409)
        self.assertIn("oscillator", read.get_json()["error"])
        write = self.client.put(self.url + "/settings", json={"settings": {"notes": "draft"}, "revision": 1})
        self.assertEqual(write.status_code, 409)
        self.assertEqual((self.folder / "project.json").read_bytes(), original_project)

    def test_one_unreadable_project_does_not_hide_the_other_projects(self):
        broken = self.folder / "project.json"
        original_open = Path.open

        def open_readable_files(path, *args, **kwargs):
            if path == broken:
                raise PermissionError("test read denied for one project")
            return original_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", open_readable_files):
            response = self.client.get("/api/projects")
            self.assertEqual(response.status_code, 200)
            projects = {project["id"]: project["name"] for project in response.get_json()["projects"]}
            self.assertNotIn("jet-experiment", projects)
            self.assertEqual(projects["wake-experiment"], "Wake experiment")
            self.assertEqual(self.client.get("/api/projects/wake-experiment").status_code, 200)

            with self.assertLogs(self.app.logger, "ERROR"):
                error = self.client.get(self.url)
            self.assertEqual(error.status_code, 500)
            self.assertIn("storage", error.get_json()["error"])

    def test_full_record_byte_limit_rejects_update_and_accepts_exact_limit(self):
        path = self.folder / "project.json"
        project = json.loads(path.read_text("utf-8"))
        project["notes"] = ""
        project["extension"] = ""
        base = json.dumps(project, ensure_ascii=False, indent=2) + "\n"
        limit = 1024 * 1024
        project["extension"] = "x" * (limit - 40 - len(base.encode("utf-8")))
        original = (json.dumps(project, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        path.write_bytes(original)
        self.assertEqual(len(original), limit - 40)

        # Thirty characters add sixty UTF-8 bytes, crossing the on-disk size limit.
        body = {"revision": project["revision"], "settings": {"notes": "é" * 30}}
        rejected = self.client.put(self.url + "/settings", json=body)
        self.assertEqual(rejected.status_code, 422)
        self.assertIn("1 MiB", rejected.get_json()["error"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.client.get(self.url).get_json()["project"]["revision"], project["revision"])

        body["settings"]["notes"] = "é" * 20
        saved = self.client.put(self.url + "/settings", json=body)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(path.stat().st_size, limit)
        self.assertEqual(self.client.get(self.url).get_json()["project"], saved.get_json()["project"])

    def test_saved_input_counts_are_rejected_without_writes(self):
        path = self.folder / 'project.json'
        project = json.loads(path.read_bytes())
        profile = project['setupRecords']['profiles'][0]
        profile['triggerChannels'] = 1
        path.write_text(json.dumps(project), encoding='utf-8')
        before = path.read_bytes()

        self.assertEqual(self.client.get(self.url).status_code, 409)
        response = self.client.put(self.url + '/settings', json={
            'revision': project['revision'], 'settings': {'notes': 'test'},
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(path.read_bytes(), before)

    def test_camera_routes_are_bounded(self):
        project_path = self.folder / 'project.json'
        workspace = self.client.get(self.url).get_json()
        project = workspace['project']
        routes = [f'camera-{index}' for index in range(8)]
        assignment = {**project['synchronizer'], 'outputs': routes}
        response = self.client.put(
            self.url + '/synchronizer',
            json={
                'revision': project['revision'],
                'synchronizer': assignment,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        saved = response.get_json()['project']
        self.assertEqual(saved['synchronizer'], assignment)
        original_project = project_path.read_bytes()

        for invalid in ('camera-8', 'camera-11'):
            with self.subTest(output=invalid):
                rejected = self.client.put(
                    self.url + '/synchronizer',
                    json={
                        'revision': saved['revision'],
                        'synchronizer': {
                            **assignment,
                            'outputs': [invalid, *routes[1:]],
                        },
                    },
                )
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(project_path.read_bytes(), original_project)

    def test_catalog_output_count_is_bounded(self):
        path = self.folder / 'project.json'
        project = json.loads(path.read_bytes())
        profile = project['setupRecords']['profiles'][0]
        profile['outputChannels'] = 257
        path.write_text(json.dumps(project), encoding='utf-8')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 409)
        self.assertIn('256', response.get_json()['error'])

    def test_large_valid_assignment_round_trips_and_oversized_http_body_is_rejected(self):
        project_path = self.folder / "project.json"
        project = json.loads(project_path.read_bytes())
        library = self.client.get('/api/profiles').get_json()
        sync = library['profiles'][0].copy()
        profile_id = sync.pop('id')
        sync['outputChannels'] = 256
        updated = self.client.put(
            '/api/profiles/profiles/' + profile_id,
            json={'revision': library['revision'], 'profile': sync},
        )
        self.assertEqual(updated.status_code, 200, updated.get_json())
        project['setupRecords']['profiles'][0]['outputChannels'] = 256
        project['synchronizer']['outputs'] = ['camera-0'] * 256
        project_path.write_text(json.dumps(project, indent=2), encoding="utf-8")

        loaded = self.client.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        assignment = loaded.get_json()["project"]["synchronizer"]
        assignment["outputs"][-1] = "unassigned"
        payload = {"revision": project["revision"], "synchronizer": assignment}
        wire = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.assertLess(len(wire), 1024 * 1024)
        result = self.client.put(self.url + "/synchronizer", data=wire, content_type="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["project"]["synchronizer"], assignment)

        restarted = simulated_app(self.root).test_client()
        persisted = restarted.get(self.url).get_json()["project"]
        self.assertEqual(persisted["synchronizer"], assignment)
        wire = json.dumps({"revision": persisted["revision"], "synchronizer": assignment}).encode("utf-8")
        at_limit = restarted.put(
            self.url + "/synchronizer", data=wire.ljust(1024 * 1024, b" "), content_type="application/json"
        )
        self.assertEqual(at_limit.status_code, 200)

        original = project_path.read_bytes()
        oversized = wire.ljust(1024 * 1024 + 1, b" ")
        rejected = restarted.put(self.url + "/synchronizer", data=oversized, content_type="application/json")
        self.assertEqual(rejected.status_code, 413)
        self.assertIn("error", rejected.get_json())
        self.assertEqual(project_path.read_bytes(), original)

    def streamed_request(self, method, url, body, media_type="application/json"):
        stream = io.BytesIO(body)
        response = self.client.open(url, method=method, content_type=media_type, environ_overrides={
            "wsgi.input": stream, "wsgi.input_terminated": True, "HTTP_TRANSFER_ENCODING": "chunked",
        })
        return response, stream.tell()

    def test_streamed_create_and_update_require_a_complete_body_before_writing(self):
        limit = 1024 * 1024
        project_file = self.folder / "project.json"
        cases = (
            ("POST", "/api/projects", {"name": "Streamed project"}, 201, "name", "Streamed project"),
            ("PUT", self.url + "/settings", {"revision": 1, "settings": {"notes": "Streamed edit"}},
             200, "notes", "Streamed edit"),
        )
        for method, url, value, success, field, expected in cases:
            with self.subTest(method=method):
                at_limit = json.dumps(value).encode("utf-8").ljust(limit, b" ")
                original = project_file.read_bytes()
                folders = set(self.root.iterdir())
                for tail in (b" ", b"!", b"!" * 65536):
                    with self.subTest(extra_bytes=len(tail), first_byte=tail[:1]):
                        response, consumed = self.streamed_request(method, url, at_limit + tail)
                        self.assertEqual(response.status_code, 413)
                        self.assertTrue(response.get_json()["error"])
                        self.assertLessEqual(consumed, limit + 1)
                        self.assertEqual(set(self.root.iterdir()), folders)
                        self.assertEqual(project_file.read_bytes(), original)

                accepted, consumed = self.streamed_request(method, url, at_limit)
                self.assertEqual(accepted.status_code, success)
                self.assertEqual(consumed, limit)
                self.assertEqual(accepted.get_json()["project"][field], expected)

    def test_streamed_request_preserves_json_validation_and_configured_limit(self):
        self.app.config["MAX_CONTENT_LENGTH"] = 64
        for body, media_type, status in (
            (b"{}", "text/plain", 415),
            (b"{}!", "application/json", 400),
            (b"[]", "application/vnd.opencapture+json", 422),
            (b"{}".ljust(65, b" "), "application/json", 413),
        ):
            with self.subTest(media_type=media_type, status=status):
                response, _ = self.streamed_request("POST", "/api/projects", body, media_type)
                self.assertEqual(response.status_code, status)
                self.assertTrue(response.get_json()["error"])
        self.assertEqual(len(self.client.get("/api/projects").get_json()["projects"]), 2)

    def test_concurrent_edits_across_instances_require_current_revision(self):
        other = simulated_app(self.root)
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
        with mock.patch("opencapture.projects.store.os.replace", side_effect=PermissionError("test failure")):
            with self.assertLogs(self.app.logger, "ERROR"):
                result = self.client.put(self.url + "/settings", json=body)

        self.assertEqual(result.status_code, 500)
        self.assertTrue(result.get_json()["error"])
        self.assertEqual((self.folder / "project.json").read_bytes(), original)
        self.assertEqual(list(self.folder.glob(".write-*")), [])
        self.assertEqual(self.client.put(self.url + "/settings", json=body).status_code, 200)

    def test_image_layout_is_chosen_only_when_creating_a_project(self):
        for layout, other in (("Single folder", "Per camera"), ("Per camera", "Single folder")):
            with self.subTest(layout=layout):
                created = self.client.post("/api/projects", json={"name": "Layout " + layout, "imageLayout": layout})
                self.assertEqual(created.status_code, 201)
                project = created.get_json()["project"]
                self.assertEqual(project["imageLayout"], layout)
                url = "/api/projects/" + project["id"]
                path = Path(created.get_json()["projectPath"]) / "project.json"
                original = path.read_bytes()

                rejected = self.client.put(url + "/settings", json={
                    "revision": project["revision"], "settings": {"imageLayout": other, "notes": "Rejected edit"},
                })
                self.assertEqual(rejected.status_code, 422)
                self.assertIn("Image layout", rejected.get_json()["error"])
                self.assertEqual(path.read_bytes(), original)

                # Older editors send all settings, including the current layout.
                saved = self.client.put(url + "/settings", json={
                    "revision": project["revision"], "settings": {"imageLayout": layout, "notes": "Updated notes"},
                })
                self.assertEqual(saved.status_code, 200)
                reopened = self.client.get(url).get_json()["project"]
                self.assertEqual(reopened["imageLayout"], layout)
                self.assertEqual(reopened["notes"], "Updated notes")

    def test_project_creation_settings_and_camera_assignments(self):
        created = self.client.post("/api/projects", json={
            "rootId": "projects", "name": "Wake measurements", "notes": "First line\nSecond line",
        })
        self.assertEqual(created.status_code, 201)
        project = created.get_json()["project"]
        url = "/api/projects/" + project["id"]
        self.assertFalse(project["cameras"])
        self.assertFalse(project["setupRecords"])
        self.assertIsNone(project["synchronizer"]["deviceId"])
        self.assertFalse((Path(created.get_json()["projectPath"]) / "opensync.json").exists())
        self.assertEqual(project["notes"], "First line\nSecond line")
        projects = self.client.get("/api/projects").get_json()["projects"]
        self.assertIn(project["id"], [row["id"] for row in projects])

        updated = self.client.put(url + "/settings", json={
            "revision": project["revision"], "settings": {"name": "New title", "projectType": "Stereo"},
        })
        self.assertEqual(updated.status_code, 200)
        renamed = updated.get_json()["project"]
        self.assertEqual(renamed["id"], project["id"])
        self.assertEqual(renamed["name"], "New title")

        cameras = [
            {"deviceId": "gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002", "profileId": "camera-a2a1920-160umbas", "slot": "cam1"},
            {"deviceId": "gentl-cti:demo:fixture.cti:USB3:40192007:Basler:40192007", "profileId": "camera-a2a1920-160umbas", "slot": "cam7"},
        ]
        workspace = self.client.get(url + "/devices").get_json()
        saved = self.client.put(url + "/cameras", json=assignment_request(
            workspace, "cameras", cameras,
        ))
        self.assertEqual(saved.status_code, 200)
        new_client = simulated_app(self.root).test_client()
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
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("opensync", response.get_json())
        listing = self.client.get("/api/projects").get_json()["projects"]
        self.assertNotIn("alias", {project["id"] for project in listing})

    def test_failed_project_creation_never_exposes_a_partial_folder(self):
        from opencapture.projects import store

        write_record = store.write_record

        def fail_project_write(path, value):
            write_record(path, value)
            if path.name == "project.json":
                raise OSError("test storage failure")

        original = self.client.get("/api/projects").get_json()
        with mock.patch("opencapture.projects.store.write_record", side_effect=fail_project_write):
            with self.assertLogs(self.app.logger, "ERROR"):
                response = self.client.post("/api/projects", json={"name": "Unpublished"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.client.get("/api/projects").get_json(), original)
        self.assertEqual(list(self.root.glob(".create-*")), [])


if __name__ == "__main__":
    unittest.main()
