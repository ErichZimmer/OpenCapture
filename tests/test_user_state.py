import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from opencapture.adapter_registry import AdapterRegistry
from opencapture.app import create_app
from opencapture.discovery import DeviceInventory
from opencapture.profile_library import ProfileLibrary
from opencapture.store import MAX_RECORD_BYTES, read_record, write_record
from opencapture.user_state import STARTER, UserState
from opencapture.validation import ProjectError


class UserStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".opencapture"

    def file_for(self, entry):
        path = self.root / entry["file"]
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
        return path

    def test_fresh_state_matches_the_copyable_starter(self):
        state = UserState(self.root)
        manifest = state.manifest()
        self.assertEqual(manifest, read_record(STARTER / "manifest.json"))
        for kind, profiles in manifest["profiles"].items():
            for identifier, entry in profiles.items():
                profile = read_record(self.file_for(entry))
                self.assertEqual((profile["type"], profile["id"]), (kind, identifier))
        for entry in manifest["adapters"].values():
            self.assertEqual(self.file_for(entry).read_bytes(), (STARTER / entry["file"]).read_bytes())
        self.assertFalse((self.root / "profiles" / "catalog.json").exists())

    def test_migration_preserves_old_library_and_leaves_projects_in_place(self):
        self.root.mkdir()
        profile_dir = self.root / "profiles"
        profile_dir.mkdir()
        project_dir = self.root / "projects"
        project_dir.mkdir()
        project = project_dir / "existing.json"
        project.write_bytes(b"existing project data")
        legacy = profile_dir / "catalog.json"
        old = {
            "revision": 9,
            "cameraProfiles": [{"id": "camera-1", "name": "Custom camera", "adapter": "GenICam", "minExposureUs": 10}],
            "profiles": [],
            "laserProfiles": [],
        }
        write_record(legacy, old)
        previous = legacy.read_bytes()
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        self.assertEqual(library.read(), old)
        self.assertEqual(legacy.read_bytes(), previous)
        self.assertEqual(project.read_bytes(), b"existing project data")
        self.assertEqual(set(state.manifest()["adapters"]), {"genicam", "opensync"})
        self.assertEqual(ProfileLibrary(state=UserState(self.root)).read(), old)

    def test_project_root_can_be_the_state_directory(self):
        state = UserState(self.root)
        inventory = Mock()
        inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
        app = create_app(self.root, profile_root=self.root / "profiles", user_state=state, inventory=inventory)
        client = app.test_client()
        created = client.post("/api/projects", json={"name": "Shared capture root"})
        self.assertEqual(created.status_code, 201, created.json)
        reopened = client.get("/api/projects/" + created.json["project"]["id"])
        self.assertEqual(reopened.json["project"], created.json["project"])

    def test_legacy_catalog_can_expand_past_the_project_record_limit(self):
        self.root.mkdir()
        legacy = {
            "revision": 4801,
            "cameraProfiles": [],
            "laserProfiles": [],
            "profiles": [
                {"id": f"s{index:04}", "name": f"Sync {index:04}", "adapter": "OpenSync",
                 "outputChannels": 1, "triggerChannels": 0, "gateChannels": 0}
                for index in range(4800)
            ],
        }
        write_record(self.root / "catalog.json", legacy)
        # Individual record writes are covered by the migration test above.
        with patch("opencapture.user_state.write_bytes") as stage_record:
            state = UserState(self.root, profiles_only=True)
        self.assertEqual(stage_record.call_count, 4800)
        self.assertGreater((self.root / "profiles-manifest.json").stat().st_size, MAX_RECORD_BYTES)
        self.assertEqual(len(state.manifest()["profiles"]["synchronizer"]), 4800)

    def test_profile_change_and_delete_move_the_manifest_and_hash_together(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        original = self.file_for(manifest["profiles"]["laser"]["laser-openlds"])
        change = {"revision": 1, "profile": {"name": "Lab diode", "kind": "diode", "minFrequencyHz": 3}}
        unchanged = (self.root / "manifest.json").read_bytes()
        with patch("opencapture.user_state.write_record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                library.change("laserProfiles", "laser-openlds", change)
        self.assertEqual((self.root / "manifest.json").read_bytes(), unchanged)
        self.assertEqual(len(list((self.root / "profiles").glob("*.json"))), 7)
        self.assertTrue(original.exists())

        saved = library.change("laserProfiles", "laser-openlds", change)
        new_manifest = state.manifest()
        updated = self.file_for(new_manifest["profiles"]["laser"]["laser-openlds"])
        self.assertEqual(read_record(updated)["name"], "Lab diode")
        self.assertEqual(new_manifest["profileRevision"], 2)
        self.assertEqual(new_manifest["adapters"], manifest["adapters"])
        self.assertFalse(original.exists())
        self.assertEqual(saved, ProfileLibrary(state=UserState(self.root)).read())

        library.change("laserProfiles", "laser-openlds", {"revision": 2}, delete=True)
        self.assertNotIn("laser-openlds", state.manifest()["profiles"]["laser"])
        self.assertFalse(updated.exists())

    def test_profile_integrity_and_manifest_path_are_checked(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        entry = manifest["profiles"]["laser"]["laser-openlds"]
        profile = self.file_for(entry)
        profile.write_bytes(profile.read_bytes() + b"\n")
        with self.assertRaisesRegex(ProjectError, "SHA-256 mismatch"):
            library.read()
        entry["file"] = "profiles/../../outside.json"
        write_record(self.root / "manifest.json", manifest)
        with self.assertRaisesRegex(ProjectError, "Invalid or duplicate file entry"):
            library.read()

    def test_adapter_install_updates_discovery_and_rejects_tampered_source(self):
        state = UserState(self.root)
        registry = AdapterRegistry(state)
        source = self.home / "bench_opensync.py"
        source.write_text(
            'from __future__ import annotations\n'
            'from dataclasses import dataclass\n'
            'from opencapture.opensync_adapter import OpenSyncAdapter as synchronizer_adapter\n'
            '@dataclass\nclass Device:\n    name: str = "Bench"\n'
            'def scan():\n    return [{"id": "opensync:bench", "name": Device().name}], []\n',
            encoding="utf-8",
        )
        active = registry.install("opensync", source)
        manifest = state.manifest()
        self.assertEqual(manifest["adapters"]["opensync"], active)
        self.assertEqual(manifest["profileRevision"], 1)
        installed = self.file_for(active)
        source.write_text("def", encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "Cannot compile"):
            registry.install("opensync", source)
        source.write_text("# Python file without adapter exports\n", encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "missing callable scan"):
            registry.install("opensync", source)
        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(installed, self.file_for(active))

        legacy = {"revision": 7, "cameraProfiles": [], "profiles": [], "laserProfiles": []}
        write_record(self.root / "catalog.json", legacy)
        with patch.object(Path, "home", return_value=self.home):
            app = create_app(self.root / "projects", profile_root=self.root, capture_lock=self.home / "capture.lock")
        client = app.test_client()
        self.assertEqual(client.get("/api/profiles").get_json(), legacy)
        self.assertEqual(state.manifest(), manifest)
        with patch("opencapture.discovery.scan_genicam", return_value=([], [])):
            inventory = client.get("/api/adapters?refresh=1").get_json()
            self.assertEqual([item["id"] for item in inventory["devices"]], ["opensync:bench"])

            installed.write_text('raise RuntimeError("unexpected adapter execution")\n', encoding="utf-8")
            inventory = client.get("/api/adapters?refresh=1").get_json()
            self.assertEqual(inventory["devices"], [])
            self.assertTrue(any("SHA-256 mismatch" in issue for issue in inventory["issues"]))
            self.assertFalse(any("unexpected adapter execution" in issue for issue in inventory["issues"]))

    def test_producers_are_reported_if_genicam_enumeration_fails(self):
        state = UserState(self.root)
        inventory = DeviceInventory(self.home / "capture.lock", AdapterRegistry(state))
        producer = self.home / "ProducerU3V.cti"
        with (
            patch("opencapture.discovery.scan_opensync", return_value=([], [])),
            patch("opencapture.discovery.scan_genicam", side_effect=RuntimeError("GenTL unavailable")),
            patch("opencapture.discovery.basler_producers", return_value=[producer]),
        ):
            result = inventory.snapshot()
        self.assertEqual(result["producers"], [str(producer)])
        self.assertEqual(result["issues"], ["GenICam: GenTL unavailable"])
