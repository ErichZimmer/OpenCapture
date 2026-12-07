import copy
import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from opencapture.adapters.discovery import DeviceInventory, scan_genicam, scan_opensync
from opencapture.app import create_app
from opencapture.experiment import resolve_acquisition
from opencapture.profiles.library import ProfileLibrary
from opencapture.projects.store import ProjectStore
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.detected = {"devices": [], "cameraDevices": [], "issues": []}
        self.inventory = Mock()
        self.inventory.latest = self.detected
        self.inventory.snapshot.side_effect = lambda refresh=False: copy.deepcopy(self.detected)
        self.client = self.application()

    def application(self, root="projects"):
        return create_app(self.base / root, profile_root=self.base / "profiles", inventory=self.inventory).test_client()

    def ok(self, response):
        self.assertIn(response.status_code, (200, 201), response.get_data(as_text=True))
        return response.get_json()

    def create(self, name="New experiment", **settings):
        return self.ok(self.client.post("/api/projects", json={"name": name, **settings}))

    def profile(self, category, identifier, record):
        revision = self.ok(self.client.get("/api/profiles"))["revision"]
        return self.ok(self.client.put(f"/api/profiles/{category}/{identifier}", json={"revision": revision, "profile": record}))

    def test_profile_edit_preserves_measured_shutter_margins(self):
        self.enterContext(patch.object(Path, 'home', return_value=self.base))
        margins = {
            'triggerJitterUs': 1,
            'exposureJitterUs': 0.25,
            'blindTimeUs': 30,
        }
        legacy = {
            'name': 'Measured camera',
            'adapter': 'genicam',
            'triggerDelayUs': 20,
            'minInterframeUs': 60,
            'maxFrameRateHz': 60,
            **margins,
        }
        saved = self.profile('cameraProfiles', 'measured', legacy)
        document = experiment_document()
        document['capture'].update(interframe_us=80, diode_pulse_duration_us=20)
        camera = document['cameras'][0]
        camera['exposure_us'] = 100

        def check_margins(library):
            camera['profile'] = next(
                row for row in library['cameraProfiles']
                if row['id'] == 'measured'
            )
            with self.assertRaisesRegex(ProjectError, 'fit in every camera'):
                resolve_acquisition(document)
            for key, value in margins.items():
                self.assertEqual(camera['profile'][key], value)

        check_margins(saved)
        edited = {
            'name': 'Renamed camera',
            'adapter': 'genicam',
            'triggerDelayUs': 20,
            'bitDepths': ['Mono8'],
            'timingByDepth': {
                'Mono8': {'minInterframeUs': 60, 'maxFrameRateHz': 60},
            },
        }
        self.profile('cameraProfiles', 'measured', edited)
        reopened = self.ok(self.application().get('/api/profiles'))
        check_margins(reopened)

    def test_trigger_limits_belong_to_each_profile(self):
        timer = {
            'name': 'Second timer',
            'adapter': 'opensync',
            'outputChannels': 8,
            'triggerChannels': 1,
            'gateChannels': 1,
            'minInternalRateHz': 7,
            'maxExternalRateHz': 4,
        }
        self.profile('profiles', 'timer', timer)
        reopened = self.ok(self.application().get('/api/profiles'))
        profiles = {row['id']: row for row in reopened['profiles']}
        self.assertEqual(profiles['sync-standard']['minInternalRateHz'], 0.0004)
        self.assertEqual(profiles['timer']['minInternalRateHz'], 7)
        self.assertEqual(profiles['timer']['maxExternalRateHz'], 4)
        self.assertIsNone(profiles['timer']['maxInternalRateHz'])
        self.assertIsNone(profiles['timer']['minExternalRateHz'])

    def test_unassigned_rate_save_needs_no_discovery(self):
        project = self.create()['project']
        settings = project['acquisition']
        settings['repetitionFrequencyHz'] = 0.0001
        self.inventory.snapshot.reset_mock()
        identifier = project['id']
        response = self.client.put(
            f'/api/projects/{identifier}/acquisition',
            json={'revision': project['revision'], 'acquisition': settings},
        )
        saved = self.ok(response)

        self.inventory.snapshot.assert_not_called()
        self.assertEqual(saved['project']['acquisition'], settings)

    def test_default_state_uses_the_home_directory(self):
        home = self.base / "operator"
        launch = self.base / "launch directory"
        home.mkdir()
        launch.mkdir()
        state = home / ".opencapture"

        with (
            patch.dict(os.environ),
            patch.object(Path, "home", return_value=home),
            patch.object(Path, "cwd", return_value=launch),
        ):
            os.environ.pop("OPENCAPTURE_PROJECT_ROOT", None)
            os.environ.pop("OPENCAPTURE_PROFILE_ROOT", None)
            client = create_app(inventory=self.inventory).test_client()
            library = self.ok(client.get("/api/projects"))
            self.assertEqual(Path(library["root"]["path"]), home / "OpenCapture Projects")
            self.assertTrue((state / "manifest.json").is_file())
            self.assertTrue((state / "profiles" / "camera-a2a1920-160umbas.json").is_file())
            self.assertTrue((state / "adapters" / "genicam.py").is_file())
            self.assertFalse((launch / ".opencapture").exists())

            created = self.ok(client.post("/api/projects", json={"name": "Installed capture"}))
            self.assertEqual(Path(created["projectPath"]), home / "OpenCapture Projects" / "Installed capture")
            restarted = create_app(inventory=self.inventory).test_client()
            reopened = self.ok(restarted.get("/api/projects/" + created["project"]["id"]))
            self.assertEqual(reopened["project"], created["project"])

            override = self.base / "configured projects"
            os.environ["OPENCAPTURE_PROJECT_ROOT"] = str(override)
            client = create_app(inventory=self.inventory).test_client()
            self.assertEqual(Path(self.ok(client.get("/api/projects"))["root"]["path"]), override)

    def test_shipped_profiles_match_the_two_basler_models(self):
        models = ['acA2500-60um', 'a2A1920-160umBAS', 'Unconfigured camera']
        self.detected['cameraDevices'] = [
            {
                'id': f'gentl:Basler:{serial}',
                'name': f'Basler {model}',
                'model': model,
                'serial': str(serial),
                'connection': 'USB3',
                'port': 'USB',
            }
            for serial, model in enumerate(models, 1)
        ]

        library = self.ok(self.client.get('/api/profiles'))
        cameras = library['cameraProfiles']
        models = {
            'acA2500-60um': (12, False, {'Mono8': (95, 60), 'Mono10': (95, 30)}),
            'a2A1920-160umBAS': (48, True, {'Mono8': (65, 160), 'Mono12': (130, 80)}),
        }
        self.assertEqual({row['name'] for row in cameras}, models.keys())
        for row in cameras:
            gain, sensor, timings = models[row['name']]
            self.assertEqual(row['adapter'], 'genicam')
            self.assertFalse(row['pivShutter'])
            self.assertEqual(row['triggerInput'], 1)
            self.assertEqual(row['triggerTtlWidthUs'], 100)
            self.assertEqual(row['triggerDelayUs'], 17)
            self.assertEqual(row['minExposureUs'], 100)
            self.assertEqual(row['defaultExposureUs'], 300)
            self.assertEqual(row['maxExposureUs'], 1_000_000)
            self.assertEqual(row['minGainDb'], 0)
            self.assertEqual(row['maxGainDb'], gain)
            self.assertEqual(row['sensorBinning'], sensor)
            self.assertEqual(row['bitDepths'], list(timings))
            for depth, (gap, rate) in timings.items():
                self.assertEqual(row['timingByDepth'][depth], {
                    'minInterframeUs': gap,
                    'maxFrameRateHz': rate,
                })

        sync, = library['profiles']
        self.assertEqual(sync['name'], 'OpenSync')
        self.assertEqual(sync['adapter'], 'opensync')
        self.assertEqual(
            [sync[key] for key in ('outputChannels', 'triggerChannels', 'gateChannels')],
            [8, 1, 1],
        )
        self.assertEqual(library['laserProfiles'], [])

        workspace = self.create()
        detected = workspace['opensync']['cameraDevices']
        profiles = {row['name']: row['id'] for row in cameras}
        self.assertEqual(
            [row['defaultProfileId'] for row in detected],
            [profiles['acA2500-60um'], profiles['a2A1920-160umBAS'], None],
        )
        self.assertEqual(workspace['project']['cameras'], [])
        self.assertEqual(workspace['opensync']['laserProfiles'], [])

    def test_demo_illumination_belongs_to_the_sample_project(self):
        app = create_app(self.base / 'demo', demo=True)
        client = app.test_client()
        sample = self.ok(client.get('/api/projects/jet-experiment'))
        self.assertEqual(sample['assignedLaser']['name'], 'Simulated flashlamp')
        self.assertEqual(self.ok(client.get('/api/profiles'))['laserProfiles'], [])

        fresh = self.ok(client.post('/api/projects', json={'name': 'New demo'}))
        self.assertIsNone(fresh['assignedLaser'])
        self.assertEqual(fresh['opensync']['laserProfiles'], [])

    def test_empty_host_named_folders_real_tree_notes_and_retry(self):
        self.assertEqual(self.ok(self.client.get("/api/projects"))["projects"], [])
        root = self.base / "projects"
        (root / "Lab 2").mkdir()
        self.assertEqual(self.ok(self.client.get("/api/folders"))["folders"], ["Lab 2"])
        data = {"name": "Jet run", "parent": "Lab 2", "imageLayout": "Per camera", "notes": "plate A",
                "creationId": "c4a18cbf-b649-41aa-9dce-c571bb0b18e2"}
        workspace = self.create(**data)
        project = workspace["project"]
        self.assertEqual((project["cameras"], project["synchronizer"]["registrations"]), ([], []))
        self.assertEqual(workspace["opensync"]["cameraDevices"], [])
        self.assertEqual(Path(workspace["projectPath"]), root / "Lab 2" / "Jet run")
        self.assertFalse((Path(workspace["projectPath"]) / "opensync.json").exists())
        url = "/api/projects/" + project["id"]
        self.assertEqual(self.application().post("/api/projects", json=data).status_code, 200)
        self.assertEqual(self.application().post("/api/projects", json={**data, "parent": ""}).status_code, 409)
        self.assertEqual(self.client.post("/api/projects", json={"name": "Jet run", "parent": "Lab 2"}).status_code, 409)
        self.assertEqual(self.client.post("/api/projects", json={"name": "New", "parent": "../elsewhere"}).status_code, 422)
        self.assertEqual(self.client.put(url + "/settings", json={"revision": 1, "settings": {"imageLayout": "Single folder"}}).status_code, 422)
        updated = self.ok(self.client.put(url + "/settings", json={"revision": 1, "settings": {"operator": "J", "notes": "plate B"}}))
        self.assertEqual(self.ok(self.application().get(url))["project"], updated["project"])
        folder = Path(workspace["projectPath"]) / "images"
        (folder / "cam0").mkdir()
        (folder / "cam0" / "sample.tiff").write_bytes(b"image from disk")
        self.assertEqual(self.ok(self.client.get(url + "/files?path=images"))["entries"], [{"name": "cam0", "directory": True}])
        with self.client.get(url + "/file?path=images/cam0/sample.tiff") as response:
            self.assertEqual(response.data, b"image from disk")
        self.assertEqual(self.client.get(url + "/file?path=images/../project.json").status_code, 422)

    def test_global_profile_crud_conflicts_and_validation_across_capture_roots(self):
        other = self.application("another-root")
        url = "/api/profiles/laserProfiles/laser-new"
        initial = self.ok(self.client.get("/api/profiles"))
        record = {"name": "Bench diode", "kind": "diode", "minSeparationUs": 2.5, "maxSeparationUs": 12}
        saved = self.profile("laserProfiles", "laser-new", record)
        self.assertEqual(self.ok(other.get("/api/profiles")), saved)
        stale = other.put(url, json={"revision": initial["revision"], "profile": {**record, "name": "collision"}})
        self.assertEqual(stale.status_code, 409)
        rejected = other.put(url, json={"revision": saved["revision"], "profile": {**record, "maxSeparationUs": 1}})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(self.ok(other.get("/api/profiles")), saved)
        changed = self.profile("laserProfiles", "laser-new", {**record, "name": "Renamed diode"})
        workspace = self.create()
        self.assertIn("Renamed diode", [p["name"] for p in workspace["opensync"]["laserProfiles"]])
        self.ok(other.delete(url, json={"revision": changed["revision"]}))
        self.assertNotIn("laser-new", [p["id"] for p in self.ok(self.client.get("/api/profiles"))["laserProfiles"]])
        self.assertTrue((self.base / "profiles/profiles-manifest.json").is_file())

    def test_assign_refresh_disconnect_restart_and_unregister(self):
        camera = {"id": "gentl:Basler:ABC", "connected": True, "serial": "ABC", "model": "ace-test",
                  "name": "Basler ace-test", "connection": "USB3", "port": "USB3"}
        sync = {"id": "opensync:XYZ", "connected": True, "serial": "XYZ", "name": "OpenSync", "port": "COM42"}
        self.detected.update(cameraDevices=[camera], devices=[sync])
        self.profile("cameraProfiles", "camera-test", {"name": "ace-test", "adapter": "GenICam", "minExposureUs": 30})
        library = self.profile("profiles", "sync-test", {"name": "Bench", "adapter": "OpenSync", "outputChannels": 2,
                                                         "triggerChannels": 0, "gateChannels": 1})
        workspace = self.create()
        url = "/api/projects/" + workspace["project"]["id"]
        self.assertEqual(workspace["opensync"]["cameraDevices"][0]["defaultProfileId"], "camera-test")
        cameras = [{"deviceId": camera["id"], "profileId": "camera-test", "slot": "cam0"}]
        self.ok(self.client.put(url + "/cameras", json={"revision": 1, "cameras": cameras, "profileRevision": library["revision"]}))
        assignment = {"deviceId": sync["id"], "profileId": "sync-test", "laserProfileId": None,
                      "outputs": ["camera-0", "unassigned"], "trigger": [], "gate": "disabled",
                      "registrations": [{"deviceId": sync["id"], "profileId": "sync-test"}]}
        self.ok(self.client.put(url + "/synchronizer", json={"revision": 2, "synchronizer": assignment}))
        self.detected["devices"][0]["port"] = "COM18"
        changed = self.ok(self.client.get(url + "/devices"))
        self.assertEqual(changed["opensync"]["devices"][0]["port"], "COM18")
        self.assertEqual(changed["project"]["synchronizer"], assignment)
        self.ok(self.client.delete("/api/profiles/cameraProfiles/camera-test", json={"revision": library["revision"]}))
        self.detected.update(devices=[], cameraDevices=[])
        offline = self.ok(self.application().get(url))
        self.assertEqual(offline["project"]["cameras"], cameras)
        self.assertFalse(offline["opensync"]["devices"][0]["connected"])
        self.assertFalse(offline["opensync"]["cameraDevices"][0]["connected"])
        self.assertIn("camera-test", [p["id"] for p in offline["opensync"]["cameraProfiles"]])
        self.assertNotIn("camera-test", [p["id"] for p in self.create("Second")["opensync"]["cameraProfiles"]])
        self.ok(self.client.put(url + "/cameras", json={"revision": 3, "cameras": []}))
        final = self.ok(self.client.put(url + "/synchronizer", json={"revision": 4, "synchronizer": {"deviceId": None, "registrations": []}}))
        self.assertEqual((final["opensync"]["devices"], final["opensync"]["cameraDevices"]), ([], []))
        self.assertFalse((Path(workspace["projectPath"]) / "opensync.json").exists())

    def test_eight_camera_slots_with_more_discovered_devices(self):
        self.detected['cameraDevices'] = [
            {
                'id': f'gentl:Basler:A{index}',
                'name': 'Basler ace-test',
                'model': 'ace-test',
                'serial': f'A{index}',
                'connection': 'USB3',
                'port': 'USB3',
                'connected': True,
            }
            for index in range(9)
        ]
        workspace = self.create()
        project = workspace['project']
        url = '/api/projects/' + project['id']
        path = Path(workspace['projectPath']) / 'project.json'
        discovered = workspace['opensync']['cameraDevices']
        self.assertEqual(len(discovered), 9)

        cameras = [
            {
                'deviceId': device['id'],
                'profileId': 'camera-a2a1920-160umbas',
                'slot': f'cam{index}',
            }
            for index, device in enumerate(discovered[:8])
        ]
        response = self.client.put(
            url + '/cameras',
            json={
                'revision': project['revision'],
                'cameras': cameras,
            },
        )
        saved = self.ok(response)
        original = path.read_bytes()
        self.assertEqual(saved['project']['cameras'], cameras)
        reopened = self.ok(self.application().get(url))
        self.assertEqual(reopened['project']['cameras'], cameras)

        ninth = {
            'deviceId': discovered[8]['id'],
            'profileId': 'camera-a2a1920-160umbas',
            'slot': 'cam0',
        }
        invalid = [
            ([{**cameras[0], 'slot': 'cam8'}], 'cam0 through cam7'),
            ([*cameras, ninth], 'up to eight'),
            ([cameras[0], {**cameras[1], 'slot': 'cam0'}], 'at most once'),
        ]
        for assignments, message in invalid:
            with self.subTest(assignments=assignments):
                response = self.client.put(
                    url + '/cameras',
                    json={
                        'revision': saved['project']['revision'],
                        'cameras': assignments,
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn(message, response.get_json()['error'])
                self.assertEqual(path.read_bytes(), original)

    def test_editing_a_returned_workspace_cannot_change_another_projects_routing_choices(self):
        store = ProjectStore(self.base / "projects", ProfileLibrary(self.base / "profiles"), self.inventory)
        first, _ = store.create({"name": "First"})
        second, _ = store.create({"name": "Second"})
        first["opensync"]["outputFunctions"].clear()
        self.assertTrue(store.load(second["project"]["id"])["opensync"]["outputFunctions"])

    def test_existing_v2_project_retains_its_legacy_routing_catalog(self):
        workspace = self.create()
        url = "/api/projects/" + workspace["project"]["id"]
        catalog = workspace["opensync"]
        catalog["outputFunctions"].append({"id": "bench-out", "name": "Bench output"})
        legacy = Path(workspace["projectPath"]) / "opensync.json"
        contents = json.dumps(catalog).encode("utf-8")
        legacy.write_bytes(contents)

        device = {"id": "sync-A", "name": "Bench timer", "port": "COM5", "connected": True}
        self.detected["devices"] = [device]
        assignment = {"deviceId": device["id"], "profileId": "sync-standard", "laserProfileId": None,
                      "outputs": ["bench-out"] * 8, "trigger": "disabled", "gate": "disabled",
                      "registrations": [{"deviceId": device["id"], "profileId": "sync-standard"}]}
        self.ok(self.client.put(url + "/synchronizer", json={"revision": 1, "synchronizer": assignment}))
        self.assertEqual(self.ok(self.application().get(url))["project"]["synchronizer"], assignment)
        self.assertEqual(legacy.read_bytes(), contents)

    def test_legacy_camera_matches_a_single_physical_serial(self):
        create_app(self.base / "legacy", profile_root=self.base / "profiles", demo=True)
        live = create_app(self.base / "legacy", profile_root=self.base / "profiles", inventory=self.inventory).test_client()
        camera = {"id": "gentl:Basler:40192001", "serial": "40192001", "model": "a2A1920-160umBAS",
                  "name": "Basler a2A1920-160umBAS", "connection": "USB3", "port": "USB", "connected": True}
        self.detected["cameraDevices"] = [camera]
        url = "/api/projects/jet-experiment"
        first = self.ok(live.get(url))
        rows = first["opensync"]["cameraDevices"]
        self.assertEqual([(r["id"], r["connected"]) for r in rows], [("camera-device-01", True)])
        assignments = first["project"]["cameras"] + [{"deviceId": camera["id"], "slot": "cam1", "profileId": "camera-a2a1920-160umbas"}]
        self.assertEqual(live.put(url + "/cameras", json={"revision": 1, "cameras": assignments}).status_code, 422)
        self.detected["cameraDevices"].append({**camera, "id": "gentl:Other:40192001"})
        self.assertEqual(live.put(url + "/cameras", json={"revision": 1, "cameras": assignments}).status_code, 422)

    def test_manufacturer_qualifies_serial_across_legacy_and_native_assignments(self):
        create_app(self.base / "legacy", profile_root=self.base / "profiles", demo=True)
        legacy = create_app(self.base / "legacy", profile_root=self.base / "profiles", inventory=self.inventory).test_client()
        other = {"id": "gentl:Other:40192001", "vendor": "Other", "serial": "40192001", "model": "Camera",
                 "name": "Other Camera", "connection": "USB3", "port": "USB", "connected": True}
        self.detected["cameraDevices"] = [other]
        rows = self.ok(legacy.get("/api/projects/jet-experiment"))["opensync"]["cameraDevices"]
        self.assertEqual({row["id"]: row["connected"] for row in rows}, {other["id"]: True, "camera-device-01": False})
        basler = {**other, "id": "gentl:Basler:40192001", "vendor": "Basler", "name": "Basler Camera"}
        self.detected["cameraDevices"].append(basler)
        url = "/api/projects/" + self.create()["project"]["id"]
        cameras = [{"deviceId": row["id"], "slot": f"cam{i}", "profileId": "camera-a2a1920-160umbas"}
                   for i, row in enumerate([other, basler])]
        self.assertEqual(self.ok(self.client.put(url + "/cameras", json={"revision": 1, "cameras": cameras}))["project"]["cameras"], cameras)

    def test_new_camera_prefers_shared_replacement_for_archived_model_profile(self):
        camera = {"id": "cam-A", "name": "Bench", "model": "Bench", "serial": "A", "connection": "USB3",
                  "port": "USB3", "connected": True}
        self.detected["cameraDevices"] = [camera]
        profile = {"name": "Bench", "adapter": "GenICam", "minExposureUs": 10}
        old = self.profile("cameraProfiles", "camera-old", profile)
        url = "/api/projects/" + self.create()["project"]["id"]
        assignment = {"deviceId": "cam-A", "slot": "cam0", "profileId": "camera-old"}
        self.ok(self.client.put(url + "/cameras", json={"revision": 1, "cameras": [assignment]}))
        self.ok(self.client.delete("/api/profiles/cameraProfiles/camera-old", json={"revision": old["revision"]}))
        replacement = {
            **profile,
            'minExposureUs': 500,
            'defaultExposureUs': 500,
        }
        self.profile('cameraProfiles', 'camera-new', replacement)
        self.detected["cameraDevices"].append({**camera, "id": "cam-B", "serial": "B"})
        workspace = self.ok(self.client.get(url + "/devices"))
        self.assertEqual(workspace["opensync"]["cameraDevices"][1]["defaultProfileId"], "camera-new")
        self.assertEqual(workspace["project"]["cameras"][0]["profileId"], "camera-old")
        invalid = [assignment, {**assignment, "deviceId": "cam-B", "slot": "cam1"}]
        self.assertEqual(self.client.put(url + "/cameras", json={"revision": 2, "cameras": invalid}).status_code, 422)

    def test_unplug_between_refresh_and_first_assignment(self):
        device = {"id": "gentl:Basler:A1", "name": "Basler", "model": "ace", "serial": "A1",
                  "port": "USB", "connection": "USB3", "connected": True}
        host = DeviceInventory(self.base / "capture.lock")
        with patch("opencapture.adapters.opensync.scan_opensync", return_value=([], [])), patch("opencapture.adapters.discovery.scan_genicam") as scan:
            scan.return_value = ([device], [])
            client = create_app(self.base / "hotplug", profile_root=self.base / "profiles", inventory=host).test_client()
            workspace = self.ok(client.post("/api/projects", json={"name": "Hotplug"}))
            url = "/api/projects/" + workspace["project"]["id"]
            self.assertEqual(len(self.ok(client.get(url + "/devices"))["opensync"]["cameraDevices"]), 1)
            scan.return_value = ([], [])
            cameras = [{"deviceId": device["id"], "profileId": "camera-a2a1920-160umbas", "slot": "cam0"}]
            self.assertEqual(client.put(url + "/cameras", json={"revision": 1, "cameras": cameras}).status_code, 409)
            self.assertEqual(self.ok(client.get(url))["project"]["cameras"], [])

    def test_profile_revision_checked_after_new_device_scan(self):
        profile = self.profile("cameraProfiles", "profile-race", {"name": "Concurrent", "adapter": "GenICam"})
        self.detected["cameraDevices"] = [{"id": "cam-A", "name": "Concurrent", "model": "Concurrent", "serial": "A",
                                           "connection": "USB3", "port": "USB3", "connected": True}]
        url = "/api/projects/" + self.create()["project"]["id"]
        def scan(refresh=False):
            if refresh:
                self.ok(self.client.delete("/api/profiles/cameraProfiles/profile-race", json={"revision": profile["revision"]}))
            return copy.deepcopy(self.detected)
        self.inventory.snapshot.side_effect = scan
        payload = {"revision": 1, "profileRevision": profile["revision"],
                   "cameras": [{"deviceId": "cam-A", "profileId": "profile-race", "slot": "cam0"}]}
        self.assertEqual(self.client.put(url + "/cameras", json=payload).status_code, 409)
        state = self.ok(self.client.get(url))["project"]
        self.assertEqual((state["cameras"], state["revision"]), ([], 1))

    def test_opensync_pwa_filter_identity_and_transport(self):
        def info(com, vid, pid):
            return SimpleNamespace(device=com, vid=vid, pid=pid, serial_number=None)
        ports = [info("keyboard", 123, 123), info("COM2", 0x2E8A, 0x000A), info("COM5", 0x2E8A, 0x000A)]
        from unittest.mock import MagicMock
        handles = [MagicMock(), MagicMock()]
        for handle, reply in zip(handles, [b'Other,Board,001,F1;0,"No error"\r\n', b'OpenPIV,OpenSync,XYZ,F2;+0,"No error"\r\n']):
            handle.__enter__.return_value = handle
            handle.read.side_effect = BytesIO(reply).read
        with patch("serial.tools.list_ports.comports", return_value=ports), patch("opencapture.adapters.opensync.Serial", side_effect=handles) as open_port:
            rows, issues = scan_opensync()
        self.assertEqual(issues, [])
        self.assertEqual([(x["id"], x["port"], x["firmware"]) for x in rows], [("opensync:XYZ", "COM5", "F2")])
        self.assertEqual([call.args[0] for call in open_port.call_args_list], ["COM2", "COM5"])
        for handle in handles:
            handle.write.assert_called_once_with(b"*IDN?;:SYST:ERR?\r\n")
            handle.__exit__.assert_called_once()

    def test_gentl_enumerates_metadata_and_closes_handles(self):
        cti = self.base / "ProducerU3V.cti"
        cti.touch()
        producer = Mock()
        system = producer.create_system.return_value
        info = Mock(display_name="USB port 3")
        broken = Mock()
        broken.create_interface.side_effect = RuntimeError("Interface unplugged")
        system.interface_info_list = [broken, info]
        interface = info.create_interface.return_value
        class Unplugged:
            @property
            def serial_number(self):
                raise RuntimeError("Camera unplugged")
        interface.device_info_list = [Unplugged(), SimpleNamespace(serial_number="A1", vendor="Basler", model="ace", tl_type="U3V")]
        with (
            patch('opencapture.adapters.discovery.basler_producers', return_value=[cti]),
            patch(
                'genicam.gentl.GenTLProducer.create_producer',
                return_value=producer,
            ),
            patch.dict('sys.modules', {'pypylon.pylon': Mock()}),
        ):
            found, issues = scan_genicam()
        self.assertEqual(len(issues), 2)
        self.assertIn("Interface unplugged", issues[0])
        self.assertIn("Camera unplugged", issues[1])
        self.assertEqual((found[0]["id"], found[0]["connection"]), ("gentl:Basler:A1", "USB3"))
        interface.close.assert_called_once()
        system.close.assert_called_once()
        producer.close.assert_called_once()

    def test_basler_discovery_reports_capture_runtime_errors(self):
        def camera(vendor, serial):
            return SimpleNamespace(
                vendor=vendor,
                serial_number=serial,
                model='test camera',
                tl_type='U3V',
            )

        cti = self.base / 'ProducerU3V.cti'
        cti.touch()
        info = Mock(display_name='USB')
        interface = info.create_interface.return_value
        producer = Mock()
        producer.create_system.return_value.interface_info_list = [info]

        basler = camera('Basler', 'A1')
        second = camera('BASLER AG', 'A2')
        other = camera('XIMEA', 'X1')
        missing = ModuleNotFoundError(name='pypylon')
        extension = ModuleNotFoundError(
            "No module named 'pypylon._pylon'",
            name='pypylon._pylon',
        )
        dll = ImportError('DLL load failed while importing _pylon')
        loader = OSError('The specified module could not be found')
        runtime = RuntimeError('pylon runtime initialization failed')

        cases = (
            ([basler, second, other], missing, 'Install pypylon', 1),
            ([second], dll, str(dll), 1),
            ([basler], loader, str(loader), 1),
            ([basler], runtime, str(runtime), 1),
            ([basler], extension, str(extension), 1),
            ([basler], None, None, 1),
            ([other], missing, None, 0),
            ([], missing, None, 0),
        )
        for cameras, error, warning, imports in cases:
            interface.device_info_list = cameras
            with (
                self.subTest(cameras=cameras, error=error),
                patch(
                    'genicam.gentl.GenTLProducer.create_producer',
                    return_value=producer,
                ),
                patch(
                    'opencapture.adapters.discovery.import_module',
                    side_effect=error,
                ) as load_runtime,
            ):
                found, issues = scan_genicam([cti])
                self.assertEqual(
                    [row['serial'] for row in found],
                    [camera.serial_number for camera in cameras],
                )
                self.assertEqual(load_runtime.call_count, imports)

                if warning:
                    self.assertEqual(len(issues), 1)
                    self.assertIn(warning, issues[0])
                else:
                    self.assertEqual(issues, [])
