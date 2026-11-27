import errno
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from opencapture.adapter_registry import AdapterRegistry
from opencapture.app import create_app
from opencapture.discovery import DeviceInventory
from opencapture.profile_library import ProfileLibrary
from opencapture.store import MAX_RECORD_BYTES, ProjectStore, read_record, write_record
from opencapture.user_state import STARTER, UserState
from opencapture.validation import ProjectError


class UserStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".opencapture"

    def file_for(self, manifest, file):
        path = self.root / file
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), manifest["files"][file])
        return path

    def test_fresh_state_matches_the_copyable_starter(self):
        state = UserState(self.root)
        manifest = state.manifest()
        self.assertEqual(manifest, read_record(STARTER / "manifest.json"))
        for kind, profiles in manifest["profiles"].items():
            for identifier, file in profiles.items():
                profile = read_record(self.file_for(manifest, file))
                self.assertEqual((profile["type"], profile["id"]), (kind, identifier))
        for file in manifest["adapters"].values():
            self.assertEqual(self.file_for(manifest, file).read_bytes(), (STARTER / file).read_bytes())
        self.assertEqual(state.verify(), 9)
        self.assertNotIn("manifest.json", manifest["files"])
        self.assertFalse((self.root / "profiles" / "catalog.json").exists())

    def test_migration_preserves_profiles_and_moves_old_project_data_outside_app_state(self):
        self.root.mkdir()
        profile_dir = self.root / "profiles"
        profile_dir.mkdir()
        project_dir = self.root / "projects"
        project_dir.mkdir()
        project = project_dir / "existing.json"
        project.write_bytes(b"existing project data")
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "previous.log").write_bytes(b"old app log")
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
        self.assertFalse(project_dir.exists())
        self.assertEqual((self.home / "OpenCapture Projects" / project.name).read_bytes(), b"existing project data")
        manifest = state.manifest()
        self.assertEqual(set(manifest["adapters"]), {"genicam", "opensync"})
        self.assertEqual(self.file_for(manifest, "logs/previous.log").read_bytes(), b"old app log")
        self.assertNotIn("projects/existing.json", manifest["files"])
        self.assertEqual(state.verify(), len(manifest["files"]))
        self.assertEqual(ProfileLibrary(state=UserState(self.root)).read(), old)

    def test_projects_cannot_use_the_app_data_directory(self):
        state = UserState(self.root)
        inventory = Mock()
        inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
        with self.assertRaisesRegex(ProjectError, "outside the OpenCapture app-data folder"):
            create_app(self.root, profile_root=self.root / "profiles", user_state=state, inventory=inventory)
        app = create_app(self.home / "projects", profile_root=self.root / "profiles", user_state=state, inventory=inventory)
        client = app.test_client()
        self.assertEqual(client.post("/api/projects", json={"name": "Private", "parent": str(self.root)}).status_code, 403)
        self.assertEqual(client.post("/api/projects/open", json={"path": str(self.root / "profiles")}).status_code, 403)
        self.assertEqual(state.verify(), 9)

    def test_relocated_default_root_reopens_registered_projects(self):
        previous = self.root / "projects"
        inventory = Mock()
        inventory.snapshot.return_value = {"devices": [], "cameraDevices": [], "issues": []}
        prior = ProjectStore(previous, ProfileLibrary(self.home / "old-profiles"), inventory)
        workspace, _ = prior.create({"name": "Legacy capture"})
        identifier = workspace["project"]["id"]
        previous_project = Path(workspace["projectPath"])
        contents = (previous_project / "project.json").read_bytes()
        write_record(previous / ".project-locations.json", {identifier: str(previous_project)})
        outside = self.home / "alternate-captures"
        outside.mkdir()
        write_record(outside / ".project-locations.json", {identifier: str(previous_project)})
        with patch.object(Path, "home", return_value=self.home):
            create_app(demo=True)
        self.assertFalse((self.home / "OpenCapture Projects").exists())
        state = UserState(self.root)
        relocated = self.home / "OpenCapture Projects" / previous_project.name
        for root in (self.home / "OpenCapture Projects", outside):
            app = create_app(root, user_state=state, profile_root=self.root / "profiles", inventory=inventory)
            reopened = app.test_client().get(f"/api/projects/{identifier}").get_json()
            self.assertEqual(Path(reopened["projectPath"]), relocated)
        self.assertEqual((relocated / "project.json").read_bytes(), contents)

    def test_unexpected_project_location_is_detected_before_state_is_sealed(self):
        project = self.root / ".archived" / "run" / "project.json"
        project.parent.mkdir(parents=True)
        project.write_bytes(b"legacy project record")
        with self.assertRaisesRegex(ProjectError, "outside the OpenCapture app-data folder before upgrading"):
            UserState(self.root)
        self.assertEqual(project.read_bytes(), b"legacy project record")
        self.assertFalse((self.root / "manifest.json").exists())

    def test_internal_legacy_profile_override_migrates_into_the_full_state(self):
        self.root.mkdir()
        legacy = {"revision": 7, "cameraProfiles": [], "profiles": [], "laserProfiles": []}
        write_record(self.root / "catalog.json", legacy)
        with patch.object(Path, "home", return_value=self.home):
            app = create_app(self.home / "projects", profile_root=self.root, inventory=Mock())
        self.assertEqual(app.test_client().get("/api/profiles").get_json(), legacy)
        manifest = UserState(self.root).manifest()
        self.file_for(manifest, "catalog.json")
        self.assertFalse((self.root / "profiles-manifest.json").exists())

    def test_missing_internal_override_cannot_select_the_default_legacy_catalog(self):
        profiles = self.root / "profiles"
        profiles.mkdir(parents=True)
        legacy = {"revision": 7, "cameraProfiles": [], "profiles": [], "laserProfiles": []}
        write_record(profiles / "catalog.json", legacy)
        with self.assertRaisesRegex(ProjectError, "separate profile library outside"):
            UserState(self.root, legacy_profiles=self.root / "another-library")
        self.assertFalse((self.root / "manifest.json").exists())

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
        with (patch("opencapture.user_state.write_bytes") as stage_record,
              patch("opencapture.user_state.file_digest", return_value="0" * 64)):
            state = UserState(self.root, profiles_only=True)
        self.assertEqual(stage_record.call_count, 4800)
        self.assertGreater((self.root / "profiles-manifest.json").stat().st_size, MAX_RECORD_BYTES)
        self.assertEqual(len(state.manifest()["profiles"]["synchronizer"]), 4800)

    def test_profile_change_and_delete_move_the_manifest_and_hash_together(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        original = self.file_for(manifest, manifest["profiles"]["laser"]["laser-openlds"])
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
        updated = self.file_for(new_manifest, new_manifest["profiles"]["laser"]["laser-openlds"])
        self.assertEqual(read_record(updated)["name"], "Lab diode")
        self.assertEqual(new_manifest["profileRevision"], 2)
        self.assertEqual(new_manifest["adapters"], manifest["adapters"])
        self.assertFalse(original.exists())
        self.assertEqual(saved, ProfileLibrary(state=UserState(self.root)).read())

        library.change("laserProfiles", "laser-openlds", {"revision": 2}, delete=True)
        self.assertNotIn("laser-openlds", state.manifest()["profiles"]["laser"])
        self.assertNotIn(updated.relative_to(self.root).as_posix(), state.manifest()["files"])
        self.assertFalse(updated.exists())
        self.assertEqual(state.verify(), 8)

    def test_profile_integrity_and_manifest_path_are_checked(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        file = manifest["profiles"]["laser"]["laser-openlds"]
        profile = self.file_for(manifest, file)
        profile.write_bytes(profile.read_bytes() + b"\n")
        with self.assertRaisesRegex(ProjectError, "SHA-256 mismatch"):
            library.read()
        manifest["profiles"]["laser"]["laser-openlds"] = "profiles/../../outside.json"
        write_record(self.root / "manifest.json", manifest)
        with self.assertRaisesRegex(ProjectError, "Invalid or duplicate file entry"):
            library.read()

    def test_verify_detects_added_files_and_does_not_hash_itself(self):
        state = UserState(self.root)
        (self.root / "unindexed.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ProjectError, "Unindexed OpenCapture file: unindexed.json"):
            state.verify()
        manifest = state.manifest()
        manifest["files"]["manifest.json"] = "0" * 64
        write_record(self.root / "manifest.json", manifest)
        with self.assertRaisesRegex(ProjectError, "Invalid file entry"):
            state.verify()

    def test_verification_does_not_create_a_new_state_tree(self):
        with self.assertRaisesRegex(ProjectError, "missing manifest.json"):
            UserState(self.root, initialize=False).verify()
        self.assertFalse(self.root.exists())

    def test_interrupted_write_only_cleans_the_journaled_file(self):
        state = UserState(self.root)
        uncommitted = "profiles/camera-staged.json"
        uncommitted_contents = b"staged data"
        manifest = state.manifest()
        manifest["pending"] = {"file": uncommitted, "sha256": hashlib.sha256(uncommitted_contents).hexdigest()}
        write_record(self.root / "manifest.json", manifest)
        (self.root / uncommitted).write_bytes(uncommitted_contents)
        with self.assertRaisesRegex(ProjectError, "interrupted update"):
            state.verify()
        self.assertEqual(UserState(self.root).verify(), 9)
        self.assertFalse((self.root / uncommitted).exists())

    def test_staging_falls_back_when_the_parent_directory_is_not_writable(self):
        open_temporary = tempfile.NamedTemporaryFile

        def denied(*args, dir, **kwargs):
            if dir == self.root.parent:
                raise PermissionError(errno.EACCES, "parent directory denied file creation")
            return open_temporary(*args, dir=dir, **kwargs)

        interrupted = self.root / "profiles" / ".opencapture-temporary-4bmed1zt"
        interrupted.parent.mkdir(parents=True)
        interrupted.write_bytes(b"incomplete first-launch write")
        with patch("opencapture.store.tempfile.NamedTemporaryFile", side_effect=denied):
            state = UserState(self.root)
            self.assertFalse(interrupted.exists())
            interrupted.write_bytes(b"incomplete staged profile")
            restored = UserState(self.root)
        self.assertFalse(interrupted.exists())
        self.assertEqual(restored.verify(), state.verify())

    def test_staging_falls_back_when_the_rename_crosses_mounts(self):
        replace = os.replace

        def mounted(source, target):
            if Path(source).parent == self.root.parent:
                raise OSError(errno.EXDEV, "cross-device rename")
            return replace(source, target)

        with patch("opencapture.store.os.replace", side_effect=mounted):
            state = UserState(self.root)
            ProfileLibrary(state=state).change("laserProfiles", "laser-openlds", {"revision": 1}, delete=True)
        self.assertEqual(state.verify(), 8)

    def test_retired_profile_held_open_stays_indexed(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        old_file = manifest["profiles"]["laser"]["laser-openlds"]
        original_unlink = Path.unlink

        def busy_unlink(path, *args, **kwargs):
            if path == self.root / old_file:
                raise PermissionError("file still open")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", busy_unlink), self.assertLogs("opencapture.user_state", level="WARNING"):
            library.change("laserProfiles", "laser-openlds", {"revision": 1}, delete=True)
        updated = state.manifest()
        self.assertNotIn("laser-openlds", updated["profiles"]["laser"])
        self.assertTrue(self.file_for(updated, old_file).exists())
        self.assertEqual(UserState(self.root).verify(), 9)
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
        installed = self.file_for(manifest, active)
        original_source = installed.read_bytes()
        source.write_text("def", encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "Cannot compile"):
            registry.install("opensync", source)
        source.write_text("# Python file without adapter exports\n", encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "missing callable scan"):
            registry.install("opensync", source)
        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(installed, self.file_for(manifest, active))

        legacy = {"revision": 7, "cameraProfiles": [], "profiles": [], "laserProfiles": []}
        override = self.home / "profiles"
        override.mkdir()
        write_record(override / "catalog.json", legacy)
        with patch.object(Path, "home", return_value=self.home):
            app = create_app(self.home / "projects", profile_root=override, capture_lock=self.home / "capture.lock")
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
        source.write_bytes(original_source + b"\n")
        with self.assertRaisesRegex(ProjectError, "SHA-256 mismatch"):
            registry.install("opensync", source)
        self.assertEqual(state.manifest(), manifest)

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
