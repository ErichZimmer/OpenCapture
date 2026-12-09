import copy
import csv
import ctypes
import io
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from opencapture.__main__ import main
from opencapture.acquisition.controller import AcquisitionController, Frame, _serve_writer
from opencapture.acquisition.simulated import SimulatedDevices
from opencapture.adapters.discovery import scan_registered_devices
from opencapture.adapters.registry import AdapterRegistry
from opencapture.dataset import RunDataset, read_frame
from opencapture.host import capture_host_lock
from opencapture.projects.store import SAMPLES
from opencapture.user_state import UserState
from tests.test_acquisition import (
    LostReportAcknowledgement,
    instrument_writer,
)
from tests.test_experiment import experiment_document, redirected_app_data


class UnwritableFinalReport(RunDataset):
    def write_yaml(self, name, document):
        if name == 'run.yaml' and document.get('state') == 'Finalized':
            raise OSError('final report volume unavailable')

        super().write_yaml(name, document)


def interrupt_console(cli_pid):
    if os.name == 'nt':
        members = (ctypes.c_ulong * 8)()
        count = ctypes.windll.kernel32.GetConsoleProcessList(members, len(members))
        if set(members[:count]) != {cli_pid, os.getpid()}:
            raise RuntimeError('The CLI and writer need an isolated test console.')
        os.kill(0, signal.CTRL_C_EVENT)
    else:
        if os.getpgrp() != cli_pid:
            raise RuntimeError('The CLI needs its own test process group.')
        os.killpg(cli_pid, signal.SIGINT)


def interrupt_before_ready(cli_pid, interrupted, connection, dataset):
    if not interrupted.is_set():
        interrupted.set()
        interrupt_console(cli_pid)
        threading.Event().wait(3)
        raise AssertionError('The writer survived the test console interrupt.')

    _serve_writer(connection, dataset)


def run_startup_interrupt_fixture():
    interrupted = multiprocessing.get_context('spawn').Event()
    writer = partial(interrupt_before_ready, os.getpid(), interrupted)
    with patch('opencapture.acquisition.controller._serve_writer', writer):
        return main(sys.argv[1:])


def run_interrupt_fixture():
    stops = []
    interrupts = []
    wait_for_change = AcquisitionController.wait_for_change
    stop = AcquisitionController.stop

    def console_interrupt(signum, frame):
        interrupts.append(signum)
        signal.default_int_handler(signum, frame)

    def interrupt_while_buffering(controller, snapshot, timeout=None):
        if snapshot.buffered_frames and not interrupts:
            signal.raise_signal(signal.SIGINT)
        return wait_for_change(controller, snapshot, timeout)

    def interrupt_after_stop(controller, run_id):
        snapshot = stop(controller, run_id)
        if len(interrupts) == 1:
            signal.raise_signal(signal.SIGINT)
        return snapshot

    class ObservableDevices(SimulatedDevices):
        def stop(self):
            stops.append(self.state)
            super().stop()

    previous = signal.signal(signal.SIGINT, console_interrupt)
    try:
        with (
            patch.object(
                AcquisitionController, 'wait_for_change', interrupt_while_buffering,
            ),
            patch.object(AcquisitionController, 'stop', interrupt_after_stop),
            patch('opencapture.__main__.SimulatedDevices', ObservableDevices),
        ):
            code = main(sys.argv[1:])
    finally:
        signal.signal(signal.SIGINT, previous)

    if len(stops) != 1 or len(interrupts) != 2:
        raise AssertionError('Two console interrupts must result in one device stop.')
    return code


