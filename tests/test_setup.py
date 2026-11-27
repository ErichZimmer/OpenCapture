import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from opencapture.app import create_app
from opencapture.discovery import scan_genicam, scan_opensync


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.detected = {"devices": [], "cameraDevices": [], "issues": []}
        self.inventory = Mock()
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
        self.assertTrue((self.base / "profiles/catalog.json").is_file())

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

    def test_opensync_pwa_filter_identity_and_transport(self):
        def info(com, vid, pid):
            return SimpleNamespace(device=com, vid=vid, pid=pid, serial_number=None)
        ports = [info("keyboard", 123, 123), info("COM2", 0x2E8A, 0x000A), info("COM5", 0x2E8A, 0x000A)]
        from unittest.mock import MagicMock
        handles = [MagicMock(), MagicMock()]
        for handle, reply in zip(handles, [b'Other,Board,001,F1;0,"No error"\r\n', b'OpenPIV,OpenSync,XYZ,F2;+0,"No error"\r\n']):
            handle.__enter__.return_value = handle
            handle.readline.return_value = reply
        with patch("serial.tools.list_ports.comports", return_value=ports), patch("serial.Serial", side_effect=handles) as open_port:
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
        system.interface_info_list = [info]
        interface = info.create_interface.return_value
        interface.device_info_list = [SimpleNamespace(serial_number="A1", vendor="Basler", model="ace", tl_type="U3V")]
        with patch("opencapture.discovery.basler_producers", return_value=[cti]), patch("genicam.gentl.GenTLProducer.create_producer", return_value=producer):
            found, issues = scan_genicam()
        self.assertEqual(issues, [])
        self.assertEqual((found[0]["id"], found[0]["connection"]), ("gentl:Basler:A1", "USB3"))
        interface.close.assert_called_once()
        system.close.assert_called_once()
        producer.close.assert_called_once()
