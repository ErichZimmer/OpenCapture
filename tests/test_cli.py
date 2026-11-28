import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from opencapture.__main__ import main
from opencapture.adapter_registry import AdapterRegistry
from opencapture.user_state import UserState
from tests.test_experiment import experiment_document, redirected_app_data


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / 'runs'
        self.destination.mkdir()
        self.path = self.root / 'experiment.yaml'
        self.argv = ['validate', str(self.path), '--projects', str(self.root)]

    def test_validate_modes_with_no_acquisition_or_dataset_writes(self):
        document = experiment_document()
        modes = (
            ('single_exposure', None, 3),
            ('double_exposure_ab', 400, 6),
            ('autocorrelation', 60, 3),
        )
        for mode, spacing, count in modes:
            with self.subTest(mode=mode):
                document['capture'].update(mode=mode, interframe_us=spacing)
                self.path.write_text(yaml.safe_dump(document), encoding='utf-8')
                output = io.StringIO()
                with (
                    redirect_stdout(output),
                    patch('opencapture.__main__.create_app') as create,
                    patch('opencapture.__main__.DeviceInventory') as discover,
                    patch('opencapture.__main__.UserState') as state,
                    patch('serial.Serial') as serial,
                ):
                    main(self.argv)

                plan = json.loads(output.getvalue())
                self.assertEqual(plan['cameras'][0]['expected_frames'], count)
                create.assert_not_called()
                discover.assert_not_called()
                state.assert_not_called()
                serial.assert_not_called()
                self.assertEqual(list(self.destination.iterdir()), [])
                expected_files = {self.path, self.destination}
                self.assertEqual(set(self.root.iterdir()), expected_files)

    def test_validate_checks_the_declared_yaml_version(self):
        document = yaml.safe_dump(experiment_document())
        document = document.replace('samples: 3', 'samples: 010')
        self.assert_invalid('%YAML 1.2\n---\n' + document)

        contents = '%YAML 1.1\n---\n' + document
        self.path.write_text(contents, encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            main(self.argv)

        plan = json.loads(output.getvalue())
        self.assertEqual(plan['capture']['samples'], 8)
        self.assertEqual(plan['cameras'][0]['expected_frames'], 16)

    def test_validate_uses_the_workspace_root_with_redirected_app_data(self):
        state = self.root / 'volume' / 'app-state'
        state.mkdir(parents=True)
        destination = state.parent / 'OpenCapture Projects' / 'runs'
        destination.mkdir(parents=True)
        contents = yaml.safe_dump(experiment_document())
        self.path.write_text(contents, encoding='utf-8')

        with (
            redirected_app_data(self.root, state),
            patch.dict(os.environ),
            redirect_stdout(io.StringIO()) as output,
        ):
            os.environ.pop('OPENCAPTURE_PROJECT_ROOT', None)
            main(['validate', str(self.path)])

        plan = json.loads(output.getvalue())
        self.assertEqual(plan['destination']['path'], str(destination.resolve()))
        self.assertEqual(list(destination.iterdir()), [])

    def test_validate_rejects_malformed_experiments(self):
        invalid = (
            (('schema_version',), True),
            (('capture', 'mode'), 'paired'),
            (('capture', 'timing'), 'software'),
            (('capture', 'start'), 'hardware'),
            (('capture', 'on_overtrigger'), 'ignore'),
            (('capture', 'samples'), 0),
            (('capture', 'samples'), 1_000_001),
            (('capture', 'trigger_delay_us'), float('inf')),
            (('capture', 'pulse_energy_percent'), 101),
            (('capture', 'repetition_frequency_hz'), 1e100),
            (('capture', 'interframe_us'), 0),
            (('capture', 'interframe_us'), 60),
            (('capture', 'timing'), 'hardware'),
            (('opensync', 'device'), 'opensync:'),
            (('opensync', 'device'), 'opensync:   '),
            (('opensync', 'sequence_profile'), 'unverified'),
            (('opensync', 'trigger'), ['invalid']),
            (('opensync', 'gate'), []),
            (('opensync', 'profile', 'outputChannels'), 0),
            (('opensync', 'profile'), 'missing/profile.yaml'),
            (('opensync', 'profile'), '../elsewhere.yaml'),
            (('opensync', 'outputs', 1), 'unassigned'),
            (('opensync', 'outputs', 2), 'camera-7'),
            (('opensync', 'outputs', 0), 'camera-0'),
            (('opensync', 'outputs', 3), 'q-switch-1'),
            (('opensync', 'laser_profile', 'minSeparationUs'), 401),
            (('opensync', 'laser_profile', 'kind'), 'flashlamp'),
            (('cameras', 0, 'alias'), 'cam8'),
            (('cameras', 0, 'pixel_format'), 'Mono12Packed'),
            (('cameras', 0, 'exposure_us'), False),
            (('cameras', 0, 'trigger_input'), 2),
            (('cameras', 0, 'trigger_edge'), 'disabled'),
            (('cameras', 0, 'profile', 'maxExposureUs'), 299),
            (('cameras', 0, 'profile', 'minInterframeUs'), 401),
            (('cameras', 0, 'profile', 'maxFrameRateHz'), 1),
            (('cameras', 0, 'profile', 'minExposureUs'), float('nan')),
            (('destination', 'root'), 'unapproved'),
            (('destination', 'folder'), '../runs'),
        )
        for keys, value in invalid:
            with self.subTest(keys=keys, value=value):
                document = experiment_document()
                parent = document
                for key in keys[:-1]:
                    parent = parent[key]
                parent[keys[-1]] = value
                self.assert_invalid(yaml.safe_dump(document))

        self.assert_invalid('schema_version: 1\nschema_version: 2')
        self.assert_invalid('capture: {')
        self.assert_invalid('capture: &loop [*loop]')

    def test_validate_reports_a_loop_in_the_experiment_parent(self):
        parent = self.root / 'loop'
        path = parent / 'experiment.yaml'
        args = ['validate', str(path), '--projects', str(self.root)]
        try:
            parent.symlink_to(parent, target_is_directory=True)
        except OSError:
            # Some Windows accounts cannot create links. Simulate the
            # parent resolution error raised by Python 3.11 and 3.12.
            with patch.object(Path, 'resolve', side_effect=RuntimeError):
                self.assert_validation_error(args)
        else:
            self.assert_validation_error(args)

    def test_validate_reports_a_loop_in_the_capture_root(self):
        self.path.write_text(
            yaml.safe_dump(experiment_document()),
            encoding='utf-8',
        )

        loop = self.root / 'loop'
        try:
            loop.symlink_to(loop, target_is_directory=True)
        except OSError:
            # Exercise the 3.11/3.12 failure without link privileges.
            resolve = Path.resolve

            def resolve_path(path, strict=False):
                if path == loop:
                    raise RuntimeError('Symlink loop')
                return resolve(path, strict=strict)

            self.enterContext(patch.object(Path, 'resolve', resolve_path))

        args = ['validate', str(self.path)]
        with patch.dict(os.environ, OPENCAPTURE_PROJECT_ROOT=str(loop)):
            self.assert_validation_error(args)
            self.assert_validation_error([*args, '--projects', str(loop)])

    def test_validate_reports_an_app_data_loop_for_both_root_selections(self):
        contents = yaml.safe_dump(experiment_document())
        self.path.write_text(contents, encoding='utf-8')
        default_root = self.root / 'OpenCapture Projects'
        (default_root / 'runs').mkdir(parents=True)

        # Python 3.11 and 3.12 report a symlink loop as RuntimeError.
        state = self.root / '.opencapture'
        resolve = Path.resolve

        def resolve_path(path, strict=False):
            if path == state:
                raise RuntimeError('Symlink loop')
            return resolve(path, strict=strict)

        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.object(Path, 'resolve', resolve_path),
            patch.dict(os.environ),
        ):
            os.environ.pop('OPENCAPTURE_PROJECT_ROOT', None)
            self.assert_validation_error(['validate', str(self.path)])
            self.assert_validation_error(self.argv)

    def test_validate_rejects_invalid_unicode_escapes(self):
        document = yaml.safe_dump(experiment_document())
        for escape in (r'\UFFFFFFFF', r'\uD800', r'\uDC00'):
            with self.subTest(escape=escape):
                profile_name = f'name: "{escape}"'
                contents = document.replace('name: OpenSync', profile_name)
                self.assert_invalid(contents)

    def assert_invalid(self, contents):
        self.path.write_text(contents, encoding='utf-8')
        self.assert_validation_error(self.argv)

    def assert_validation_error(self, args):
        with (
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaises(SystemExit) as exit_status,
        ):
            main(args)

        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn('error:', errors.getvalue())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_validate_rejects_ambiguous_cameras_and_long_pulse_spacing(self):
        for changes in ({'serial': '42'}, {'alias': 'cam6'}):
            document = experiment_document()
            row = copy.deepcopy(document['cameras'][0])
            document['cameras'].append({**row, **changes})
            document['opensync']['outputs'][4] = 'camera-6'
            self.assert_invalid(yaml.safe_dump(document))

        document = experiment_document()
        document['capture'].update(mode='autocorrelation', interframe_us=300)
        self.assert_invalid(yaml.safe_dump(document))

    def test_devices_uses_identity_query_and_closes_port(self):
        lock = self.root / 'host.lock'
        port = SimpleNamespace(vid=0x2E8A, pid=0x000A, device='fixture')
        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.dict(os.environ, {'OPENCAPTURE_HOST_LOCK': str(lock)}),
            patch('serial.tools.list_ports.comports', return_value=[port]),
            patch('serial.Serial') as serial,
            patch('opencapture.discovery.basler_producers', return_value=[]),
            patch('opencapture.__main__.create_app') as create,
            redirect_stdout(io.StringIO()) as output,
        ):
            connection = serial.return_value.__enter__.return_value
            connection.readline.return_value = b'OpenPIV,OpenSync,abc,v1;0,"OK"\r\n'
            main(['devices'])

        result = json.loads(output.getvalue())
        self.assertEqual(result['devices'][0]['serial'], 'abc')
        self.assertEqual(result['cameraDevices'], [])
        connection.write.assert_called_once_with(b'*IDN?;:SYST:ERR?\r\n')
        serial.return_value.__exit__.assert_called_once()
        create.assert_not_called()
        self.assertFalse((self.root / '.opencapture').exists())

    def test_devices_scans_the_indexed_adapter_without_changing_state(self):
        state = UserState(self.root / '.opencapture')
        adapter = self.root / 'fixture.py'
        adapter.write_text(
            "def scan():\n    return [{'serial': 'fixture-camera'}], []\n\n"
            "def producer_paths():\n    return ['fixture.cti']\n\n"
            "def camera_adapter():\n    raise AssertionError('Camera opened')\n",
            encoding='utf-8',
        )
        AdapterRegistry(state).install('genicam', adapter)
        manifest = state.manifest()
        lock = self.root / 'host.lock'

        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.dict(os.environ, {'OPENCAPTURE_HOST_LOCK': str(lock)}),
            patch('serial.tools.list_ports.comports', return_value=[]),
            redirect_stdout(io.StringIO()) as output,
        ):
            main(['devices'])

        result = json.loads(output.getvalue())
        self.assertEqual(result['cameraDevices'], [{'serial': 'fixture-camera'}])
        self.assertEqual(result['producers'], ['fixture.cti'])
        self.assertEqual(result['issues'], [])
        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(state.verify(), len(manifest['files']))

    def test_explicit_serve_and_legacy_flags(self):
        for argv in (['serve', '--port', '5107'], ['--port', '5107']):
            with (
                self.subTest(argv=argv),
                patch('opencapture.__main__.create_app') as create,
            ):
                main(argv)
                create.return_value.run.assert_called_once_with(
                    host='127.0.0.1',
                    port=5107,
                    debug=False,
                    use_reloader=False,
                )
