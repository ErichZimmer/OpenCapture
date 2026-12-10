import errno
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from opencapture.adapters.cti import install_cti
from opencapture.adapters.cti import producer_paths
from opencapture.adapters.discovery import DeviceInventory
from opencapture.adapters.registry import AdapterRegistry
from opencapture.app import create_app
from opencapture.profiles.library import ProfileLibrary
from opencapture.projects.store import read_record, write_record
from opencapture.user_state import STARTER, UserState
from opencapture.validation import ProjectError


class UserStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".opencapture"
        self.starter = read_record(STARTER / 'manifest.json')
        self.starter_file_count = len(self.starter['files'])

    def file_for(self, manifest, file):
        path = self.root / file
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), manifest["files"][file])
        return path

    def test_first_use_copies_vendor_tree_and_preserves_custom_producer(self):
        bundled = self.home / 'bundled'
        vendor = bundled / 'example'
        notices = vendor / 'notices'
        notices.mkdir(parents=True)
        (notices / 'License.txt').write_bytes(b'notice')
        (vendor / 'Camera.cti').write_bytes(b'producer')

        custom = self.root / 'adapters' / 'cti' / 'custom'
        custom.mkdir(parents=True)
        (custom / 'Camera.cti').write_bytes(b'operator')
        (bundled / 'custom').mkdir()
        (bundled / 'custom' / 'Camera.cti').write_bytes(b'other')

        with patch('opencapture.user_state.BUNDLED_CTI', bundled):
            state = UserState(self.root)
            manifest = state.manifest()
            for file in ('Camera.cti', 'notices/License.txt'):
                copied = self.file_for(manifest, 'adapters/cti/example/' + file)
                self.assertEqual(copied.read_bytes(), (vendor / file).read_bytes())
            self.assertEqual((custom / 'Camera.cti').read_bytes(), b'operator')
            self.assertEqual(UserState(self.root).manifest(), manifest)

    def test_fresh_state_matches_the_copyable_starter(self):
        state = UserState(self.root)
        manifest = state.manifest()
        self.assertEqual(manifest, self.starter)
        for kind, profiles in manifest["profiles"].items():
            for identifier, file in profiles.items():
                profile = read_record(self.file_for(manifest, file))
                self.assertEqual((profile["type"], profile["id"]), (kind, identifier))
        for file in manifest["adapters"].values():
            self.assertEqual(self.file_for(manifest, file).read_bytes(), (STARTER / file).read_bytes())
        self.assertEqual(state.verify(), self.starter_file_count)
        self.assertNotIn("manifest.json", manifest["files"])
        self.assertFalse((self.root / "profiles" / "catalog.json").exists())

    def test_obsolete_camera_profile_is_rejected_without_rewriting(self):
        state = UserState(self.root)
        manifest = state.manifest()
        files = manifest['profiles']['camera']
        for file in files.values():
            path = self.file_for(manifest, file)
            profile = read_record(path)
            self.assertEqual(profile.pop('defaultExposureUs'), 300)
            self.assertEqual(profile.pop('triggerTtlWidthUs'), 100)
            for field in (
                'timingByDepth',
                'pivShutter',
                'bitDepths',
                'minGainDb',
                'maxGainDb',
                'sensorBinning',
            ):
                del profile[field]
            profile['pixelBinning'] = True
            profile['bitDepth'] = 'Mono10'
            write_record(path, profile)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            manifest['files'][file] = digest
        write_record(self.root / 'manifest.json', manifest)

        with self.assertRaises(ProjectError):
            ProfileLibrary(state=UserState(self.root)).read()
        for file in files.values():
            self.file_for(manifest, file)
        self.assertEqual(state.manifest(), manifest)

    def test_bootstrap_indexes_other_app_data_already_in_the_tree(self):
        logs = self.root / "logs"
        logs.mkdir(parents=True)
        (logs / "previous.log").write_bytes(b"archived app log")
        state = UserState(self.root)
        self.assertEqual(self.file_for(state.manifest(), "logs/previous.log").read_bytes(), b"archived app log")
        self.assertEqual(state.verify(), self.starter_file_count + 1)

    def test_registry_files_verify_while_a_project_operation_holds_the_lock(self):
        state = UserState(self.root)
        with state.project_registry_lock():
            manifest = state.manifest()
            self.file_for(manifest, 'projects/locations.json')
            self.assertIn('projects/locks/registry.lock', manifest['files'])
            self.assertEqual(state.verify(), len(manifest['files']))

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
        self.assertEqual(state.project_locations(), {})
        self.assertEqual(state.verify(), len(state.manifest()["files"]))

    def test_project_files_in_app_data_are_rejected_before_the_tree_is_sealed(self):
        project = self.root / ".archived" / "run" / "project.json"
        project.parent.mkdir(parents=True)
        project.write_bytes(b"project record")
        with self.assertRaisesRegex(ProjectError, "outside the OpenCapture app-data folder"):
            UserState(self.root)
        self.assertEqual(project.read_bytes(), b"project record")
        self.assertFalse((self.root / "manifest.json").exists())

    def test_a_separate_profile_override_must_be_outside_app_data(self):
        with patch.object(Path, "home", return_value=self.home):
            with self.assertRaisesRegex(ProjectError, "separate profile library outside"):
                create_app(self.home / "projects", profile_root=self.root / "another-library", inventory=Mock())
        self.assertFalse(self.root.exists())

    def test_profile_change_and_delete_move_the_manifest_and_hash_together(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        filename = manifest['profiles']['synchronizer']['sync-standard']
        original = self.file_for(manifest, filename)
        profile = library.read()['profiles'][0].copy()
        profile.pop('id')
        profile.update(name='Bench sync', outputChannels=4)
        change = {'revision': manifest['profileRevision'], 'profile': profile}

        profile_dir = self.root / 'profiles'
        original_profiles = list(profile_dir.glob('*.json'))
        unchanged = (self.root / "manifest.json").read_bytes()

        with patch("opencapture.user_state.write_record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                library.change("profiles", "sync-standard", change)
        self.assertEqual((self.root / "manifest.json").read_bytes(), unchanged)
        self.assertCountEqual(profile_dir.glob('*.json'), original_profiles)
        self.assertTrue(original.exists())

        saved = library.change("profiles", "sync-standard", change)
        new_manifest = state.manifest()
        updated = self.file_for(new_manifest, new_manifest["profiles"]["synchronizer"]["sync-standard"])
        self.assertEqual(read_record(updated)["name"], "Bench sync")
        self.assertEqual(new_manifest["profileRevision"], 2)
        self.assertEqual(new_manifest["adapters"], manifest["adapters"])
        self.assertFalse(original.exists())
        self.assertEqual(saved, ProfileLibrary(state=UserState(self.root)).read())

        library.change("profiles", "sync-standard", {"revision": 2}, delete=True)
        self.assertNotIn("sync-standard", state.manifest()["profiles"]["synchronizer"])
        self.assertNotIn(updated.relative_to(self.root).as_posix(), state.manifest()["files"])
        self.assertFalse(updated.exists())
        self.assertEqual(state.verify(), self.starter_file_count - 1)

    def test_profile_integrity_and_manifest_path_are_checked(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        file = manifest["profiles"]["synchronizer"]["sync-standard"]
        profile = self.file_for(manifest, file)
        profile.write_bytes(profile.read_bytes() + b"\n")
        with self.assertRaisesRegex(ProjectError, "SHA-256 mismatch"):
            library.read()
        manifest["profiles"]["synchronizer"]["sync-standard"] = "profiles/../../outside.json"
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
        self.assertEqual(UserState(self.root).verify(), self.starter_file_count)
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
        with patch("opencapture.projects.store.tempfile.NamedTemporaryFile", side_effect=denied):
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

        with patch("opencapture.projects.store.os.replace", side_effect=mounted):
            state = UserState(self.root)
            ProfileLibrary(state=state).change("profiles", "sync-standard", {"revision": 1}, delete=True)
        self.assertEqual(state.verify(), self.starter_file_count - 1)

    def test_retired_profile_held_open_stays_indexed(self):
        state = UserState(self.root)
        library = ProfileLibrary(state=state)
        manifest = state.manifest()
        old_file = manifest["profiles"]["synchronizer"]["sync-standard"]
        original_unlink = Path.unlink

        def busy_unlink(path, *args, **kwargs):
            if path == self.root / old_file:
                raise PermissionError("file still open")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", busy_unlink), self.assertLogs("opencapture.user_state", level="WARNING"):
            library.change("profiles", "sync-standard", {"revision": 1}, delete=True)
        updated = state.manifest()
        self.assertNotIn("sync-standard", updated["profiles"]["synchronizer"])
        self.assertTrue(self.file_for(updated, old_file).exists())
        self.assertEqual(UserState(self.root).verify(), self.starter_file_count)

    def test_adapter_install_updates_discovery_and_rejects_tampered_source(self):
        state = UserState(self.root)
        registry = AdapterRegistry(state)
        source = self.home / "bench_opensync.py"
        source.write_text(
            'from __future__ import annotations\n'
            'from dataclasses import dataclass\n'
            'from opencapture.adapters.opensync import OpenSyncAdapter\n'
            '@dataclass\nclass Device:\n    name: str = "Bench"\n'
            'class synchronizer_adapter(OpenSyncAdapter):\n'
            '    @classmethod\n    def scan(cls):\n'
            '        return [{"id": "opensync:bench", "name": Device().name}], []\n',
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
        with self.assertRaisesRegex(ProjectError, "missing callable synchronizer_adapter"):
            registry.install("opensync", source)
        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(installed, self.file_for(manifest, active))

        override = self.home / "profiles"
        library = ProfileLibrary(override)
        expected = library.change("profiles", "sync-standard", {"revision": 1}, delete=True)
        with patch.object(Path, "home", return_value=self.home):
            app = create_app(self.home / "projects", profile_root=override, capture_lock=self.home / "capture.lock")
        client = app.test_client()
        self.assertEqual(client.get("/api/profiles").get_json(), expected)
        self.assertEqual(state.manifest()["adapters"], manifest["adapters"])
        manifest = state.manifest()
        with patch("opencapture.adapters.discovery.scan_genicam", return_value=([], [])):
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

    def test_browser_import_uses_the_selected_file_and_indexes_its_name(self):
        state = UserState(self.root)
        app = create_app(self.home / 'projects', user_state=state)
        client = app.test_client()
        initial_file_count = state.verify()
        library = '/api/adapters/library'
        picker = '/api/folders/pick'
        source = self.home / 'bench-sync.py'
        source.write_text(
            'def description():\n    return "Bench adapter"\n',
            encoding='utf-8',
        )

        initial = client.get(library).get_json()
        self.assertEqual(set(initial), {'revision', 'adapters'})
        self.assertEqual(
            {record['name'] for record in initial['adapters']},
            {'GenICam', 'OpenSync'},
        )

        identifier = 'adapter-' + 'a' * 32
        url = f'{library}/{identifier}'
        draft = {
            'name': 'Bench Synchronizer',
            'revision': initial['revision'],
        }
        self.assertEqual(
            client.put(url, json={**draft, 'sourcePath': str(source)}).status_code,
            422,
        )
        self.assertEqual(client.put(url, json=draft).status_code, 422)

        with (
            patch.object(Path, 'home', return_value=self.home),
            patch('opencapture.projects.folder_picker.launch_picker') as launch,
        ):
            launch.return_value.poll.return_value = 0
            started = client.post(picker, json={'purpose': 'adapter'})
            initial_folder, output, title = launch.call_args.args
            self.assertEqual((initial_folder, title), (self.home, 'Choose Adapter File'))
            self.assertTrue(launch.call_args.kwargs['select_file'])
            output.write(json.dumps(str(source)).encode('ascii'))
            token = started.get_json()['id']

            selected = client.get(f'{picker}/{token}').get_json()
            self.assertEqual(selected, {'pending': False, 'path': str(source)})
            self.assertNotIn(identifier, state.manifest()['adapters'])

            saved = client.put(url, json={**draft, 'fileSelection': token})
            self.assertEqual(saved.status_code, 200, saved.get_json())
            self.assertEqual(client.get(f'{picker}/{token}').status_code, 410)

        manifest = state.manifest()
        file = manifest['adapters'][identifier]
        self.assertTrue(file.startswith('adapters/bench-synchronizer-'))
        installed = self.file_for(manifest, file)
        self.assertEqual(installed.read_bytes(), source.read_bytes())
        self.assertEqual(state.verify(), initial_file_count + 1)
        self.assertEqual(
            manifest['adapterDetails'][identifier],
            {'name': 'Bench Synchronizer'},
        )
        self.assertEqual(client.get(library).get_json(), saved.get_json())
        used = AdapterRegistry(state).load(identifier)
        self.assertEqual(used.description(), 'Bench adapter')

        self.assertEqual(
            client.put(url, json={**draft, 'name': 'Stale changes'}).status_code,
            409,
        )
        renamed = {**draft, 'name': 'Lab Synchronizer', 'revision': manifest['adapterRevision']}
        response = client.put(url, json=renamed)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(installed.exists())
        self.assertEqual(state.verify(), initial_file_count + 1)

    def test_profiles_keep_registered_adapter_ids_across_renames(self):
        state = UserState(self.root)
        registry = AdapterRegistry(state)
        source = self.home / 'bench.py'
        source.write_text(
            'raise RuntimeError("Loading hardware during profile editing")\n',
            encoding='utf-8',
        )
        catalog = registry.save('bench', 'Bench adapter', 1, source)
        client = create_app(
            self.home / 'projects',
            profile_root=state.root / 'profiles',
            user_state=state,
            inventory=Mock(),
        ).test_client()

        library = client.get('/api/profiles').get_json()
        for kind, category in (
            ('camera', 'cameraProfiles'),
            ('synchronizer', 'profiles'),
        ):
            record = library[category][0].copy()
            identifier = record.pop('id')
            url = f'/api/profiles/{category}/{identifier}'
            data = {'revision': library['revision'], 'profile': record}

            record['adapter'] = 'unregistered'
            self.assertEqual(client.put(url, json=data).status_code, 422)
            self.assertEqual(client.get('/api/profiles').get_json(), library)

            record['adapter'] = 'bench'
            response = client.put(url, json=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            library = response.get_json()
            self.assertEqual(library[category][0]['adapter'], 'bench')

            manifest = state.manifest()
            path = self.file_for(manifest, manifest['profiles'][kind][identifier])
            self.assertEqual(read_record(path)['adapter'], 'bench')

        registry.save('bench', 'Renamed adapter', catalog['revision'])
        self.assertEqual(client.get('/api/profiles').get_json(), library)
        names = {
            row['id']: row['name']
            for row in client.get('/api/adapters/library').get_json()['adapters']
        }
        self.assertEqual(names['bench'], 'Renamed adapter')

    def test_managed_ctis_use_vendor_folders_and_verify_dependencies(self):
        state = UserState(self.root)
        producer = self.home / 'ProducerU3V.cti'
        dependency = self.home / 'Runtime.dll'
        license_file = self.home / 'License.txt'
        files = [producer, dependency, license_file]
        for path in files:
            path.write_bytes(path.name.encode('ascii'))

        basler = install_cti(state, 'basler', files)
        second = install_cti(state, 'example', [producer])
        self.assertEqual(basler, self.root / 'adapters' / 'cti' / 'basler')
        self.assertEqual(install_cti(state, 'basler', files), basler)
        manifest = state.manifest()
        for path in files:
            relative = f'adapters/cti/basler/{path.name}'
            self.assertEqual(self.file_for(manifest, relative).read_bytes(), path.read_bytes())

        ambient = {
            'OPENCAPTURE_GENTL_CTI': str(producer),
            'GENICAM_GENTL64_PATH': str(producer.parent),
        }
        with patch.dict(os.environ, ambient):
            expected = [basler / producer.name, second / producer.name]
            self.assertEqual(producer_paths(state), expected)
            (basler / dependency.name).write_bytes(b'changed')
            with self.assertRaisesRegex(ProjectError, 'SHA-256 mismatch'):
                producer_paths(state)

    def test_cti_import_rolls_back_if_manifest_cannot_be_saved(self):
        state = UserState(self.root)
        manifest = state.manifest()
        producer = self.home / 'TestProducer.cti'
        producer.write_bytes(b'fixture')

        with patch.object(state, 'update_manifest', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                install_cti(state, 'basler', [producer])

        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(state.verify(), len(manifest['files']))
        self.assertFalse((self.root / 'adapters' / 'cti' / 'basler').exists())

    def test_producers_are_reported_if_genicam_enumeration_fails(self):
        state = UserState(self.root)
        inventory = DeviceInventory(self.home / "capture.lock", AdapterRegistry(state))
        producer = self.home / "ProducerU3V.cti"
        with (
            patch("opencapture.adapters.opensync.scan_opensync", return_value=([], [])),
            patch("opencapture.adapters.discovery.scan_genicam", side_effect=RuntimeError("GenTL unavailable")),
            patch.object(inventory.adapters.camera("genicam"), "producer_paths", return_value=[producer]),
        ):
            result = inventory.snapshot()
        self.assertEqual(result["producers"], [str(producer)])
        self.assertEqual(result["issues"], ["GenICam: GenTL unavailable"])
