import copy
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest import mock

from opencapture.adapters.discovery import DeviceInventory
from opencapture.app import create_app as application_factory
from opencapture.experiment import load_project_plan
from opencapture.projects.store import read_record, write_record
from opencapture.user_state import UserState

create_app = partial(application_factory, demo=True)


class ProjectAPITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "projects"
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('OPENCAPTURE_PROFILE_ROOT', None)

        self.app = create_app(self.root)
        self.client = self.app.test_client()
        self.url = "/api/projects/jet-experiment"
        self.folder = self.root / "jet-experiment"

    def test_open_single_input_profile_from_mixed_legacy_library(self):
        state = UserState(self.root.parent / 'host')
        catalog_file = self.folder / 'opensync.json'
        catalog = read_record(catalog_file)
        standard = catalog['profiles'][0]
        del standard['externalTrigger'], standard['externalGate']
        standard.update(triggerChannels=1, gateChannels=1)
        dual = {
            **standard, 'id': 'dual', 'name': 'Dual gate', 'gateChannels': 2,
        }
        catalog['profiles'].append(dual)
        write_record(catalog_file, catalog)

        with state.lock:
            for record in (standard, dual):
                manifest = state.manifest_for_update()
                entries = manifest['profiles']['synchronizer']
                file, contents = state.profile_file('synchronizer', record)
                state.replace(manifest, entries, record['id'], file, contents)

        client = create_app(
            self.root, profile_root=state.root / 'profiles', user_state=state,
        ).test_client()
        library = client.get('/api/profiles').get_json()
        profiles = {row['id']: row for row in library['profiles']}
        self.assertEqual(profiles['dual'], dual)

        response = client.get(self.url)
        self.assertEqual(response.status_code, 200, response.get_json())
        workspace = response.get_json()
        profiles = {
            row['id']: row for row in workspace['opensync']['profiles']
        }
        self.assertIs(profiles['sync-standard']['externalTrigger'], True)
        self.assertIs(profiles['sync-standard']['externalGate'], True)
        self.assertEqual(profiles['dual']['gateChannels'], 2)

        project = workspace['project']
        assignment = project['synchronizer']
        assignment['profileId'] = 'dual'
        assignment['registrations'][0]['profileId'] = 'dual'
        rejected = client.put(
            self.url + '/synchronizer',
            json={'revision': project['revision'], 'synchronizer': assignment},
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertIn('gate', rejected.get_json()['error'].lower())
        self.assertEqual(read_record(catalog_file)['profiles'][-1], dual)

        profile_url = '/api/profiles/profiles/dual'
        corrected = client.put(
            profile_url,
            json={
                'revision': library['revision'],
                'profile': {
                    'name': 'Dual gate',
                    'adapter': dual['adapter'],
                    'outputChannels': dual['outputChannels'],
                    'externalTrigger': True,
                    'externalGate': True,
                },
            },
        )
        self.assertEqual(corrected.status_code, 200, corrected.get_json())
        saved = client.put(
            self.url + '/synchronizer',
            json={'revision': project['revision'], 'synchronizer': assignment},
        )
        self.assertEqual(saved.status_code, 200, saved.get_json())

        removed = client.delete(
            profile_url,
            json={'revision': corrected.get_json()['revision']},
        )
        self.assertEqual(removed.status_code, 200, removed.get_json())
        remaining = [row['id'] for row in removed.get_json()['profiles']]
        self.assertNotIn('dual', remaining)
        self.assertEqual(client.get(self.url).status_code, 200)

    def test_internal_only_legacy_project_opens_saves_and_runs(self):
        catalog_file = self.folder / 'opensync.json'
        catalog = read_record(catalog_file)
        profile = catalog['profiles'][0]
        profile['id'] = 'internal-only'
        del profile['externalTrigger'], profile['externalGate']
        profile.update(triggerChannels=0, gateChannels=0)
        catalog.update(triggerFunctions=[], gateFunctions=[])
        write_record(catalog_file, catalog)

        project_file = self.folder / 'project.json'
        project = read_record(project_file)
        sync = project['synchronizer']
        sync.update(profileId='internal-only', trigger=[], gate=[])
        for entry in sync['registrations']:
            entry['profileId'] = 'internal-only'
        project['acquisition']['interframeUs'] = 100
        write_record(project_file, project)

        opened = self.client.get(self.url)
        self.assertEqual(opened.status_code, 200, opened.get_json())
        assignment = opened.get_json()['project']['synchronizer']
        self.assertEqual(assignment['trigger'], 'disabled')
        self.assertEqual(assignment['gate'], 'disabled')
        saved = self.client.put(
            self.url + '/synchronizer',
            json={'revision': project['revision'], 'synchronizer': assignment},
        )
        self.assertEqual(saved.status_code, 200, saved.get_json())
        reopened = create_app(self.root).test_client().get(self.url)
        self.assertEqual(
            reopened.get_json()['project']['synchronizer'], assignment,
        )

        plan = load_project_plan(
            self.folder,
            {'projects': self.root},
            {'root': 'projects', 'folder': 'jet-experiment'},
        ).as_dict()
        self.assertEqual(plan['capture']['timing'], 'free_run')
        self.assertEqual(plan['opensync']['trigger'], [])
        self.assertEqual(plan['opensync']['gate'], [])

    def test_assignment_survives_restart_and_catalog_is_unchanged(self):
        original_catalog = (self.folder / "opensync.json").read_bytes()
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
        assignment.update(deviceId="sync-spare", profileId="sync-standard", laserProfileId="test-diode")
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

        restarted = create_app(self.root).test_client()
        self.assertEqual(restarted.get(self.url).get_json()["project"], saved)
        self.assertEqual(json.loads((self.folder / "project.json").read_text("utf-8")), saved)
        self.assertEqual((self.folder / "opensync.json").read_bytes(), original_catalog)

    def test_creation_retry_after_restart_returns_the_original_project_without_overwriting_edits(self):
        intent = {"creationId": "8ab74476-b90d-492d-baf1-08e86253588d", "name": "Flow test", "notes": "first"}
        created = self.client.post("/api/projects", json=intent)
        self.assertEqual(created.status_code, 201)
        original = created.get_json()["project"]
        project_url = "/api/projects/" + original["id"]
        edited = self.client.put(project_url + "/settings", json={"revision": 1, "settings": {"notes": "later edit"}})
        self.assertEqual(edited.status_code, 200)
        project_file = self.root / original["id"] / "project.json"
        saved_bytes = project_file.read_bytes()

        restarted = create_app(self.root).test_client()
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
        second = create_app(self.root)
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
        self.assertEqual(len(list(self.root.glob("p-*"))), 1)

    def test_acquisition_save_upgrades_a_legacy_project_on_write(self):
        path = self.folder / 'project.json'
        legacy = json.loads(path.read_text(encoding='utf-8'))
        defaults = legacy.pop('acquisition')
        path.write_text(json.dumps(legacy), encoding='utf-8')
        before = path.read_bytes()

        loaded = self.client.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        self.assertNotIn('acquisition', loaded.get_json()['project'])
        self.assertEqual(path.read_bytes(), before)

        settings = {
            **defaults,
            'interframeUs': 440,
            'start': 'physical',
            'triggerMode': 'triggered',
            'triggerSkips': 0,
            'triggerDelayUs': 13.5,
            'mode': 'autocorrelation',
            'saveTiffs': False,
            'sendLive': True,
        }
        saved = self.client.put(
            self.url + '/acquisition',
            json={
                'revision': legacy['revision'],
                'acquisition': settings,
            },
        )
        expected = {
            **legacy,
            'revision': legacy['revision'] + 1,
            'acquisition': {**settings, 'sendLive': False},
        }

        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(saved.get_json()['project'], expected)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), expected)
        restarted = create_app(self.root).test_client()
        self.assertEqual(restarted.get(self.url).get_json()['project'], expected)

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

        restarted = create_app(self.root).test_client()
        reopened = restarted.get(url).get_json()['project']
        self.assertEqual(reopened['acquisition'], settings)

    def test_saved_send_live_is_disabled_only_on_acquisition_save(self):
        path = self.folder / 'project.json'
        project = json.loads(path.read_text(encoding='utf-8'))
        project['acquisition']['sendLive'] = True
        path.write_text(json.dumps(project), encoding='utf-8')
        original = path.read_bytes()

        restarted = create_app(self.root).test_client()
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
            {"deviceId": "sync-port-3", "profileId": "sync-standard"}, {"registrations": []},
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
        assignment["registrations"].append({"deviceId": "sync-port-3", "profileId": "sync-standard"})
        assignment.update(deviceId="sync-port-3", profileId="sync-standard")

        saved = self.client.put(self.url + "/synchronizer", json={
            "revision": project["revision"], "synchronizer": assignment,
        })
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get(self.url).get_json()["project"]["synchronizer"], assignment)

    def test_unregister_preserves_routing_and_can_remove_the_last_device(self):
        catalog_path = self.folder / "opensync.json"
        catalog = json.loads(catalog_path.read_bytes())
        catalog["profiles"][0]["externalTrigger"] = False
        catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
        original_catalog = catalog_path.read_bytes()
        project = self.client.get(self.url).get_json()["project"]
        original = project["synchronizer"]
        main, spare = original["registrations"]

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
        reopened = create_app(self.root).test_client().get(self.url).get_json()["project"]
        self.assertEqual(reopened["synchronizer"], {**original, "deviceId": None, "registrations": []})
        self.assertEqual(reopened["cameras"], project["cameras"])
        self.assertEqual(catalog_path.read_bytes(), original_catalog)

    def test_damaged_external_profile_is_reported_without_changing_either_file(self):
        path = self.folder / "opensync.json"
        definitions = json.loads(path.read_text("utf-8"))
        del definitions["laserProfiles"][0]["oscillators"]
        path.write_text(json.dumps(definitions), encoding="utf-8")
        original_project = (self.folder / "project.json").read_bytes()
        original_catalog = path.read_bytes()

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
        self.assertEqual(path.read_bytes(), original_catalog)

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
            self.assertEqual(projects["jet-experiment"], "jet-experiment")
            self.assertEqual(projects["wake-experiment"], "Wake experiment")
            self.assertEqual(self.client.get("/api/projects/wake-experiment").status_code, 200)

            with self.assertLogs(self.app.logger, "ERROR"):
                error = self.client.get(self.url)
            self.assertEqual(error.status_code, 500)
            self.assertIn("storage", error.get_json()["error"])

    def test_full_record_byte_limit_rejects_update_and_accepts_exact_limit(self):
        path = self.folder / "project.json"
        project = json.loads(path.read_text("utf-8"))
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

    def test_disabled_capability_preserves_valid_input_assignments(self):
        path = self.folder / "opensync.json"
        catalog = json.loads(path.read_text("utf-8"))
        catalog["profiles"][0].update(externalTrigger=False, externalGate=True)
        path.write_text(json.dumps(catalog), encoding="utf-8")

        loaded = self.client.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        project = loaded.get_json()["project"]
        legacy = project["synchronizer"]
        edited = self.client.put(self.url + "/settings", json={"revision": project["revision"], "settings": {"notes": "edit"}})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.get_json()["project"]["synchronizer"], legacy)
        revision = edited.get_json()["project"]["revision"]

        for trigger, gate in (("disabled", ["active-high", "disabled"]), ([], "disabled"),
                              (["rising"], ["active-high", "disabled"]), ([], ["active-high"]),
                              ([], ["active-high", "unrecognized"])):
            with self.subTest(trigger=trigger, gate=gate):
                assignment = {**legacy, "trigger": trigger, "gate": gate}
                bad = self.client.put(self.url + "/synchronizer", json={"revision": revision, "synchronizer": assignment})
                self.assertEqual(bad.status_code, 422)

        assignment = {**legacy, "trigger": "rising", "gate": "active-low"}
        saved = self.client.put(self.url + "/synchronizer", json={"revision": revision, "synchronizer": assignment})
        self.assertEqual(saved.status_code, 200)
        reopened = create_app(self.root).test_client().get(self.url)
        self.assertEqual(reopened.get_json()["project"]["synchronizer"], assignment)

    def test_camera_routes_are_bounded_without_rewriting_legacy_catalogs(self):
        catalog_path = self.folder / 'opensync.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        catalog['outputFunctions'].extend(
            {'id': f'camera-{index}', 'name': f'cam{index}'}
            for index in range(8, 12)
        )
        catalog['outputFunctions'].extend(
            [
                {'id': 'lab/monitor', 'name': 'Bench monitor'},
                {'id': 'camera-illuminator', 'name': 'Camera illuminator'},
            ]
        )
        catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
        original_catalog = catalog_path.read_bytes()
        project_path = self.folder / 'project.json'
        original_project = project_path.read_bytes()

        loaded = self.client.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        workspace = loaded.get_json()
        functions = workspace['opensync']['outputFunctions']
        expected = [
            function
            for function in catalog['outputFunctions']
            if function['id'] not in {
                'camera-8',
                'camera-9',
                'camera-10',
                'camera-11',
            }
        ]
        self.assertEqual(functions, expected)
        self.assertEqual(project_path.read_bytes(), original_project)
        self.assertEqual(catalog_path.read_bytes(), original_catalog)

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

        assignment['outputs'] = [
            'unassigned',
            'flashlamp-1',
            'q-switch-1',
            'flashlamp-2',
            'q-switch-2',
            'diode-1',
            'lab/monitor',
            'camera-illuminator',
        ]
        response = self.client.put(
            self.url + '/synchronizer',
            json={
                'revision': saved['revision'],
                'synchronizer': assignment,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        reopened = create_app(self.root).test_client().get(self.url)
        self.assertEqual(
            reopened.get_json()['project']['synchronizer'],
            assignment,
        )
        self.assertEqual(catalog_path.read_bytes(), original_catalog)

    def test_catalog_channel_counts_are_bounded_before_the_dialog_renders(self):
        path = self.folder / "opensync.json"
        catalog = json.loads(path.read_text("utf-8"))
        spare = {**catalog['profiles'][0], 'id': 'test-spare'}
        catalog['profiles'].append(spare)
        spare['outputChannels'] = 256
        path.write_text(json.dumps(catalog), encoding='utf-8')
        self.assertEqual(self.client.get(self.url).status_code, 200)

        spare['outputChannels'] = 257
        path.write_text(json.dumps(catalog), encoding='utf-8')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 409)
        self.assertIn('256', response.get_json()['error'])

    def test_large_valid_assignment_round_trips_and_oversized_http_body_is_rejected(self):
        project_path = self.folder / "project.json"
        catalog_path = self.folder / "opensync.json"
        project = json.loads(project_path.read_text("utf-8"))
        catalog = json.loads(catalog_path.read_text("utf-8"))
        profile = next(item for item in catalog["profiles"] if item["id"] == project["synchronizer"]["profileId"])
        profile['outputChannels'] = 256
        identifier = 'lab.example/' + 'namespaced-channel/' * 30
        catalog['outputFunctions'].append({'id': identifier, 'name': 'Lab output'})
        project['synchronizer']['outputs'] = [identifier] * 256
        catalog_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
        project_path.write_text(json.dumps(project, indent=2), encoding="utf-8")

        loaded = self.client.get(self.url)
        self.assertEqual(loaded.status_code, 200)
        assignment = loaded.get_json()["project"]["synchronizer"]
        assignment["outputs"][-1] = "unassigned"
        payload = {"revision": project["revision"], "synchronizer": assignment}
        wire = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.assertGreater(len(wire), 128 * 1024)
        self.assertLess(len(wire), 1024 * 1024)
        result = self.client.put(self.url + "/synchronizer", data=wire, content_type="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["project"]["synchronizer"], assignment)

        restarted = create_app(self.root).test_client()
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
        self.assertEqual(list(self.root.glob("p-*")), [])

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
                created = self.client.post("/api/projects", json={"name": "Layout test", "imageLayout": layout})
                self.assertEqual(created.status_code, 201)
                project = created.get_json()["project"]
                self.assertEqual(project["imageLayout"], layout)
                url = "/api/projects/" + project["id"]
                path = self.root / project["id"] / "project.json"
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
        self.assertFalse(project["sampleFrames"])
        self.assertIsNone(project["synchronizer"]["deviceId"])
        self.assertFalse((self.root / project["id"] / "opensync.json").exists())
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
            {"deviceId": "camera-device-02", "profileId": "camera-a2a1920-160umbas", "slot": "cam1"},
            {"deviceId": "camera-device-07", "profileId": "camera-a2a1920-160umbas", "slot": "cam7"},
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
