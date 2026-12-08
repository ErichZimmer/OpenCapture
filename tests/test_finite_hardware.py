import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import yaml
from test_capture_adapters import SerialFixture
from test_experiment import experiment_document

from opencapture.__main__ import main
from opencapture.acquisition.controller import AcquisitionController, StreamEvent
from opencapture.acquisition.hardware import HardwareDevices
from opencapture.acquisition.sequence import synchronizer_config
from opencapture.acquisition.simulated import SimulatedDevices
from opencapture.adapters.discovery import DeviceInventory
from fixtures.camera_bench import PatternCamera
from opencapture.adapters.opensync import (
    MAX_SCPI_REPLY_BYTES,
    OpenSyncAdapter,
    exchange_scpi,
    pulse_settings,
)
from opencapture.app import create_app
from opencapture.experiment import load_experiment
from opencapture.host import capture_host_lock
from opencapture.projects.store import SAMPLES, read_record
from opencapture.validation import ProjectError


class FirmwarePort(SerialFixture):
    def __init__(self, overrides=None):
        super().__init__()
        self.values['*IDN'] = 'OpenPIV,OpenSync,XYZ,2'
        self.is_open = True
        self.overrides = overrides or {}

    def write(self, data):
        command = data.decode('ascii').split(';', 1)[0]
        if command in self.overrides:
            self.history.append(command)
            self.response = self.overrides[command]
            return

        if command.endswith((':STAT 0', ':STAT 1')):
            self.history.append(command)
            name, setting = command.split()
            self.values[name] = setting
            self.response = b'0,"No error"\r\n'
        else:
            super().write(data)

    def close(self):
        self.is_open = False


class FiniteHardwareTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.document = experiment_document()
        self.document['destination'] = {'root': 'projects', 'folder': ''}
        self.document['opensync']['device'] = 'opensync:XYZ'
        self.document['capture'].update(samples=2, repetition_frequency_hz=5)
        self.devices = [{
            'id': 'opensync:XYZ',
            'identity': 'OpenPIV,OpenSync,XYZ,2',
            'port': 'COM17',
        }]
        self.scan = patch(
            'opencapture.adapters.opensync.scan_opensync',
            return_value=(self.devices, []),
        ).start()
        self.addCleanup(patch.stopall)

    def plan(self):
        path = self.root / 'plan.yaml'
        path.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(path, {'projects': self.root}).as_dict()

    def apply(self, port, log):
        with patch('opencapture.adapters.opensync.Serial', return_value=port) as connect:
            devices = HardwareDevices('opensync:XYZ', log, adapter_class=OpenSyncAdapter)
            connect.assert_called_once_with('COM17', baudrate=19200, timeout=0.75, write_timeout=0.75)
            with patch(
                'opencapture.acquisition.hardware.selected_camera',
                return_value=PatternCamera,
            ):
                devices.apply_idle(self.plan())

    def test_finite_pulse_commands_acknowledged_for_all_modes(self):
        for mode, camera_edges, light_pulses in (
            ('double_exposure_ab', 2, 2),
            ('autocorrelation', 1, 2),
            ('single_exposure', 1, 1),
        ):
            with self.subTest(mode=mode):
                self.document['capture']['mode'] = mode
                if mode == 'autocorrelation':
                    self.document['capture']['interframe_us'] = 60
                port = FirmwarePort()
                log = []
                self.apply(port, log)

                period = next(
                    row for row in log if row['command'] == ':PULS0:PER 200000US'
                )
                self.assertEqual(period['acknowledgement'], '0,"No error"')
                self.assertEqual(period['raw'], ['0,"No error"'])
                self.assertFalse(any(
                    command.startswith(':PULS') and command.endswith('?')
                    for command in port.history
                ))
                self.assertEqual(log[0]['reply'], self.devices[0]['identity'])
                self.assertEqual(port.values[':PULS0:BCO'], '2')
                for channel, count in ((1, light_pulses), (2, camera_edges)):
                    self.assertEqual(port.values[f':PULS{channel}:BUF'].split(',').count('ON'), count)
                    self.assertEqual(port.values[f':PULS{channel}:BCO'], '2')

                self.assertNotIn(':DEV:START', port.history)
                self.assertNotIn(':DEV:STOP', port.history)
                self.assertFalse(port.is_open)

    def test_gate_controls_only_selected_outputs(self):
        sync = self.document['opensync']
        sync.update(
            trigger_voltages=[5.0],
            gate_voltages=[3.3],
            output_levels=['LVTTL', 'TTL'] + ['LVTTL'] * 6,
        )
        for polarity, checked, expected in (
            ('active-high', None, 'HIGH'),
            ('active-high', True, 'HIGH'),
            ('active-low', True, 'LOW'),
            ('active-low', False, None),
            ('disabled', True, None),
        ):
            with self.subTest(polarity=polarity, checked=checked):
                sync.update(gate=[polarity], gated=[checked] + [False] * 7)
                sequence = self.plan()['sequence']
                clock = sequence['clock_params']
                self.assertEqual(clock['trigger_voltages'], [5.0])
                self.assertEqual(clock['gate_voltages'], [3.3])

                port = FirmwarePort()
                self.apply(port, [])
                values = port.values
                mode = 'CHAN' if expected else 'DIS'
                self.assertEqual(values[':PULS0:GAT:MOD'], mode)
                channel_commands = [
                    name for name in values if ':CGAT:' in name
                ]
                if expected:
                    self.assertEqual(values[':PULS1:CGAT:MOD'], 'OUTP')
                    self.assertEqual(values[':PULS1:CGAT:LOG'], expected)
                    self.assertEqual(values[':PULS2:CGAT:MOD'], 'DIS')
                    self.assertLess(
                        port.history.index(':PULS0:GAT:MOD CHAN'),
                        port.history.index(':PULS1:CGAT:MOD OUTP'),
                    )
                else:
                    self.assertEqual(channel_commands, [])

                self.assertEqual(values[':PULS1:OUTP:LEV'], 'LVTTL')
                self.assertEqual(values[':PULS2:OUTP:LEV'], 'TTL')
                self.assertIn('ON', values[':PULS2:BUF'])
                self.assertFalse(any(
                    ':TRIG:LEV' in name or ':GAT:LEV' in name
                    for name in values
                ))

    def test_only_undefined_output_level_is_optional(self):
        command = ':PULS1:OUTP:LEV LVT'
        log = []
        port = FirmwarePort({command: b'-113,"Undefined header"\r\n'})
        self.apply(port, log)
        rejected = next(row for row in log if row['command'] == command)
        self.assertIn('Channel 1 output level was not applied', rejected['warning'])
        self.assertEqual(rejected['raw'], ['-113,"Undefined header"'])
        self.assertIn(':PULS1:BUF', port.values)

        for reply in (b'-222,"Invalid value"\r\n', b'-221,"Busy"\r\n', b''):
            port = FirmwarePort({command: reply})
            with self.assertRaisesRegex(RuntimeError, 'OUTP:LEV'):
                self.apply(port, [])
            self.assertNotIn(':DEV:START', port.history)

    def test_stop_aborts_armed_or_running_sequence_once(self):
        class AbortingPort(FirmwarePort):
            def write(self, data):
                super().write(data)
                if data.startswith(b':DEV:STOP;'):
                    self.values[':DEV:STAT'] = 'ABORTING'
                elif self.values[':DEV:STAT'] == 'ABORTING':
                    if not data.startswith(b':DEV:STAT?;'):
                        raise AssertionError('Disarmed before confirmation.')
                    self.values[':DEV:STAT'] = 'ABORTED'

        for running in (False, True):
            with self.subTest(running=running):
                port = AbortingPort()
                with patch(
                    'opencapture.adapters.opensync.Serial',
                    return_value=port,
                ):
                    devices = HardwareDevices(
                        'opensync:XYZ',
                        adapter_class=OpenSyncAdapter,
                    )
                    self.addCleanup(devices.close)
                    devices.program(self.plan())
                    devices.arm_sequence()
                    if running:
                        devices.start()

                    self.assertEqual(devices.stop(), 'ABORTED')
                    devices.stop()
                    devices.disarm_sequence()
                    devices.close()
                    devices.close()

                self.assertEqual(port.history.count(':DEV:STOP'), 1)
                self.assertEqual(port.history[-1], ':PULS0:STAT 0')
                self.assertFalse(port.is_open)

    def test_failed_port_close_keeps_the_handle_for_retry(self):
        port = FirmwarePort()
        with patch('opencapture.adapters.opensync.Serial', return_value=port):
            devices = HardwareDevices(
                'opensync:XYZ',
                adapter_class=OpenSyncAdapter,
            )
            self.addCleanup(devices.close)
            with patch.object(port, 'close', side_effect=OSError('busy')):
                with self.assertRaisesRegex(OSError, 'busy'):
                    devices.close()

            self.assertTrue(port.is_open)
            devices.close()
            self.assertFalse(port.is_open)

    def test_failed_handshake_keeps_host_until_port_cleanup_succeeds(self):
        roots = {'projects': self.root}
        self.plan()
        plan = load_experiment(self.root / 'plan.yaml', roots)
        controller = AcquisitionController(
            roots,
            partial(HardwareDevices, adapter_class=OpenSyncAdapter),
            self.root / 'capture.lock',
            capture_source='hardware',
        )
        port = FirmwarePort({':SYST:COMM:VERS?': b'incomplete'})
        token = str(uuid4())
        with (
            patch('opencapture.adapters.opensync.Serial', return_value=port),
            patch.object(port, 'close', side_effect=OSError('port busy')),
        ):
            controller.start(token, plan)
            result = controller.wait(token)
            self.assertEqual(result.outcome, 'failure')
            self.assertTrue(result.cleanup_required)
            self.assertTrue(controller.host.is_locked)
            self.assertIn('Incomplete OpenSync reply', ' '.join(result.faults))
            self.assertIn('port busy', ' '.join(result.faults))
            with self.assertRaisesRegex(ProjectError, 'port busy'):
                controller.retry_cleanup(token)

        controller.retry_cleanup(token)
        self.assertFalse(port.is_open)
        self.assertFalse(controller.host.is_locked)
        self.assertFalse(controller.snapshot(token).cleanup_required)
        self.assertNotIn(':DEV:STOP', port.history)

    def test_unterminated_scpi_replies_preserve_partial_bytes_and_release_port(self):
        for slow in (False, True):
            with self.subTest(slow=slow):
                elapsed = 0

                def next_byte(size):
                    nonlocal elapsed
                    self.assertEqual(size, 1)
                    if slow:
                        elapsed += 0.25
                    return b'x'

                port = FirmwarePort()
                log = []
                with (
                    patch.object(port, 'read', side_effect=next_byte),
                    patch('opencapture.adapters.opensync.time.monotonic', lambda: elapsed),
                    patch('opencapture.adapters.opensync.Serial', return_value=port),
                    self.assertRaisesRegex(RuntimeError, 'Incomplete'),
                ):
                    HardwareDevices('opensync:XYZ', log, adapter_class=OpenSyncAdapter)

                expected = 6 if slow else MAX_SCPI_REPLY_BYTES
                self.assertEqual(log[0]['raw'], ['x' * expected])
                self.assertFalse(port.is_open)
                self.assertEqual(port.history, ['*IDN?'])

    def test_split_query_and_ack_preserve_both_raw_lines(self):
        port = FirmwarePort({'*IDN?': b'identity\r\n0,"OK"\r\n'})
        log = []
        self.assertEqual(exchange_scpi(port, '*IDN?', log), 'identity')
        self.assertEqual(log[0]['raw'], ['identity', '0,"OK"'])

    def test_cleanup_reopens_only_the_owned_identity_on_its_new_port(self):
        stale = FirmwarePort()
        foreign = FirmwarePort()
        replacement = FirmwarePort()
        registry = Mock()
        scan = registry.scan
        self.devices[0].update(id='vendor-device-3', serial='XYZ')
        scan.return_value = (self.devices, [])

        ports = [stale, foreign, replacement]
        with patch('opencapture.adapters.opensync.Serial', side_effect=ports) as connect:
            class BenchAdapter(OpenSyncAdapter):
                scan = registry.scan

            devices = HardwareDevices('COM17', adapter_class=BenchAdapter)
            devices.program(self.plan())
            devices.arm_sequence()
            stale.overrides[':DEV:STAT?'] = b''
            with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
                devices.close()
            self.assertFalse(stale.is_open)
            self.assertTrue(devices.synchronizer.owns_sequence)

            foreign.values['*IDN'] = 'OpenPIV,OpenSync,FOREIGN,2'
            moved = {**self.devices[0], 'port': 'COM24'}
            scan.return_value = ([{**moved, 'identity': foreign.values['*IDN']}], [])
            with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                devices.close()
            self.assertEqual(foreign.history, ['*IDN?'])
            self.assertFalse(foreign.is_open)

            scan.return_value = ([moved], [])
            replacement.values[':DEV:STAT'] = 'RUNNING'
            devices.close()

        addresses = [call.args[0] for call in connect.call_args_list]
        self.assertEqual(addresses, ['COM17', 'COM24', 'COM24'])
        self.assertEqual(replacement.history.count(':DEV:STOP'), 1)
        self.assertEqual(replacement.values[':DEV:STAT'], 'ABORTED')
        self.assertEqual(replacement.values[':PULS0:STAT'], '0')
        self.assertFalse(replacement.is_open)
        self.assertFalse(devices.synchronizer.owns_sequence)
        self.scan.assert_not_called()

    def test_external_delay_anchors_falling_camera_edge_and_flashlamp_lead(self):
        capture = self.document['capture']
        capture.pop('repetition_frequency_hz')
        capture.update(timing='hardware', trigger_delay_us=100, interframe_us=700)
        self.document['cameras'][0]['trigger_edge'] = 'falling'

        sync = self.document['opensync']
        sync['trigger'] = ['rising']
        sync['laser_profile'] = read_record(SAMPLES / 'opensync.json')['laserProfiles'][0]
        sync['outputs'] = [
            'flashlamp-1',
            'q-switch-1',
            'flashlamp-2',
            'q-switch-2',
            'camera-7',
        ] + ['unassigned'] * 3
        for oscillator in sync['laser_profile']['oscillators']:
            oscillator.update(fullPowerDelayUs=80, lowPowerDelayUs=80)

        settings = dict(pulse_settings(*synchronizer_config(self.plan())))
        camera = settings[':PULS5:BUF'].split(',')
        self.assertEqual(camera[:4], ['OFF', '99US', 'ON', '1US'])
        self.assertEqual(camera[4:8], ['OFF', '399US', 'ON', '1US'])
        self.assertEqual(settings[':PULS1:BUF'].split(',')[:2], ['OFF', '20US'])
        self.assertEqual(settings[':PULS2:BUF'].split(',')[:2], ['OFF', '100US'])

        capture['trigger_delay_us'] = 79
        with self.assertRaisesRegex(ProjectError, 'allow 80'):
            self.plan()

        path = self.root / 'plan.yaml'
        for args in (['validate', str(path)], ['run', str(path), '--simulate']):
            with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                main([*args, '--projects', str(self.root)])
            self.assertIn('allow 80', errors.getvalue())
        self.scan.assert_not_called()

    def test_simulated_stop_before_flashlamp_lead_finishes(self):
        self.document['capture']['interframe_us'] = 700
        sync = self.document['opensync']
        sync['laser_profile'] = read_record(SAMPLES / 'opensync.json')['laserProfiles'][0]
        sync['outputs'] = [
            'flashlamp-1',
            'q-switch-1',
            'flashlamp-2',
            'q-switch-2',
            'camera-7',
        ] + ['unassigned'] * 3
        for oscillator in sync['laser_profile']['oscillators']:
            oscillator.update(fullPowerDelayUs=300, lowPowerDelayUs=300)

        plan = self.plan()
        settings = dict(pulse_settings(*synchronizer_config(plan)))
        self.assertTrue(settings[':PULS5:BUF'].startswith('OFF,300US,ON,1US'))
        clock = Mock(return_value=0.0)
        devices = SimulatedDevices('fixture', clock=clock)
        devices.program(plan)
        camera = devices.open_camera(plan['cameras'][0])
        camera.arm()
        devices.start()
        self.assertEqual(devices.status(), 'ARMING')

        clock.return_value = 0.0001
        devices.stop()
        camera.finish()
        self.assertEqual(devices.edges, 0)
        self.assertEqual(devices.illuminated, 0)
        self.assertIs(camera.read(), StreamEvent.DRAINED)

    def test_stop_during_slow_setting_acknowledgement_skips_later_settings(self):
        entered = threading.Event()
        release = threading.Event()
        port = FirmwarePort()
        write = port.write

        def slow_acknowledgement(data):
            write(data)
            if data.startswith(b':PULS0:PER '):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('Timed out waiting for the stop intent.')

        roots = {'projects': self.root}
        self.plan()
        plan = load_experiment(self.root / 'plan.yaml', roots)
        controller = AcquisitionController(roots, partial(HardwareDevices, adapter_class=OpenSyncAdapter), self.root / 'capture.lock')
        with (
            patch.object(port, 'write', slow_acknowledgement),
            patch('opencapture.adapters.opensync.Serial', return_value=port),
        ):
            controller.start('slow-program', plan)
            try:
                self.assertTrue(entered.wait(8))
                controller.stop('slow-program')
            finally:
                release.set()
                snapshot = controller.wait('slow-program')

        self.assertEqual(snapshot.outcome, 'abort', snapshot.faults)
        self.assertNotIn(':PULS0:BCO 2', port.history)
        self.assertNotIn(':DEV:START', port.history)
        self.assertEqual(port.values[':PULS0:STAT'], '0')
        self.assertFalse(controller.host.is_locked)

    def test_physical_cli_rejects_a_port_only_plan_before_discovery(self):
        self.document['opensync']['device'] = 'COM17'
        self.plan()
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            main(['run', str(self.root / 'plan.yaml'), '--projects', str(self.root)])

        self.assertIn('opensync:<serial>', errors.getvalue())
        self.scan.assert_not_called()
        self.assertEqual(list(self.root.rglob('experiment.yaml')), [])

    def test_cli_recovers_owned_sync_on_replacement_port(self):
        first = FirmwarePort()
        moved = FirmwarePort()
        moved.values[':DEV:STAT'] = 'RUNNING'
        move = self.devices[0] | {'port': 'COM23'}
        foreign = {
            'id': 'opensync:SECOND',
            'serial': 'SECOND',
            'identity': 'OpenPIV,OpenSync,SECOND,2',
            'port': 'COM17',
        }
        scans = 0
        competing = []

        def swap_ports():
            nonlocal scans
            scans += 1
            if scans == 1:
                return self.devices, []
            if scans == 2:
                return [foreign], []

            # Probe ownership from a separate CLI after the failed retry.
            command = [
                sys.executable,
                '-B',
                '-m',
                'opencapture',
                'run',
                str(self.root / 'plan.yaml'),
                '--simulate',
                '--projects',
                str(self.root),
            ]
            attempt = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=20,
            )
            competing.append(attempt)
            return [foreign, move], []

        self.scan.side_effect = swap_ports
        write = first.write

        def disconnect(data):
            write(data)
            if data.startswith(b':PULS0:PER '):
                first.overrides[':DEV:STAT?'] = b''
                first.response = b''

        self.plan()
        with (
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'host.lock')),
            patch.object(first, 'write', disconnect),
            patch('opencapture.adapters.opensync.Serial', side_effect=[first, moved]) as connect,
            patch('opencapture.adapters.registry.AdapterRegistry.installed', return_value=None),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            result = main(['run', str(self.root / 'plan.yaml'), '--projects', str(self.root)])

        self.assertEqual(result, 1)
        self.assertEqual(len(competing), 1)
        self.assertNotEqual(competing[0].returncode, 0)
        self.assertIn('capture host is busy', competing[0].stderr)
        self.assertEqual([call.args[0] for call in connect.call_args_list], ['COM17', 'COM23'])
        self.assertEqual(moved.history.count(':DEV:STOP'), 1)
        self.assertEqual(moved.values[':PULS0:STAT'], '0')
        self.assertFalse(moved.is_open)

        (report_path,) = self.root.rglob('run.yaml')
        report = yaml.safe_load(report_path.read_bytes())
        self.assertEqual(report['outcome'], 'failure')
        self.assertTrue(report['terminal_confirmed'])
        self.assertEqual(report['last_device_status'], 'ABORTED')
        last = report['synchronizer_apply'][-1]
        self.assertEqual((last['command'], last['acknowledgement']), (':PULS0:STAT 0', '0,"No error"'))

        frozen = report_path.with_name('experiment.yaml')
        plan = yaml.safe_load(frozen.read_bytes())
        self.assertEqual(plan['opensync']['device'], 'opensync:XYZ')

        self.scan.side_effect = None
        self.scan.return_value = [foreign, move], []
        replay = FirmwarePort()
        replay.values[':DEV:STAT'] = 'PROGRAM FAILURE'
        with (
            patch('opencapture.adapters.opensync.Serial', return_value=replay) as reconnect,
            patch('opencapture.adapters.registry.AdapterRegistry.installed', return_value=None),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            result = main(['run', str(frozen), '--projects', str(self.root)])

        self.assertEqual(result, 1)
        self.assertEqual(reconnect.call_args.args[0], 'COM23')
        self.assertEqual(replay.history[0], '*IDN?')
        self.assertNotIn(':DEV:START', replay.history)

    def test_explicit_diode_energy_is_rejected_during_plan_validation(self):
        for energy in (0, 100):
            with self.subTest(energy=energy):
                self.document['capture']['pulse_energy_percent'] = energy
                with self.assertRaisesRegex(ProjectError, 'use pulse duration'):
                    self.plan()

        self.scan.assert_not_called()

    def test_legacy_diode_snapshot_replays_the_frozen_waveform(self):
        plan = self.plan()
        plan['capture']['pulse_energy_percent'] = 25
        path = self.root / 'experiment.yaml'
        path.write_text(yaml.safe_dump(plan), encoding='utf-8')
        loaded = load_experiment(path, {'projects': self.root}).as_dict()
        self.assertEqual(loaded['sequence'], plan['sequence'])
        self.assertNotIn('pulse_energy_percent', loaded['capture'])

        plan['sequence']['events_per_sample'][1]['illumination_duration_us'] = 5
        path.write_text(yaml.safe_dump(plan), encoding='utf-8')
        with self.assertRaisesRegex(ProjectError, 'recorded diode waveform'):
            load_experiment(path, {'projects': self.root})

    def test_rejected_or_missing_acknowledgement_prevents_start(self):
        command = ':PULS0:PER 200000US'
        for reply in (b'-222,"Data out of range"\r\n', b'-113,"Undefined header"\r\n', b''):
            with self.subTest(reply=reply):
                port = FirmwarePort({command: reply})
                log = []
                with self.assertRaisesRegex(RuntimeError, ':PULS0:PER'):
                    self.apply(port, log)

                period = next(row for row in log if row['command'] == command)
                self.assertEqual(period['raw'], [reply.decode().strip()])
                self.assertNotIn(':DEV:START', port.history)
                self.assertFalse(port.is_open)

    def test_refuse_changed_identity_and_busy_sync(self):
        for command, answer in (
            ('*IDN?', b'OpenPIV,OpenSync,OTHER,2;0,"No error"\r\n'),
            (':DEV:STAT?', b'RUNNING;0,"No error"\r\n'),
        ):
            with self.subTest(command=command):
                port = FirmwarePort({command: answer})
                with self.assertRaises(RuntimeError):
                    self.apply(port, [])
                self.assertFalse(any(cmd.startswith(':PULS') for cmd in port.history))
                self.assertFalse(port.is_open)

    def hardware_project(self):
        options = {
            'profile_root': self.root / 'profiles',
            'capture_lock': self.root / 'host.lock',
        }
        projects = self.root / 'projects'
        demo = create_app(projects, demo=True, **options).test_client()
        url = '/api/projects/jet-experiment'
        workspace = demo.get(url).get_json()
        folder = Path(workspace['projectPath'])
        catalog = folder / 'opensync.json'
        definitions = json.loads(catalog.read_bytes())
        definitions['devices'][0]['serial'] = 'XYZ'
        catalog.write_text(json.dumps(definitions), encoding='utf-8')

        settings = workspace['project']['acquisition']
        settings.update(mode='single_exposure', sampleCount=2)
        saved = demo.put(
            url + '/acquisition',
            json={'revision': workspace['project']['revision'], 'acquisition': settings},
        ).get_json()
        registry = Mock()
        registry.scan.return_value = (self.devices, [])

        class BenchAdapter(OpenSyncAdapter):
            scan = registry.scan

        registry.synchronizer.return_value = BenchAdapter
        registry.catalog.return_value = {
            'revision': 1,
            'adapters': [
                {'id': 'opensync', 'name': 'OpenSync'},
                {'id': 'genicam', 'name': 'GenICam'},
            ],
        }
        sync_module = SimpleNamespace(synchronizer_adapter=BenchAdapter)
        class BenchCamera(PatternCamera):
            scan = Mock(return_value=([], []))
            producer_paths = Mock(return_value=[])

        camera_module = SimpleNamespace(camera_adapter=BenchCamera)
        registry.camera.return_value = BenchCamera
        registry.load.side_effect = {
            'opensync': sync_module, 'genicam': camera_module,
        }.__getitem__
        inventory = DeviceInventory(options['capture_lock'], registry)
        client = create_app(projects, inventory=inventory, **options).test_client()
        body = {'revision': saved['project']['revision']}
        return client, url, body, catalog, definitions, registry

    def test_profile_save_and_workspace_reload_with_empty_inventory(self):
        client, url, _, _, definitions, registry = self.hardware_project()
        registry.scan.return_value = ([], [])
        profile = definitions['cameraProfiles'][0].copy()
        identifier = profile.pop('id')
        profile['triggerInput'] = 3
        library = client.get('/api/profiles').get_json()
        saved = client.put(
            f'/api/profiles/cameraProfiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(saved.status_code, 200, saved.data)

        response = client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        workspace = response.get_json()
        profiles = workspace['opensync']['cameraProfiles']
        current = next(row for row in profiles if row['id'] == identifier)
        self.assertEqual(current['triggerInput'], 3)
        self.assertEqual(workspace['profileRevision'], saved.json['revision'])
        registry.scan.assert_not_called()
        registry.camera.return_value.scan.assert_not_called()

    def test_browser_apply_and_run_report_rejected_period_without_start(self):
        client, url, body, catalog, definitions, registry = self.hardware_project()
        override = {':PULS0:PER 1000000US': b'-222,"Data out of range"\r\n'}
        ports = [FirmwarePort(override), FirmwarePort(override)]

        profile = definitions['cameraProfiles'][0].copy()
        del profile['triggerInput']
        endpoint = '/api/profiles/cameraProfiles/' + profile.pop('id')
        library = client.get('/api/profiles').get_json()
        saved = client.put(endpoint, json={
            'revision': library['revision'],
            'profile': profile,
        }).get_json()
        missing = client.post(url + '/capture/' + str(uuid4()), json=body)
        self.assertEqual(missing.status_code, 422)
        self.assertIn('Choose Trigger input', missing.get_json()['error'])
        client.put(endpoint, json={
            'revision': saved['revision'],
            'profile': {**profile, 'triggerInput': 3},
        })

        with patch('opencapture.adapters.opensync.Serial', side_effect=ports):
            applied = client.post(url + '/capture/apply', json=body).get_json()
            self.assertFalse(applied['ready'])
            actual = next(
                row for row in applied['commands']
                if row['command'] == ':PULS0:PER 1000000US'
            )
            self.assertEqual(actual['acknowledgement'], '-222,"Data out of range"')
            self.assertEqual(actual['raw'], ['-222,"Data out of range"'])
            self.assertEqual(client.get(url + '/capture/current').get_json(), {})

            run_url = url + '/capture/' + str(uuid4())
            self.assertEqual(client.post(run_url, json=body).status_code, 201)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                status = client.get(run_url).get_json()
                if status['state'] == 'Finalized':
                    break
                time.sleep(0.03)

        self.assertEqual(status['outcome'], 'failure', status)
        self.assertTrue(any('Data out of range' in fault for fault in status['faults']))
        self.scan.assert_not_called()
        self.assertGreaterEqual(registry.scan.call_count, 2)
        for port in ports:
            self.assertNotIn(':DEV:START', port.history)
            self.assertFalse(port.is_open)

        report = yaml.safe_load((Path(status['output_directory']) / 'run.yaml').read_bytes())
        self.assertIn(actual, report['synchronizer_apply'])

    def test_failed_initial_handshake_records_raw_version_and_identity(self):
        self.plan()
        port = FirmwarePort({':SYST:COMM:VERS?': b'partial version'})
        args = ['run', str(self.root / 'plan.yaml'), '--projects', str(self.root)]
        with (
            patch('opencapture.adapters.opensync.Serial', return_value=port),
            patch('opencapture.adapters.registry.AdapterRegistry.installed', return_value=None),
            patch.dict(os.environ, OPENCAPTURE_HOST_LOCK=str(self.root / 'lock')),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(args), 1)

        (path,) = self.root.rglob('run.yaml')
        report = yaml.safe_load(path.read_bytes())
        log = report['synchronizer_apply']
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(log[0]['reply'], self.devices[0]['identity'])
        self.assertEqual(log[-1]['command'], ':SYST:COMM:VERS?')
        self.assertEqual(log[-1]['raw'], ['partial version'])
        self.assertIn('Incomplete', log[-1]['error'])
        self.assertFalse(port.is_open)

    def test_devices_refresh_deadline_preserves_cache_and_capture_lock(self):
        client, url, body, _, _, registry = self.hardware_project()
        pico = self.devices[0] | {'serial': 'XYZ', 'name': 'OpenSync', 'connected': True}
        scanner = registry.synchronizer.return_value
        scanner.scan.return_value = ([pico], [])
        camera = {
            'id': 'gentl:Basler:S123',
            'vendor': 'Basler',
            'model': 'ace',
            'name': 'Basler ace',
            'serial': 'S123',
            'connection': 'USB3',
            'port': 'USB',
        }
        cameras = registry.load('genicam')
        cameras.camera_adapter.scan.return_value = ([camera], [])
        registry.load.side_effect = {'opensync': SimpleNamespace(synchronizer_adapter=scanner), 'genicam': cameras}.__getitem__
        devices_url = url + '/devices'
        assignment = {
            'deviceId': camera['id'],
            'slot': 'cam0',
            'profileId': 'camera-a2a1920-160umbas',
        }

        def refresh():
            return client.get(devices_url)

        def save():
            return client.put(url + '/cameras', json={**body, 'cameras': [assignment]})

        self.assertEqual(refresh().status_code, 200)
        release = threading.Semaphore(0)

        def scan():
            if not release.acquire(timeout=8):
                raise TimeoutError('Fixture scan was never released.')
            return [pico | {'firmware': f'scan-{scanner.scan.call_count}'}], []

        scanner.scan.side_effect = scan
        capture = create_app(
            self.root / 'projects',
            profile_root=self.root / 'profiles',
            capture_lock=self.root / 'host.lock',
            demo=True,
        ).test_client()
        with patch('opencapture.adapters.discovery.DISCOVERY_TIMEOUT', 0.1):
            try:
                reply = client.get(devices_url)
                self.assertEqual(reply.status_code, 503)
                self.assertIn('still pending', reply.get_json()['error'])
                cached = client.get('/api/adapters').get_json()
                self.assertEqual(cached['devices'], [pico | {'adapter': 'opensync'}])
                self.assertEqual(client.get(devices_url).status_code, 503)
                self.assertEqual(scanner.scan.call_count, 2)

                busy = capture.post(url + '/capture/' + str(uuid4()), json=body)
                self.assertEqual(busy.status_code, 409, busy.data)
            finally:
                release.release()

            for count, request in ((2, refresh), (3, save)):
                if request is save:
                    self.assertEqual(save().status_code, 503)
                    release.release()

                # Wait for the completed inventory to be visible in the
                # cache before issuing the operator's next forced refresh.
                expected = f'scan-{count}'
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    cached = client.get('/api/adapters').get_json()
                    if cached['devices'][0].get('firmware') == expected:
                        break
                    time.sleep(0.01)

                self.assertEqual(cached['devices'][0]['firmware'], expected)
                reply = request()
                self.assertEqual(reply.status_code, 200, reply.data)
                self.assertEqual(scanner.scan.call_count, count)

        saved = client.get(url).get_json()['project']
        self.assertEqual(saved['cameras'], [assignment])
        body['revision'] = saved['revision']
        run_url = url + '/capture/' + str(uuid4())
        accepted = capture.post(run_url, json=body)
        self.assertEqual(accepted.status_code, 201, accepted.data)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            run = capture.get(run_url).get_json()
            if run['state'] == 'Finalized':
                break
            time.sleep(0.025)

        self.assertEqual(run['outcome'], 'success', run)

    def test_stop_during_discovery_keeps_ownership_until_late_session_closes(self):
        client, url, body, catalog, definitions, registry = self.hardware_project()
        definitions['cameraProfiles'][0]['triggerInput'] = 3
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        entered = threading.Event()
        release = threading.Event()

        def scan():
            entered.set()
            if not release.wait(15):
                raise TimeoutError('Fixture discovery did not resume.')
            return self.devices, []

        registry.scan.side_effect = scan
        run_url = url + '/capture/' + str(uuid4())
        port = FirmwarePort()
        with patch('opencapture.adapters.opensync.Serial', return_value=port):
            self.assertEqual(client.post(run_url, json=body).status_code, 201)
            try:
                self.assertTrue(entered.wait(8))
                stop = client.post(run_url + '/stop', json={})
                self.assertTrue(stop.get_json()['stop_requested'])
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    snapshot = client.get(run_url).get_json()
                    if snapshot['state'] == 'Finalized':
                        break
                    time.sleep(0.025)

                self.assertEqual(snapshot['state'], 'Finalized')
                self.assertTrue(snapshot['cleanup_required'])
                other = client.post(url + '/capture/' + str(uuid4()), json=body)
                self.assertEqual(other.status_code, 409)
            finally:
                release.set()
                closed = client.post(run_url + '/stop', json={}).get_json()

        self.assertFalse(closed['cleanup_required'])
        self.assertFalse(port.is_open)
        self.assertNotIn(':DEV:START', port.history)
        folder = Path(closed['output_directory'])
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['synchronizer_apply'][0]['reply'], self.devices[0]['identity'])

    def test_single_camera_external_samples_can_be_programmed(self):
        client, url, body, catalog, definitions, _ = self.hardware_project()
        definitions['cameraProfiles'][0]['triggerInput'] = 1
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        path = catalog.with_name('project.json')
        project = json.loads(path.read_bytes())
        project['synchronizer']['trigger'] = 'rising'
        project['acquisition'].update(triggerMode='triggered', triggerDelayUs=500)
        ports = []

        def connect(*args, **kwargs):
            port = FirmwarePort()
            ports.append(port)
            return port

        with patch('opencapture.adapters.opensync.Serial', side_effect=connect):
            for mode in ('single_exposure', 'autocorrelation', 'double_exposure_ab'):
                with self.subTest(mode=mode):
                    spacing = 100 if mode == 'double_exposure_ab' else 50
                    project['acquisition'].update(mode=mode, interframeUs=spacing)
                    path.write_text(json.dumps(project), encoding='utf-8')
                    result = client.post(url + '/capture/apply', json=body).get_json()
                    self.assertTrue(result['ready'], result)

        for port in ports:
            self.assertNotIn(':DEV:START', port.history)
            self.assertIn(':PULS0:TRIG:MOD TRIG', port.history)
            self.assertFalse(port.is_open)

    def test_saving_an_identified_legacy_port_pins_the_project_serial(self):
        client, url, body, catalog, definitions, registry = self.hardware_project()
        saved = definitions['devices'][0]
        del saved['serial']
        saved['port'] = 'COM17'
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        record = self.devices[0] | {'serial': 'XYZ', 'name': 'OpenSync', 'connected': True}

        registry.scan.return_value = ([record], [])
        result = client.get(url + '/devices').get_json()
        assignment = result['project']['synchronizer']
        payload = {**body, 'synchronizer': assignment}
        response = client.put(url + '/synchronizer', json=payload)
        self.assertEqual(response.status_code, 200, response.data)
        persisted = response.get_json()['project']['setupRecords']['devices']
        selected = next(row for row in persisted if row['id'] == assignment['deviceId'])
        self.assertEqual(selected['serial'], 'XYZ')

        record['port'] = 'COM24'
        refreshed = client.get(url + '/devices').get_json()
        devices = refreshed['opensync']['devices']
        current = next(row for row in devices if row['id'] == selected['id'])
        self.assertTrue(current['connected'])
        self.assertEqual(current['port'], 'COM24')

    def test_apply_and_start_require_saved_identity_across_port_swap(self):
        client, url, body, catalog, definitions, registry = self.hardware_project()
        device = definitions['devices'][0]
        device.pop('serial')
        device['port'] = 'COM17'
        definitions['cameraProfiles'][0]['triggerInput'] = 3
        catalog.write_text(json.dumps(definitions), encoding='utf-8')

        scan = registry.scan
        pico = self.devices[0] | {'serial': 'XYZ'}
        other = {
            'id': 'opensync:OTHER',
            'identity': 'OpenPIV,OpenSync,OTHER,2',
            'serial': 'OTHER',
            'port': 'COM24',
        }
        scan.return_value = ([pico, other], [])
        with patch('opencapture.adapters.opensync.Serial') as connect:
            reply = client.post(url + '/capture/apply', json=body)
            self.assertEqual(reply.status_code, 422)
            self.assertIn('save the identified OpenSync', reply.get_json()['error'])
            pico['port'], other['port'] = other['port'], pico['port']
            run = url + '/capture/' + str(uuid4())
            reply = client.post(run, json=body)
            self.assertEqual(reply.status_code, 422)
            connect.assert_not_called()

        device['serial'] = 'XYZ'
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        with patch('opencapture.adapters.opensync.Serial', return_value=FirmwarePort()) as connect:
            reply = client.post(url + '/capture/apply', json=body)
            self.assertTrue(reply.get_json()['ready'], reply.data)
            self.assertEqual(connect.call_args.args[0], 'COM24')

        pico['port'], other['port'] = other['port'], pico['port']
        rejected = FirmwarePort({':PULS0:PER 1000000US': b'-222,"Data out of range"\r\n'})
        with patch('opencapture.adapters.opensync.Serial', return_value=rejected) as connect:
            response = client.post(url + '/capture/' + str(uuid4()), json=body)
            self.assertEqual(response.status_code, 201)
            active_url = url + '/capture/' + response.get_json()['run_id']
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                status = client.get(active_url).get_json()
                if status['state'] == 'Finalized':
                    break
                time.sleep(0.025)

            self.assertEqual(status['outcome'], 'failure', status)
            self.assertIn('Data out of range', ' '.join(status['faults']))
            self.assertEqual(connect.call_args.args[0], 'COM17')
            self.assertNotIn(':DEV:START', rejected.history)

    def test_apply_deadline_closes_late_connection_before_releasing_host(self):
        client, url, body, catalog, definitions, registry = self.hardware_project()
        definitions['cameraProfiles'][0]['triggerInput'] = 3
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        capture = url + '/capture'
        resume = threading.Event()
        port = FirmwarePort()

        def wait_for_scan():
            if not resume.wait(10):
                raise RuntimeError('Test did not release the OpenSync scan.')
            return self.devices, []

        registry.scan.side_effect = wait_for_scan
        with (
            patch('opencapture.adapters.opensync.Serial', return_value=port),
            patch('opencapture.acquisition.api.APPLY_CONNECT_TIMEOUT', 0.1),
            patch('opencapture.acquisition.api.APPLY_CLEANUP_TIMEOUT', 0.2),
        ):
            try:
                result = client.post(capture + '/apply', json=body).get_json()
                self.assertFalse(result['ready'])
                self.assertIn('connection timed out', result['error'])
                self.assertTrue(result['cleanup_required'])
                current = client.get(capture + '/current').get_json()
                self.assertTrue(current['apply_cleanup_required'])
                self.assertEqual(client.post(capture + '/apply/cleanup', json={}).status_code, 409)
                busy = client.post(capture + '/' + str(uuid4()), json=body)
                self.assertEqual(busy.status_code, 409, busy.data)
            finally:
                resume.set()
                closed = client.post(capture + '/apply/cleanup', json={})
                self.assertEqual(closed.status_code, 204, closed.data)

        self.assertEqual(port.history, ['*IDN?', ':SYST:FIRM:VERS?', ':SYST:COMM:VERS?'])
        self.assertFalse(port.is_open)
        self.assertNotIn('apply_cleanup_required', client.get(capture + '/current').get_json())
        with capture_host_lock(self.root / 'host.lock'):
            self.assertEqual(registry.scan.call_count, 1)

    def test_apply_can_retry_closing_an_unidentified_port(self):
        client, url, body, _, _, _ = self.hardware_project()
        capture = url + '/capture'
        port = FirmwarePort()
        port.values['*IDN'] = 'OpenPIV,OpenSync,OTHER,2'

        with (
            patch('opencapture.adapters.opensync.Serial', return_value=port),
            patch.object(port, 'close', side_effect=OSError('port busy')),
        ):
            result = client.post(capture + '/apply', json=body).get_json()
            self.assertFalse(result['ready'])
            self.assertTrue(result['cleanup_required'])
            self.assertIn('identity changed', result['error'])
            self.assertIn('port busy', result['error'])

        cleanup = client.post(capture + '/apply/cleanup', json={})
        self.assertEqual(cleanup.status_code, 204)
        self.assertEqual(port.history, ['*IDN?'])
        self.assertFalse(port.is_open)

    def test_failed_apply_holds_lock_until_same_pico_can_be_disarmed(self):
        client, url, body, _, _, registry = self.hardware_project()
        stale = FirmwarePort()
        moved = FirmwarePort()
        moved.values[':DEV:STAT'] = 'RUNNING'
        write = stale.write

        def physical_start(data):
            write(data)
            if data.startswith(b':PULS0:STAT 0;'):
                stale.values[':DEV:STAT'] = 'RUNNING'

        with (
            patch.object(stale, 'write', physical_start),
            patch('opencapture.adapters.opensync.Serial', side_effect=[stale, moved]),
        ):
            applied = client.post(url + '/capture/apply', json=body).get_json()
            self.assertFalse(applied['ready'])
            self.assertTrue(applied['cleanup_required'])
            reconnected = client.application.test_client()
            current = url + '/capture/current'
            self.assertTrue(reconnected.get(current).get_json()['apply_cleanup_required'])
            foreign = reconnected.get('/api/projects/another/capture/current').get_json()
            self.assertNotIn('apply_cleanup_required', foreign)

            lock = capture_host_lock(self.root / 'host.lock')
            with self.assertRaises(TimeoutError):
                lock.acquire()

            registry.scan.return_value = (
                [self.devices[0] | {'id': 'relocated', 'serial': 'XYZ', 'port': 'COM24'}],
                [],
            )
            cleanup = reconnected.post(url + '/capture/apply/cleanup', json={})
            self.assertEqual(cleanup.status_code, 204, cleanup.data)
            self.assertNotIn('apply_cleanup_required', reconnected.get(current).get_json())

        self.assertEqual(moved.history.count(':DEV:STOP'), 1)
        self.assertEqual(moved.values[':PULS0:STAT'], '0')
        with lock:
            self.assertTrue(lock.is_locked)