class UnavailableFirstReadback(LostReportAcknowledgement):
    def report_matches(self, report):
        if not self.read_failed.is_set():
            self.read_failed.set()
            raise OSError('Transient report read failure.')

        return super().report_matches(report)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / 'runs'
        self.destination.mkdir()
        self.path = self.root / 'experiment.yaml'
        self.argv = ['validate', str(self.path), '--projects', str(self.root)]

    def test_cli_saves_frames_only_after_devices_close(self):
        document = experiment_document()
        document['capture']['samples'] = 2
        camera = copy.deepcopy(document['cameras'][0])
        document['cameras'].append({**camera, 'alias': 'cam0', 'serial': '42'})
        document['synchronizer']['outputs'][2] = 'camera-0'
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')
        closed = threading.Event()
        save_frame = RunDataset.save_frame

        class ShortBurst(SimulatedDevices):
            def start(self):
                self.edges = self.illuminated = self.total
                self.state = 'IDLE'

            def close(self):
                super().close()
                closed.set()

        def save_after_close(dataset, pixels, **identity):
            self.assertTrue(closed.is_set())
            return save_frame(dataset, pixels, **identity)

        with (
            patch('opencapture.__main__.SimulatedDevices', ShortBurst),
            patch.object(RunDataset, 'save_frame', save_after_close),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'host.lock')),
            redirect_stdout(io.StringIO()),
        ):
            code = main(['run', str(self.path), '--simulate', '--projects', str(self.root)])

        self.assertEqual(code, 0)
        (folder,) = self.destination.iterdir()
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        with (folder / 'frames.csv').open(newline='') as index:
            rows = list(csv.DictReader(index))

        self.assertEqual(len(rows), 8)
        for row in rows:
            pixels = read_frame(folder / row['path'])
            self.assertEqual(pixels[1, 0], int(row['acquisition_order']))
        self.assertEqual([item['saved'] for item in report['cameras'].values()], [4, 4])

    def test_cli_reports_provisional_hardware_frames_before_confirmation(self):
        class ProvisionalCameraRig(SimulatedDevices):
            def __init__(self, selector, *, adapter_class):
                super().__init__(selector)
                self.transcript = []
                self.diagnostics = {}

            def open_camera(self, assignment):
                stream = super().open_camera(assignment)
                stream.requires_complete_sequence = True
                return stream

        document = experiment_document()
        document['synchronizer']['device'] = 'opensync:fixture'
        document['capture'].update(mode='single_exposure', repetition_frequency_hz=2)
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')

        with (
            patch.object(AdapterRegistry, 'installed', return_value=None),
            patch('opencapture.__main__.HardwareDevices', ProvisionalCameraRig),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'host.lock')),
            redirect_stdout(io.StringIO()) as output,
        ):
            code = main(['run', str(self.path), '--projects', str(self.root)])

        self.assertEqual(code, 0)
        self.assertRegex(
            output.getvalue(), r'Acquiring 0/3 samples, [1-9]\d* received, 0 saved',
        )

    def test_invalid_pixels_fail_without_retrying_and_preserve_valid_frames(self):
        class InvalidFirstFrame(SimulatedDevices):
            def start(self):
                self.edges = self.illuminated = self.total
                self.state = 'IDLE'

            def open_camera(self, assignment):
                stream = super().open_camera(assignment)
                read = stream.read

                def receive():
                    packet = read()
                    if isinstance(packet, Frame) and stream.slot == 'cam7' and stream.order == 1:
                        return replace(packet, pixels=packet.pixels.astype('uint16'))
                    return packet

                stream.read = receive
                return stream

        document = experiment_document()
        document['capture'].update(
            mode='single_exposure', samples=2, keep_incomplete_capture=True,
        )
        camera = copy.deepcopy(document['cameras'][0])
        document['cameras'].append({**camera, 'alias': 'cam0', 'serial': '42'})
        document['synchronizer']['outputs'][2] = 'camera-0'
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')

        with (
            patch('opencapture.__main__.SimulatedDevices', InvalidFirstFrame),
            patch('opencapture.__main__._finish_cleanup', side_effect=AssertionError),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'host.lock')),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as errors,
        ):
            code = main(['run', str(self.path), '--simulate', '--projects', str(self.root)])

        self.assertEqual(code, 1)
        self.assertIn('Mono8 requires uint8', errors.getvalue())
        (folder,) = self.destination.iterdir()
        with (folder / 'frames.csv').open(newline='') as index:
            rows = list(csv.DictReader(index))

        saved = {(row['camera_slot'], row['acquisition_order']) for row in rows}
        self.assertEqual(saved, {('cam0', '1'), ('cam0', '2'), ('cam7', '2')})
        for row in rows:
            pixels = read_frame(folder / row['path'])
            self.assertEqual(pixels[1, 0], int(row['acquisition_order']))
            if row['camera_slot'] == 'cam0':
                self.assertEqual(row['sample'], row['acquisition_order'])
                self.assertEqual(row['exposure_role'], 'single_exposure')
            else:
                self.assertEqual(row['sample'], '')

    def test_run_all_modes_with_four_camera_streams(self):
        sample = yaml.safe_load((SAMPLES / 'experiment.yaml').read_bytes())
        document = experiment_document()
        prototype = document['cameras'].pop()
        prototype['profile'] = sample['cameras'][0]['profile']

        for index in range(4):
            slot = f'cam{index}'
            camera = {**copy.deepcopy(prototype), 'alias': slot, 'serial': f'S{index}'}
            document['cameras'].append(camera)
            document['synchronizer']['outputs'][index + 1] = f'camera-{index}'

        for mode, spacing, roles in (
            ('double_exposure_ab', 400, ['A', 'B']),
            ('single_exposure', None, ['single_exposure']),
            ('autocorrelation', 60, ['autocorrelation']),
        ):
            with self.subTest(mode=mode):
                # Paired cameras must share a shutter gap.
                depth = 'Mono8' if mode == 'double_exposure_ab' else 'Mono12'
                document['cameras'][2]['pixel_format'] = depth
                document['capture'].update(mode=mode, samples=2, interframe_us=spacing)
                self.path.write_text(yaml.safe_dump(document), encoding='utf-8')
                args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
                run = subprocess.run(
                    [sys.executable, '-B', '-m', 'opencapture', *args],
                    env={**os.environ, 'OPENCAPTURE_HOST_LOCK': str(self.root / 'host.lock')},
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

                lines = run.stdout.splitlines()
                run_id = lines[0].removeprefix('Run ')
                self.assertIn('Finalized success 2/2', lines)
                folder = Path(lines[-1].removeprefix('Output directory: '))
                self.assertEqual(folder.parent, self.destination.resolve())

                effective = yaml.safe_load((folder / 'experiment.yaml').read_bytes())
                sequence = effective['sequence']
                self.assertEqual(sequence['frame_roles'], roles)
                if mode == 'double_exposure_ab':
                    pulses = sequence['pulse_params']
                    self.assertEqual(
                        pulses['channel_1']['data'],
                        [149e-6, 150e-6, 549e-6, 550e-6],
                    )
                    for channel in range(2, 6):
                        self.assertEqual(
                            pulses[f'channel_{channel}']['data'],
                            [0, 100e-6, 365e-6, 465e-6],
                        )

                report = yaml.safe_load((folder / 'run.yaml').read_bytes())
                self.assertEqual(report['run_id'], run_id)
                self.assertEqual(report['capture_source'], 'simulated')
                self.assertEqual(report['outcome'], 'success')
                phases = ['Preparing', 'Armed', 'Acquiring', 'Draining', 'Finalized']
                self.assertEqual(list(report['timestamps']), phases)

                with (folder / 'frames.csv').open(encoding='utf-8', newline='') as index_file:
                    rows = list(csv.DictReader(index_file))
                self.assertEqual(len(rows), 4 * 2 * len(roles))
                for index in range(4):
                    slot = f'cam{index}'
                    camera = report['cameras'][slot]
                    self.assertEqual(camera['serial'], f'S{index}')
                    count = 2 * len(roles)
                    counts = [camera[key] for key in ('expected', 'received', 'saved')]
                    self.assertEqual(counts, [count] * 3)

                    stream = [row for row in rows if row['camera_slot'] == slot]
                    self.assertEqual(len(stream), count)
                    for order, row in enumerate(stream, 1):
                        offset, role_index = divmod(order - 1, len(roles))
                        sample = offset + 1
                        self.assertEqual(row['acquisition_order'], str(order))
                        self.assertEqual(row['sample'], str(sample))
                        self.assertEqual(row['exposure_role'], roles[role_index])

                        pixels = read_frame(folder / row['path'])
                        peak = 4095 if index == 2 and depth == 'Mono12' else 255
                        self.assertEqual(pixels.tolist(), [[index, sample], [order, peak]])

    def test_cli_exit_agrees_with_report_after_lost_acknowledgement(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        with (
            instrument_writer(LostReportAcknowledgement),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(main(args), 0)

        (folder,) = self.destination.iterdir()
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertIn(f"Run {report['run_id']}", output.getvalue())
        self.assertIn('Finalized success', output.getvalue())
        self.assertEqual(report['outcome'], 'success')

    def test_permanent_report_failure_prints_directory_and_returns_failure(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        with (
            instrument_writer(UnwritableFinalReport),
            patch('opencapture.__main__.sleep', side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(main(args), 1)

        (folder,) = self.destination.iterdir()
        self.assertIn('Finalized failure', output.getvalue())
        self.assertIn(f'Output directory: {folder}', output.getvalue())
        self.assertIn('Final report publication remains pending', errors.getvalue())
        self.assertEqual(list(folder.rglob('*.tif')), [])

    def test_committed_report_survives_one_transient_readback_error(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        controller = AcquisitionController(
            {'projects': self.root},
            SimulatedDevices,
            self.root / 'host.lock',
        )
        read_failed = multiprocessing.get_context('spawn').Event()

        with (
            instrument_writer(UnavailableFirstReadback, read_failed=read_failed),
            patch.object(
                UnavailableFirstReadback,
                'read_failed',
                read_failed,
                create=True,
            ),
            patch('opencapture.__main__.AcquisitionController', return_value=controller),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(main(args), 0)

        self.assertTrue(read_failed.is_set())
        (folder,) = self.destination.iterdir()
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        final = controller.snapshot(report['run_id'])
        self.assertEqual(final.outcome, 'success')
        self.assertEqual(report['outcome'], final.outcome)
        self.assertEqual(report['faults'], list(final.faults))
        self.assertIn('Finalized success', output.getvalue())
        self.assertFalse(controller.host.is_locked)

    def test_dataset_close_failure_agrees_with_cli_snapshot_and_report(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        controller = AcquisitionController(
            {'projects': self.root},
            SimulatedDevices,
            self.root / 'host.lock',
        )
        close = RunDataset.close

        attempts = 0

        def lost_close_acknowledgement(dataset):
            nonlocal attempts
            close(dataset)
            attempts += 1
            if attempts <= 2:
                raise OSError('dataset close acknowledgement lost')

        with (
            patch('opencapture.__main__.AcquisitionController', return_value=controller),
            patch.object(RunDataset, 'close', lost_close_acknowledgement),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(main(args), 1)

        (folder,) = self.destination.iterdir()
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        snapshot = controller.snapshot(report['run_id'])
        self.assertIn('Finalized success', output.getvalue())
        self.assertIn('dataset close acknowledgement lost', errors.getvalue())
        self.assertTrue(snapshot.review_pending)
        self.assertEqual(report['outcome'], snapshot.outcome)
        self.assertEqual(report['faults'], list(snapshot.faults))
        saved = controller.save_review(snapshot.run_id, [])
        self.assertFalse(saved.review_pending)
        self.assertFalse(controller.host.is_locked)

    def test_finalized_failure_returns_nonzero_and_reports_the_cause(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        with (
            patch('opencapture.__main__.SimulatedDevices') as devices,
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            devices.return_value.status.return_value = 'PROGRAM FAILURE'
            self.assertEqual(main(args), 1)

        self.assertIn('Finalized failure', output.getvalue())
        self.assertIn('PROGRAM FAILURE', errors.getvalue())
        devices.return_value.start.assert_not_called()

    def run_console_interrupt(self, fixture_name):
        document = experiment_document()
        document['capture']['repetition_frequency_hz'] = 0.25
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')

        if os.name == 'nt':
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            console = {
                'creationflags': subprocess.CREATE_NEW_CONSOLE,
                'startupinfo': startup,
            }
        else:
            console = {'start_new_session': True}

        fixture = (
            f'from tests.test_cli import {fixture_name}\n'
            f'raise SystemExit({fixture_name}())'
        )
        return subprocess.run(
            [
                sys.executable,
                '-B',
                '-c',
                fixture,
                'run',
                str(self.path),
                '--simulate',
                '--projects',
                str(self.root),
            ],
            env={**os.environ, 'OPENCAPTURE_HOST_LOCK': str(self.root / 'host.lock')},
            capture_output=True,
            text=True,
            timeout=30,
            **console,
        )

    def test_interrupt_before_writer_ready_aborts_and_releases_host(self):
        run = self.run_console_interrupt('run_startup_interrupt_fixture')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('Finalized abort', run.stdout, run.stderr)
        self.assertNotIn('Acquiring', run.stdout)
        self.assertEqual(list(self.destination.rglob('*.tif')), [])

        controller = AcquisitionController(
            {'projects': self.root},
            SimulatedDevices,
            self.root / 'host.lock',
        )
        with controller.host:
            self.assertTrue(controller.host.is_locked)

    def test_repeated_terminal_interrupts_drain_one_operator_abort(self):
        run = self.run_console_interrupt('run_interrupt_fixture')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('Finalized abort', run.stdout, run.stderr)

        (folder,) = self.destination.iterdir()
        self.assertIn(f'Output directory: {folder}', run.stdout)
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['abort_source'], 'operator')
        self.assertEqual(report['faults'], [])
        self.assertGreater(report['discarded_frames'], 0)
        with (folder / 'frames.csv').open(encoding='utf-8', newline='') as index:
            rows = list(csv.DictReader(index))
        self.assertEqual(rows, [])

    def test_interrupt_during_launch_reports_finalized_abort(self):
        self.path.write_text(yaml.safe_dump(experiment_document()), encoding='utf-8')
        args = ['run', str(self.path), '--simulate', '--projects', str(self.root)]
        launch = threading.Thread.start

        def interrupt(worker):
            launch(worker)
            if threading.current_thread() is threading.main_thread():
                raise KeyboardInterrupt

        with (
            patch.object(threading.Thread, 'start', interrupt),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(main(args), 1)

        (folder,) = self.destination.iterdir()
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['abort_source'], 'operator')
        self.assertIn('Finalized abort', output.getvalue())
        self.assertIn(f'Output directory: {folder}', output.getvalue())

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
                    patch('opencapture.__main__._discover_devices') as discover,
                    patch('opencapture.__main__.UserState') as state,
                    patch('opencapture.adapters.opensync.Serial') as serial,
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

    def test_legacy_pair_requires_explicit_camera_timing_in_simulation(self):
        document = experiment_document()
        profile = {'id': 'ace2', 'name': 'Basler ace 2', 'adapter': 'GenICam'}
        document['cameras'][0]['profile'] = profile
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')

        args = ['run', '--simulate', *self.argv[1:]]
        message = self.assert_validation_error(args)
        self.assertIn('required field', message)

        profile.update(
            triggerDelayUs=17, bitDepths=['Mono8'],
            timingByDepth={'Mono8': {'minInterframeUs': 65, 'maxFrameRateHz': 100}},
        )
        self.path.write_text(yaml.safe_dump(document), encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            main(self.argv)

        sequence = json.loads(output.getvalue())['sequence']
        self.assertEqual(sequence['programmed_ab_spacing_us'], 365)
        self.assertEqual(sequence['programmed_illumination_separation_us'], 400)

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
            (('capture', 'diode_pulse_duration_us'), 0),
            (('capture', 'diode_pulse_duration_us'), True),
            (('capture', 'diode_pulse_duration_us'), float('inf')),
            (('capture', 'repetition_frequency_hz'), 1e100),
            (('capture', 'interframe_us'), 0),
            (('capture', 'interframe_us'), 60),
            (('capture', 'timing'), 'hardware'),
            (('synchronizer', 'device'), 'opensync:'),
            (('synchronizer', 'device'), 'opensync:   '),
            (('synchronizer', 'sequence_profile'), 'unverified'),
            (('synchronizer', 'trigger'), ['invalid']),
            (('synchronizer', 'gate'), []),
            (('synchronizer', 'profile', 'outputChannels'), 0),
            (('synchronizer', 'profile'), 'missing/profile.yaml'),
            (('synchronizer', 'profile'), '../elsewhere.yaml'),
            (('synchronizer', 'outputs', 1), 'unassigned'),
            (('synchronizer', 'outputs', 2), 'camera-7'),
            (('synchronizer', 'outputs', 0), 'camera-0'),
            (('synchronizer', 'outputs', 3), 'q-switch-1'),
            (('synchronizer', 'laser_profile', 'minSeparationUs'), 401),
            (('synchronizer', 'laser_profile', 'kind'), 'flashlamp'),
            (('cameras', 0, 'alias'), 'cam8'),
            (('cameras', 0, 'pixel_format'), 'Mono12Packed'),
            (('cameras', 0, 'exposure_us'), False),
            (('cameras', 0, 'trigger_input'), 2),
            (('cameras', 0, 'trigger_edge'), 'disabled'),
            (('cameras', 0, 'profile', 'maxExposureUs'), 299),
            (('cameras', 0, 'profile', 'timingByDepth', 'Mono8', 'minInterframeUs'), 401),
            (('cameras', 0, 'profile', 'timingByDepth', 'Mono8', 'maxFrameRateHz'), 1),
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
        return errors.getvalue()

    def test_validate_rejects_ambiguous_cameras_and_long_pulse_spacing(self):
        for changes in ({'serial': '42'}, {'alias': 'cam6'}):
            document = experiment_document()
            row = copy.deepcopy(document['cameras'][0])
            document['cameras'].append({**row, **changes})
            document['synchronizer']['outputs'][4] = 'camera-6'
            self.assert_invalid(yaml.safe_dump(document))

        document = experiment_document()
        document['capture'].update(mode='autocorrelation', interframe_us=300)
        self.assert_invalid(yaml.safe_dump(document))

    def test_discovery_worker_uses_identity_query_and_closes_port(self):
        lock = self.root / 'host.lock'
        port = SimpleNamespace(vid=0x2E8A, pid=0x000A, device='fixture')
        with (
            patch('serial.tools.list_ports.comports', return_value=[port]),
            patch('opencapture.adapters.opensync.Serial') as serial,
        ):
            connection = serial.return_value.__enter__.return_value
            reply = io.BytesIO(b'OpenPIV,OpenSync,abc,v1;0,"OK"\r\n')
            connection.read.side_effect = reply.read
            result = scan_registered_devices(self.root / '.opencapture', lock)

        self.assertEqual(result['devices'][0]['serial'], 'abc')
        self.assertEqual(result['cameraDevices'], [])
        connection.write.assert_called_once_with(b'*IDN?;:SYST:ERR?\r\n')
        serial.return_value.__exit__.assert_called_once()
        self.assertFalse((self.root / '.opencapture').exists())

    def test_devices_scans_the_indexed_adapter_without_changing_state(self):
        state = UserState(self.root / '.opencapture')
        adapter = self.root / 'fixture.py'
        adapter.write_text(
            "from opencapture.adapters.genicam import GenICamAdapter\n"
            "class FixtureCamera(GenICamAdapter):\n"
            "    @classmethod\n"
            "    def scan(cls, producers):\n"
            "        return [{'id': 'fixture', 'serial': 'fixture-camera'}], []\n\n"
            "    @staticmethod\n"
            "    def producer_paths(state):\n        return ['fixture.cti']\n\n"
            "    def create_stream(self, assignment, roles, cancelled=None):\n"
            "        raise AssertionError('Camera opened')\n\n"
            "camera_adapter = FixtureCamera\n",
            encoding='utf-8',
        )
        registry = AdapterRegistry(state)
        registry.install('genicam', adapter)
        adapter.write_text(
            "def scan():\n    return [], []\n\n"
            "from opencapture.adapters.opensync import OpenSyncAdapter\n"
            "class synchronizer_adapter(OpenSyncAdapter):\n"
            "    scan = staticmethod(scan)\n"
            "    def connect(self, device_id):\n        raise AssertionError('Port opened')\n",
            encoding='utf-8',
        )
        registry.install('opensync', adapter)
        manifest = state.manifest()
        lock = self.root / 'host.lock'

        with (
            patch.object(Path, 'home', return_value=self.root),
            patch.dict(os.environ, {'OPENCAPTURE_HOST_LOCK': str(lock)}),
            redirect_stdout(io.StringIO()) as output,
        ):
            main(['devices'])

        result = json.loads(output.getvalue())
        self.assertEqual(result['cameraDevices'], [
            {'id': 'fixture', 'serial': 'fixture-camera', 'adapter': 'genicam'},
        ])
        self.assertEqual(result['producers'], ['fixture.cti'])
        self.assertEqual(result['issues'], [])
        self.assertEqual(state.manifest(), manifest)
        self.assertEqual(state.verify(), len(manifest['files']))

    def test_stalled_devices_command_exits_and_releases_host(self):
        state = UserState(self.root / '.opencapture')
        lock = self.root / 'host.lock'
        entered = self.root / 'scan-started'
        adapter = self.root / 'stalled.py'
        adapter.write_text(
            'import os\n'
            'import signal\n'
            'import time\n'
            'from pathlib import Path\n\n'
            'def scan():\n'
            "    if os.name == 'posix':\n"
            '        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            f'    Path({str(entered)!r}).touch()\n'
            '    time.sleep(60)\n'
            '    return [], []\n\n'
            "from opencapture.adapters.opensync import OpenSyncAdapter\n"
            "class synchronizer_adapter(OpenSyncAdapter):\n"
            "    scan = staticmethod(scan)\n"
            "    def connect(self, device_id):\n        raise AssertionError('Port opened')\n",
            encoding='utf-8',
        )
        AdapterRegistry(state).install('opensync', adapter)

        environment = {
            **os.environ,
            'HOME': str(self.root),
            'USERPROFILE': str(self.root),
            'OPENCAPTURE_HOST_LOCK': str(lock),
        }
        started = time.monotonic()
        reply = subprocess.run(
            [sys.executable, '-B', '-m', 'opencapture', 'devices'],
            env=environment,
            capture_output=True,
            text=True,
            timeout=20,
        )

        self.assertTrue(entered.exists(), reply.stderr)
        self.assertNotEqual(reply.returncode, 0)
        self.assertIn('discovery timed out', reply.stderr)
        self.assertLess(time.monotonic() - started, 20)
        with capture_host_lock(lock) as acquired:
            self.assertTrue(acquired.is_locked)

    def test_default_launch_and_explicit_serve(self):
        for argv, port in (([], 5000), (['serve', '--port', '5107'], 5107)):
            with (
                self.subTest(argv=argv),
                patch('opencapture.__main__.create_app') as create,
            ):
                main(argv)
                create.return_value.run.assert_called_once_with(
                    host='127.0.0.1',
                    port=port,
                    debug=False,
                    use_reloader=False,
                )

    def test_flag_only_invocation_is_rejected(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            main(['--port', '5107'])
