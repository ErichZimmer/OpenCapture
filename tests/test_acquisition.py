import copy
import csv
import io
import json
import multiprocessing
import os
import signal
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import FrozenInstanceError, replace
from functools import partial
from multiprocessing.util import Finalize
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
import yaml
from PIL import Image

from opencapture import acquisition
from opencapture.acquisition import AcquisitionController, Frame, StreamEvent, _serve_writer
from opencapture.acquisition_hardware import BaslerStream, HardwareDevices
from opencapture.calibration import CalibrationService
from opencapture.dataset import RunDataset, open_dataset_input, read_frame
from opencapture.experiment import load_experiment
from opencapture.opensync_adapter import exchange_scpi
from opencapture.simulated_acquisition import SimulatedDevices
from opencapture.store import SAMPLES, read_record
from opencapture.validation import ProjectError
from tests.test_experiment import experiment_document


class InstrumentedDataset(RunDataset):
    before = None
    after = None

    def save_frame(self, pixels, **identity):
        if self.before:
            self.before(identity)

        path = super().save_frame(pixels, **identity)
        if self.after:
            self.after(identity)
        return path


class PartialIndexDataset(RunDataset):
    failed_identity = ('cam7', 3)

    def save_frame(self, pixels, **identity):
        if (identity['camera_slot'], identity['acquisition_order']) != self.failed_identity:
            return super().save_frame(pixels, **identity)

        open_output = self._run.open_output

        @contextmanager
        def interrupt_append(path, mode, **options):
            with open_output(path, mode, **options) as output:
                if path != 'frames.csv':
                    yield output
                    return

                def write_prefix(record):
                    output.write(record[:8])
                    raise OSError('partial index append')

                interrupted = Mock(wraps=output)
                interrupted.write.side_effect = write_prefix
                interrupted.truncate.side_effect = OSError('volume unavailable')
                yield interrupted

        with patch.object(self._run, 'open_output', interrupt_append):
            return super().save_frame(pixels, **identity)


class DisconnectedReplacementDataset(RunDataset):
    def save_frame(self, pixels, **identity):
        if (identity['camera_slot'], identity['acquisition_order']) != ('cam7', 2):
            return super().save_frame(pixels, **identity)

        if not self.first_exit.is_set():
            self.first_exit.set()
            os._exit(21)

        # The replacement loses its connection between TIFF and CSV publication.
        with patch('opencapture.dataset._write_index_row', side_effect=lambda *_: os._exit(22)):
            return super().save_frame(pixels, **identity)


class StalledMetadataDataset(InstrumentedDataset):
    operation = None

    def __init__(self, *args, **kwargs):
        if self.operation == 'allocation':
            self.entered.set()
            self.release.acquire()

        if self.operation in ('failed_open', 'stalled_open'):
            open_fd = os.open

            def open_run(name, flags, mode=0o777, *, dir_fd=None):
                if dir_fd is not None and str(name).startswith('run_'):
                    if self.operation == 'failed_open':
                        raise OSError('Cannot open newly created directory.')
                    self.entered.set()
                    if not self.release.acquire(timeout=10):
                        raise TimeoutError('The directory open remained blocked.')

                return open_fd(name, flags, mode, dir_fd=dir_fd)

            with patch.object(os, 'open', open_run):
                super().__init__(*args, **kwargs)
            return

        if self.operation in ('stat', 'failed_stat'):
            allocated = False
            handoff = kwargs['on_allocate']
            fstat = os.fstat

            def take_handle(dataset):
                nonlocal allocated
                handoff(dataset)
                allocated = True

            def inspect_descriptor(descriptor):
                if allocated:
                    if self.operation == 'failed_stat':
                        raise OSError('Run directory attributes unavailable.')
                    self.entered.set()
                    self.release.acquire()
                return fstat(descriptor)

            with patch.object(os, 'fstat', inspect_descriptor):
                super().__init__(*args, **{**kwargs, 'on_allocate': take_handle})
            return

        super().__init__(*args, **kwargs)
        if self.operation == 'allocated':
            raise OSError('Allocated directory handle could not be transferred.')

    def initialize_images(self):
        if self.operation == 'images':
            self.entered.set()
            self.release.acquire()

        if self.operation == 'header':
            error = OSError('Cannot create the frame index header.')
            with patch('opencapture.dataset._write_index_row', side_effect=error):
                super().initialize_images()
            return

        super().initialize_images()

    def reconcile_writes(self, outstanding, progress=None):
        if self.operation == 'index':
            self.entered.set()
            self.release.acquire()

        return super().reconcile_writes(outstanding, progress)

    def write_yaml(self, name, document):
        final = document.get('state') == 'Finalized'
        stall_report = self.operation == 'report' and final
        if stall_report or (self.operation == name and not final):
            self.entered.set()
            self.release.acquire()

        super().write_yaml(name, document)
        if final and self.operation == 'published':
            self.entered.set()
            self.release.acquire()


class UnavailableIndex(InstrumentedDataset):
    def reconcile_writes(self, outstanding, progress=None):
        if not self.available.is_set():
            raise OSError('index offline')

        return super().reconcile_writes(outstanding, progress)


class SlowIndexDataset(RunDataset):
    def paced_rows(self, reader):
        for row in reader:
            time.sleep(0.7)
            yield row

    def complete_samples(self, through, progress=None):
        reader = csv.DictReader
        with patch.object(csv, 'DictReader', lambda index: self.paced_rows(reader(index))):
            return super().complete_samples(through, progress)

    def publish_confirmed_index(self, samples, progress=None):
        reader = csv.DictReader

        def read_rows(index):
            for row in self.paced_rows(reader(index)):
                if self.stall:
                    self.release.acquire()
                yield row

        with patch.object(csv, 'DictReader', read_rows):
            return super().publish_confirmed_index(samples, progress)


class SlowAbsentFiles(RunDataset):
    def reconcile_writes(self, outstanding, progress=None):
        open_output = self._run.open_output

        def open_file(relative, mode, **options):
            if mode == 'rb' and Path(relative).suffix == '.tif':
                if self.stall.is_set():
                    self.release.acquire()
                time.sleep(0.7)
            return open_output(relative, mode, **options)

        with patch.object(self._run, 'open_output', open_file):
            return super().reconcile_writes(outstanding, progress)


class StalledTiffDataset(RunDataset):
    def save_frame(self, pixels, **identity):
        def stalled_encode(stream, *args, **kwargs):
            stream.write(b'partial TIFF')
            stream.flush()
            self.entered.set()
            self.release.acquire()

        if self.entered.is_set():
            return super().save_frame(pixels, **identity)

        with patch('opencapture.dataset.iio.imwrite', stalled_encode):
            return super().save_frame(pixels, **identity)


class StalledWriterExit(RunDataset):
    def write_yaml(self, name, document):
        super().write_yaml(name, document)
        if document.get('state') == 'Finalized':
            Finalize(None, stall_exit, (self.entered, self.release), exitpriority=1)


def stall_exit(entered, release):
    entered.set()
    release.acquire()


class LostReportAcknowledgement(RunDataset):
    stale_report = False

    def write_yaml(self, name, document):
        if self.stale_report and document.get('outcome') == 'success':
            document = {**document, 'completed_samples': 0}

        super().write_yaml(name, document)
        if document.get('state') == 'Finalized':
            raise OSError('Final publication acknowledgement lost.')


def bind_test_writer(connection, dataset, dataset_type, settings):
    # Install process-local fault injection in every writer, including one
    # restarted to reconcile a terminated write. The handle stays picklable.
    acquisition.RunDataset = dataset_type
    for name, value in settings.items():
        setattr(dataset_type, name, staticmethod(value) if callable(value) else value)

    _serve_writer(connection, dataset)


def instrument_writer(dataset_type=InstrumentedDataset, **settings):
    initializer = partial(bind_test_writer, dataset_type=dataset_type, settings=settings)
    return patch.object(acquisition, '_serve_writer', initializer)


def gated_write(entered, release, identity):
    entered.set()
    release.wait()


def volume_full(identity):
    raise OSError('volume full')


def fail_third_frame(identity):
    if identity['camera_slot'] == 'cam7' and identity['acquisition_order'] == 3:
        raise OSError('disk full')


def fail_write_then_index(failed, readable, restored, identity):
    if restored.is_set():
        return
    if identity['camera_slot'] == 'cam7' and identity['acquisition_order'] == 3:
        if failed.is_set():
            readable.clear()
        failed.set()
        raise OSError('disk full')


def exit_after_committed_frame(identity):
    if identity['camera_slot'] == 'cam7' and identity['acquisition_order'] == 2:
        os._exit(23)


def stall_first_attempt(entered, release, identity):
    if identity['acquisition_order'] == 1 and not entered.is_set():
        entered.set()
        release.acquire()


def stall_after_first_sample(entered, release, identity):
    if identity['camera_slot'] == 'cam7' and identity['acquisition_order'] == 2:
        entered.set()
        release.acquire()


def wait_for_permit(permit, identity):
    permit.acquire()


def acknowledge_write(written, identity):
    written.release()


def slow_write(identity):
    time.sleep(0.015)


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        (self.root / 'runs').mkdir()
        self.roots = {'projects': self.root}
        self.document = experiment_document()
        self.document['capture']['samples'] = 2
        camera = copy.deepcopy(self.document['cameras'][0])
        self.document['cameras'].append({**camera, 'alias': 'cam0', 'serial': '42'})
        self.document['opensync']['outputs'][2] = 'camera-0'

        self.run_id = str(uuid4())
        self.lock = self.root / 'capture.lock'
        self.sync = SimulatedDevices('COM7', clock=lambda: self.elapsed)
        self.devices = Mock(wraps=self.sync)
        self.devices.open_camera.side_effect = self.open_camera
        self.streams = {}
        self.reads = {}
        self.elapsed = 0
        self.on_tick = None
        self.pause = self.tick
        self.enterContext(patch.object(acquisition, 'monotonic', lambda: self.elapsed))
        self.enterContext(patch.object(acquisition, 'sleep', lambda interval: self.pause(interval)))
        self.processes = multiprocessing.get_context('spawn')
        self.factory = Mock(return_value=self.devices)
        self.controller = AcquisitionController(
            self.roots,
            self.factory,
            self.lock,
            start_timeout=0.1,
            drain_timeout=0.1,
        )

    def open_camera(self, assignment):
        camera = self.sync.open_camera(assignment)
        self.streams[camera.slot] = camera
        if camera.slot in self.reads:
            effect = self.reads[camera.slot]
            read = camera.read
            camera.read = lambda: effect(camera, read)
        return camera

    def tick(self, interval):
        self.elapsed += interval
        if self.on_tick:
            self.on_tick()

    def plan(self):
        path = self.root / 'experiment.yaml'
        path.write_text(yaml.safe_dump(self.document), encoding='utf-8')
        return load_experiment(path, self.roots)

    def capture(self):
        self.controller.start(self.run_id, self.plan())
        return self.results()

    def capture_streams(self):
        # Run real TIFF and index writes on one thread for camera scenarios.
        # Writer faults, process cleanup and CLI tests use the spawned writer.
        class LocalWriter(ThreadPoolExecutor):
            last_index_progress = 0.0

            def close(self, terminate, timeout):
                self.shutdown(cancel_futures=terminate)

        def open_writer(run):
            acquisition._writer_dataset = run.dataset
            run.writer = LocalWriter(max_workers=1)

        with (
            patch.object(acquisition, '_writer_dataset', None, create=True),
            patch.object(acquisition._Run, 'open_writer', open_writer),
        ):
            return self.capture()

    def results(self):
        final = self.controller.wait(self.run_id)
        self.assertEqual(final.state, 'Finalized')
        self.devices.close.assert_called_once()
        self.assertFalse(any(camera.armed for camera in self.streams.values()))
        self.assertFalse(self.controller.host.is_locked)

        folder = Path(final.output_directory)
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['outcome'], final.outcome)
        with (folder / 'frames.csv').open(encoding='utf-8', newline='') as index:
            rows = list(csv.DictReader(index))
        for row in rows:
            pixels = read_frame(folder / row['path'])
            self.assertEqual(pixels[0, 0], int(row['camera_slot'][3:]))
            self.assertEqual(pixels[1, 0], int(row['acquisition_order']))

        return report, rows

    def use_frame_start_camera(self):
        self.document['capture']['mode'] = 'single_exposure'

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            stream.requires_complete_sequence = stream.slot == 'cam7'
            return stream

        self.devices.open_camera.side_effect = open_camera

    def test_frame_start_counts_confirm_complete_single_exposure_run(self):
        self.use_frame_start_camera()
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(report['completed_samples'], 2)

        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertEqual(len(list(folder.rglob('*.tif'))), 4)
        for row in rows:
            order = int(row['acquisition_order'])
            self.assertEqual(int(row['sample']), order)
            self.assertEqual(row['exposure_role'], 'single_exposure')
            with Image.open(folder / row['path']) as image:
                metadata = json.loads(image.tag_v2[270])
            self.assertEqual(metadata['sample'], order)
            self.assertEqual(metadata['path'], row['path'])

    def test_frame_start_missing_edge_keeps_all_cameras_unpaired(self):
        self.use_frame_start_camera()

        def miss_first(camera, read):
            packet = read()
            if isinstance(packet, Frame):
                if camera.order == 1:
                    return None
                accepted = camera.order - 1
                packet.pixels[1, 0] = accepted
                return replace(packet, sample=accepted)
            return packet

        self.reads['cam7'] = miss_first
        report, rows = self.capture_streams()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual((row['sample'], row['exposure_role']), ('', ''))
            self.assertIn('unpaired_', row['path'])

    def timestamped_run(
        self,
        mode,
        first_offset_us,
        *,
        frequency=10,
        samples=2,
        drift_ppm=0,
        sync_bound_ppm=25,
        terminal_offset_us=None,
        slow_idle=False,
        missed_button_run=False,
        delayed_clock_enable=False,
        missed_software_run=False,
        delayed_ack=False,
        offset_sample=0,
        deliver_on_drain=False,
        interframe_us=None,
        first_clock_uncertainty_us=0,
        start_write_us=0,
        exposure_offsets_us=None,
        setup_stream=None,
    ):
        paired = mode == 'double_exposure_ab'
        self.document['capture'].update(
            mode=mode,
            samples=samples,
            interframe_us=interframe_us if interframe_us is not None else (500 if paired else 60),
            repetition_frequency_hz=frequency,
        )
        if frequency is None:
            self.document['capture']['timing'] = 'hardware'
            self.document['opensync']['trigger'] = ['rising']
        self.document['opensync']['profile']['clockDriftPpm'] = sync_bound_ppm
        for assignment in self.document['cameras']:
            assignment['profile'].update(
                triggerDelayUs=0,
                triggerJitterUs=1,
                clockDriftPpm=0,
            )

        clock_start = 1_000_000_000
        host_now = clock_start
        start_observation = clock_start
        roles = ('A', 'B') if paired else (mode,)
        period_us = round(1_000_000 / (frequency or 10) * (1 + drift_ppm / 1_000_000))

        def start():
            nonlocal host_now, start_observation
            start_observation = host_now
            response = io.BytesIO(b'0,"OK"\r\n')
            port = Mock()

            def write_command(payload):
                nonlocal host_now
                self.assertEqual(payload, b':DEV:START;:SYST:ERR?\r\n')
                host_now += start_write_us * 1000
                self.sync.start()
                return len(payload)

            def read_reply(size):
                nonlocal host_now
                if response.tell() == 0:
                    host_now += 2_000_000
                return response.read(size)

            port.write.side_effect = write_command
            port.read.side_effect = read_reply
            return HardwareDevices.start(Mock(port=port, transcript=[]))

        if missed_software_run:
            self.devices.start.side_effect = start

        if delayed_clock_enable:
            port = Mock()
            replies = io.BytesIO(b'0,"OK"\r\n1;0,"OK"\r\n')
            port.read.side_effect = replies.read

            def quiet_before_enable():
                nonlocal host_now
                host_now += 20_000_000
                return 'IDLE'

            hardware = Mock(port=port, transcript=[])
            hardware.status.side_effect = quiet_before_enable
            self.devices.arm_sequence = partial(HardwareDevices.arm_sequence, hardware)

        def between_button_polls():
            nonlocal host_now
            host_now += 20_000_000

        if missed_button_run:
            self.on_tick = between_button_polls

        def status():
            nonlocal host_now, start_observation
            if missed_button_run or (missed_software_run and self.devices.start.called):
                if self.streams:
                    if not missed_button_run:
                        host_now += 20_000_000
                    if host_now - clock_start >= 80_000_000:
                        self.sync.edges = self.sync.illuminated = self.sync.total
                return 'IDLE'

            value = self.sync.status()
            if slow_idle and value == 'IDLE' and not self.sync.edges:
                host_now += 30_000_000
            if value == 'ARMING':
                start_observation = host_now
            if value == 'DISARMING':
                end_us = (samples - 1) * period_us + 2_000
                if terminal_offset_us is not None:
                    end_us = terminal_offset_us
                host_now = start_observation + end_us * 1000

            if delayed_ack and value == 'IDLE' and self.sync.edges:
                response = io.BytesIO(b'IDLE\r\n0,"OK"\r\n')
                port = Mock()

                def read_byte(size):
                    nonlocal host_now
                    if response.tell() == len(b'IDLE\r\n'):
                        host_now += 20_000_000
                    return response.read(size)

                port.read.side_effect = read_byte
                return exchange_scpi(port, ':DEV:STAT?')
            return value

        self.devices.status.side_effect = status

        def open_stream(assignment):
            camera = self.open_camera(assignment)
            stream = BaslerStream(assignment, roles, Mock(), self.document['capture'])
            stream.frame_start_counter = not paired
            stream.baseline = 30
            stream.timestamp_hz = 1_000_000
            if paired:
                gap = self.document['capture']['interframe_us']
                stream.pair_ticks = (gap - 3, gap + 3)
            stream.camera = Mock()
            stream.camera.IsCameraDeviceRemoved.return_value = False

            # The two camera clocks have unrelated epochs. Bracket each
            # exposure between an arm-time latch and a later host latch.
            epoch = 45_000 if camera.slot == 'cam7' else 1_000
            uncertainty = first_clock_uncertainty_us * 1000 if camera.slot == 'cam7' else 0
            stream.clock_anchor = clock_start - uncertainty, clock_start + uncertainty + 100, epoch
            span_us = samples * period_us + 1_000_000
            later = clock_start + span_us * 1000
            latch = later - uncertainty, later + uncertainty + 100, epoch + span_us
            stream.adapter.timestamp_latch = Mock(return_value=latch)
            result = Mock()
            result.GetNumberOfSkippedImages.return_value = 0
            stream.camera.RetrieveResult.return_value = nullcontext(result)
            read = camera.read

            def deliver_buffered():
                if deliver_on_drain and not camera.finishing:
                    return None
                if self.sync.illuminated < self.sync.total:
                    return None
                frame = read()
                if not isinstance(frame, Frame):
                    return frame

                sample, phase = divmod(camera.order - 1, len(roles))
                offset = sample * period_us + phase * 500
                if exposure_offsets_us is not None:
                    offset = exposure_offsets_us[camera.order - 1]
                if camera.slot == 'cam7' and sample == offset_sample:
                    offset += first_offset_us
                origin = (start_observation - clock_start) // 1000
                result.GetTimeStamp.return_value = epoch + origin + 1_000 + offset
                result.ChunkCounterValue.Value = 30 + camera.order
                result.GetBlockID.return_value = camera.order
                result.Array = frame.pixels
                return stream.read()

            camera.read = deliver_buffered
            camera.read_event = stream.read_event
            camera.requires_complete_sequence = True
            if setup_stream is not None:
                setup_stream(camera, stream)
            return camera

        self.devices.open_camera.side_effect = open_stream
        with (
            patch.object(acquisition, 'perf_counter_ns', side_effect=lambda: host_now),
            patch.object(time, 'perf_counter_ns', side_effect=lambda: host_now),
        ):
            return self.capture_streams()

    def test_frame_start_only_rejects_equal_counts_with_a_substituted_single(self):
        report, rows = self.timestamped_run('single_exposure', 90_000)
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('common, distinct sample trigger', ' '.join(report['faults']))
        self.assertEqual(len(rows), 4)
        self.assert_unpaired_originals(rows)

    def test_frame_start_only_rejects_shifted_autocorrelation_samples(self):
        report, rows = self.timestamped_run('autocorrelation', 90_000)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(rows), 4)
        self.assert_unpaired_originals(rows)

    def test_later_timing_fault_preserves_verified_first_sample(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            50_000,
            offset_sample=1,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(len(rows), 4)
        first = [row for row in rows if row['acquisition_order'] == '1']
        self.assertEqual({row['camera_slot'] for row in first}, {'cam0', 'cam7'})
        self.assertTrue(all(row['sample'] == '1' for row in first))
        self.assert_unpaired_originals([row for row in rows if row not in first])

    def test_frame_start_only_confirms_common_timed_samples(self):
        report, rows = self.timestamped_run('single_exposure', 0)
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['sample'] == row['acquisition_order'] for row in rows))

    def test_external_pair_substitution_with_correct_local_spacing(self):
        report, rows = self.timestamped_run('double_exposure_ab', 50_000, frequency=None)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertIn('common, distinct sample trigger', ' '.join(report['faults']))
        self.assertEqual(len(rows), 8)
        self.assert_unpaired_originals(rows)

    def test_external_pairs_with_a_common_trigger_are_confirmed(self):
        report, rows = self.timestamped_run('double_exposure_ab', 0, frequency=None)
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 8)
        self.assertEqual({row['exposure_role'] for row in rows}, {'A', 'B'})

    def test_single_exposure_before_software_start_stays_unpaired(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        report, rows = self.timestamped_run(
            'single_exposure',
            -10_000,
            samples=1,
            slow_idle=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('precedes the first programmed trigger', ' '.join(report['faults']))
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_post_idle_trigger_cannot_replace_a_missing_single_exposure(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        report, rows = self.timestamped_run(
            'single_exposure',
            10_000,
            samples=1,
            deliver_on_drain=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('before OpenSync stopped', ' '.join(report['faults']))
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_edge_during_split_idle_acknowledgement_stays_unpaired(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        report, rows = self.timestamped_run(
            'single_exposure',
            10_000,
            samples=1,
            deliver_on_drain=True,
            delayed_ack=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_repeated_idle_does_not_extend_software_trigger_window(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        report, rows = self.timestamped_run(
            'single_exposure',
            50_000,
            samples=1,
            missed_software_run=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['started'])
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_short_software_run_accepts_timestamp_before_first_idle(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            missed_software_run=True,
        )
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual([row['sample'] for row in rows], ['1', '1'])

    def test_edge_during_delayed_start_write_cannot_establish_execution(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            missed_software_run=True,
            start_write_us=10_000,
        )

        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['started'])
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_trigger_sharing_start_tick_remains_unpaired(self):
        def fractional_latches(camera, stream):
            stream.assignment['profile']['triggerJitterUs'] = 0
            low, high, tick = stream.clock_anchor
            stream.clock_anchor = low + 900, high + 900, tick
            latch = stream.adapter.timestamp_latch
            low, high, tick = latch.return_value
            latch.return_value = low + 900, high + 900, tick

        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            missed_software_run=True,
            start_write_us=1000,
            setup_stream=fractional_latches,
        )

        self.assertEqual(report['outcome'], 'failure', report['faults'])
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_pre_idle_exposure_remains_valid_when_delivered_during_drain(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            deliver_on_drain=True,
        )
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual([row['sample'] for row in rows], ['1', '1'])

    def test_peer_window_cannot_narrow_an_exposure_across_clock_enable(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            -200,
            samples=1,
            first_clock_uncertainty_us=1000,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assert_unpaired_originals(rows)

    def test_peer_window_cannot_narrow_an_exposure_across_idle(self):
        report, rows = self.timestamped_run(
            'single_exposure',
            200,
            samples=1,
            first_clock_uncertainty_us=1000,
            deliver_on_drain=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assert_unpaired_originals(rows)

    def test_early_idle_cannot_confirm_the_second_autocorrelation_pulse(self):
        for assignment in self.document['cameras']:
            assignment['exposure_us'] = 750_000

        report, rows = self.timestamped_run(
            'autocorrelation',
            0,
            samples=1,
            frequency=1,
            interframe_us=500_000,
            deliver_on_drain=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('sample waveform', ' '.join(report['faults']))
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_idle_inside_final_pulse_clock_uncertainty(self):
        self.controller.capture_source = 'hardware'
        self.document['opensync']['device'] = 'opensync:fixture'
        self.devices.transcript = []
        self.devices.diagnostics = {}
        for assignment in self.document['cameras']:
            assignment['exposure_us'] = 750_000

        for bound, expected in ((100, 'failure'), (0, 'success')):
            with self.subTest(bound=bound):
                self.run_id = str(uuid4())
                self.streams.clear()
                self.devices.reset_mock()
                report, rows = self.timestamped_run(
                    'autocorrelation',
                    0,
                    samples=1,
                    frequency=1,
                    interframe_us=500_000,
                    terminal_offset_us=501_030,
                    sync_bound_ppm=bound,
                    deliver_on_drain=True,
                )
                self.assertEqual(report['outcome'], expected, report['faults'])
                if bound:
                    self.assert_unpaired_originals(rows)
                else:
                    self.assertEqual([row['sample'] for row in rows], ['1', '1'])

    def test_two_candidates_for_an_isolated_exposure_remain_unpaired(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        def extra_edge(camera, read):
            if camera.order == 1:
                camera.order += 1
                pixels = np.array([[7], [2]], dtype=np.uint8)
                return Frame(2, 'single_exposure', pixels)
            return read()

        self.reads['cam7'] = extra_edge
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            frequency=1250,
            deliver_on_drain=True,
        )
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_competing_second_sample_preserves_only_the_first_identity(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        def third_edge(camera, read):
            if camera.order == 2:
                camera.order += 1
                pixels = np.array([[7], [3]], dtype=np.uint8)
                return Frame(3, 'single_exposure', pixels)
            return read()

        self.reads['cam7'] = third_edge
        for extra_us, confirmed in ((100_000, 1), (100_500, 2)):
            with self.subTest(extra_us=extra_us):
                self.run_id = str(uuid4())
                self.streams.clear()
                self.devices.reset_mock()
                report, rows = self.timestamped_run(
                    'single_exposure',
                    0,
                    exposure_offsets_us=[0, 99_999, extra_us],
                    deliver_on_drain=True,
                )

                self.assertEqual(report['outcome'], 'failure')
                self.assertEqual(report['completed_samples'], confirmed)
                self.assertEqual(len(rows), 3)
                for sample, row in enumerate(rows[:confirmed], 1):
                    self.assertEqual(row['sample'], str(sample))
                self.assert_unpaired_originals(rows[confirmed:])

    def test_pending_latch_keeps_both_competing_originals_unpaired(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        reader = self.enterContext(ThreadPoolExecutor(max_workers=1))
        entered = threading.Event()
        release = threading.Event()

        def extra_edge(camera, read):
            if camera.order == 1:
                camera.order += 1
                pixels = np.array([[7], [2]], dtype=np.uint8)
                return Frame(2, 'single_exposure', pixels)
            return read()

        def stall_second_latch(camera, stream):
            latch = stream.adapter.timestamp_latch

            def read_latch(slot):
                if camera.order == 2:
                    entered.set()
                    if not release.wait(8):
                        raise TimeoutError('Test did not release the pending latch.')
                return latch(slot)

            stream.adapter.timestamp_latch = read_latch
            camera.begin_read = partial(reader.submit, camera.read)

        results = self.results

        def inspect_cleanup():
            try:
                final = self.controller.wait(self.run_id)
                self.assertTrue(entered.is_set())
                self.assertTrue(final.cleanup_required)
                self.assertEqual(final.completed_samples, 0)
                index = Path(final.output_directory) / 'frames.csv'
                with index.open(encoding='utf-8', newline='') as stream:
                    provisional = list(csv.DictReader(stream))
                self.assertEqual(len(provisional), 1)
                self.assert_unpaired_originals(provisional)
            finally:
                release.set()
                self.controller.retry_cleanup(self.run_id)
            return results()

        self.reads['cam7'] = extra_edge
        with patch.object(self, 'results', inspect_cleanup):
            report, rows = self.timestamped_run(
                'single_exposure',
                0,
                samples=1,
                deliver_on_drain=True,
                exposure_offsets_us=[0, 50],
                setup_stream=stall_second_latch,
            )

        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_physical_run_requires_an_exposure_after_clock_enable(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        self.document['capture']['start'] = 'physical'

        for offset, expected in ((0, 'failure'), (30_000, 'success')):
            with self.subTest(offset=offset):
                self.run_id = str(uuid4())
                self.streams.clear()
                self.devices.reset_mock()
                report, rows = self.timestamped_run(
                    'single_exposure',
                    offset,
                    samples=1,
                    missed_button_run=True,
                    delayed_clock_enable=True,
                )

                self.assertEqual(report['outcome'], expected, report['faults'])
                self.assertEqual(report['started'], expected == 'success')
                self.assertEqual(len(rows), 1)
                if expected == 'failure':
                    self.assert_unpaired_originals(rows)
                else:
                    self.assertEqual(rows[0]['sample'], '1')

    def test_short_physical_run_transfers_after_idle_polls(self):
        self.document['capture']['start'] = 'physical'
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            frequency=100,
            missed_button_run=True,
        )
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(report['completed_samples'], 2)
        self.assertTrue(all(row['sample'] for row in rows))
        self.devices.start.assert_not_called()

    def test_camera_removal_with_a_completed_grab_on_the_host(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'

        def remove_after_exposure(camera, stream):
            driver = stream.camera
            driver.IsCameraDeviceRemoved.side_effect = lambda: self.sync.edges > 0
            driver.IsGrabbing.side_effect = lambda: self.sync.edges == 0
            queued = driver.GetGrabResultWaitObject.return_value.Wait
            queued.side_effect = lambda _: not driver.RetrieveResult.called

        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            samples=1,
            setup_stream=remove_after_exposure,
        )

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('disconnected', ' '.join(report['faults']))
        self.assertEqual(len(rows), 1)
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        pixels = read_frame(folder / rows[0]['path'])
        self.assertEqual(pixels.tolist(), [[7, 1], [1, 255]])

    def capture_buffered_exposure(self, status, *, delivery_time=0.050):
        self.controller.capture_source = 'hardware'
        self.document['opensync']['device'] = 'opensync:fixture'
        self.document['opensync']['profile']['clockDriftPpm'] = 0
        self.document['capture'].update(samples=1, repetition_frequency_hz=1)
        self.document['cameras'] = self.document['cameras'][:1]
        self.document['opensync']['outputs'][2] = 'unassigned'

        self.devices.transcript = []
        self.devices.diagnostics = {}
        self.devices.status.side_effect = status

        def read_buffered(camera, read):
            if self.elapsed >= delivery_time:
                self.sync.edges = self.sync.illuminated = 1
            frame = read()
            if isinstance(frame, Frame):
                # The edge falls between status polls, well before transfer.
                return replace(frame, trigger_window_ns=(12_000_000, 12_000_000))
            return frame

        def open_camera(assignment):
            camera = self.open_camera(assignment)
            camera.requires_complete_sequence = True
            return camera

        def host_clock():
            return round(self.elapsed * 1_000_000_000)

        self.reads['cam7'] = read_buffered
        self.devices.open_camera.side_effect = open_camera
        with patch.object(acquisition, 'perf_counter_ns', host_clock):
            return self.capture_streams()

    def test_link_loss_on_frame_delivery_keeps_uncertain_waveform_unpaired(self):
        self.document['capture'].update(mode='autocorrelation', interframe_us=45_000)
        self.document['cameras'][0]['exposure_us'] = 60_000

        def advance_to_transfer():
            if 0.040 <= self.elapsed < 0.085:
                self.elapsed = 0.085

        def status():
            if not self.devices.start.called:
                return 'IDLE'
            if self.elapsed >= 0.050:
                raise OSError('status link lost')
            return 'RUNNING'

        self.on_tick = advance_to_transfer
        report, rows = self.capture_buffered_exposure(status)
        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['terminal_confirmed'])
        self.assertIn('status link lost', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_running_after_quiet_rejects_earlier_buffered_edge(self):
        self.document['capture']['mode'] = 'single_exposure'

        def status():
            if self.elapsed < 0.045:
                return quiet
            if self.elapsed < 0.065:
                return 'RUNNING'
            return 'IDLE'

        cases = (
            ('physical', 'IDLE'),
            ('physical', 'ABORTED'),
            ('software', 'IDLE'),
        )
        for start, quiet in cases:
            with self.subTest(start=start, quiet=quiet):
                self.document['capture']['start'] = start
                self.elapsed = 0
                self.run_id = str(uuid4())
                self.devices.reset_mock()
                report, rows = self.capture_buffered_exposure(status)

                self.assertTrue(report['started'])
                self.assertTrue(report['terminal_confirmed'])
                self.assertEqual(report['outcome'], 'failure')
                self.assertIn('precedes the observed OpenSync execution', ' '.join(report['faults']))
                self.assertEqual(report['completed_samples'], 0)
                self.assertEqual(len(rows), 1)
                self.assert_unpaired_originals(rows)

    def test_software_waveform_spanning_quiet_reply_stays_unpaired(self):
        self.document['capture'].update(
            mode='autocorrelation',
            interframe_us=45_000,
        )
        self.document['cameras'][0]['exposure_us'] = 60_000

        def status():
            if self.elapsed < 0.045:
                return 'IDLE'
            if self.elapsed < 0.100:
                return 'RUNNING'
            return 'IDLE'

        report, rows = self.capture_buffered_exposure(status, delivery_time=0.080)
        self.assertTrue(report['terminal_confirmed'])
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 1)
        self.assert_unpaired_originals(rows)

    def test_physical_idle_before_final_light_pulse_with_late_transfer(self):
        self.document['capture']['start'] = 'physical'
        for assignment in self.document['cameras']:
            assignment['exposure_us'] = 75_000

        report, rows = self.timestamped_run(
            'autocorrelation',
            0,
            samples=1,
            frequency=1,
            interframe_us=50_000,
            missed_button_run=True,
        )

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('sample waveform', ' '.join(report['faults']))
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_slow_status_does_not_overflow_a_finite_camera_buffer(self):
        self.document['capture'].update(
            mode='single_exposure',
            samples=24,
            repetition_frequency_hz=50,
        )
        self.controller.drain_timeout = 0.5

        def status():
            self.elapsed += 0.03
            return self.sync.status()

        def finite_buffer(camera, read):
            if self.sync.edges - camera.order > 4:
                raise RuntimeError('Finite grab buffer overflowed.')
            return read()

        self.devices.status.side_effect = status
        self.reads = dict.fromkeys(('cam7', 'cam0'), finite_buffer)
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(report['completed_samples'], 24)
        self.assertEqual(len(rows), 48)

    def test_slow_idle_reply_precedes_software_start_timing_window(self):
        report, rows = self.timestamped_run('single_exposure', 0, frequency=50, slow_idle=True)
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 4)

    def test_long_free_run_accepts_qualified_clock_drift(self):
        def advance(interval):
            self.tick(0.25 if self.sync.state == 'RUNNING' else interval)

        self.pause = advance
        report, rows = self.timestamped_run(
            'single_exposure',
            0,
            frequency=0.025,
            samples=4,
            drift_ppm=20,
        )
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 8)

    def capture_with_input_counter(
        self,
        *,
        missed=None,
        counted=False,
        extra=False,
        bad_tick=False,
    ):
        def open_stream(assignment):
            camera = self.open_camera(assignment)
            if camera.slot != 'cam7':
                return camera

            assignment['profile']['triggerJitterUs'] = 2
            spacing = self.document['capture']['interframe_us']
            capture = {
                'interframe_us': spacing,
                'repetition_frequency_hz': self.sync.frequency,
            }
            stream = BaslerStream(assignment, ('A', 'B'), Mock(), capture)
            stream.timestamp_hz = 1_000_000
            stream.pair_ticks = (spacing - 5, spacing + 5)
            stream.baseline = 20
            stream.camera = Mock()
            stream.camera.IsCameraDeviceRemoved.return_value = False

            result = Mock()
            result.GetNumberOfSkippedImages.return_value = 0
            result.ChunkCounterSelector.Value = 'Counter1'
            stream.camera.RetrieveResult.return_value = nullcontext(result)

            read = camera.read
            delivered = 0

            def accept_edge():
                nonlocal delivered
                if extra and self.sync.illuminated < self.sync.total:
                    return None
                packet = read()
                if extra and packet is StreamEvent.DRAINED and delivered == 3:
                    delivered += 1
                    result.ChunkCounterValue.Value = stream.baseline + delivered
                    result.GetBlockID.return_value = delivered
                    result.GetTimeStamp.return_value = 1_001_200
                    result.Array[1, 0] = delivered
                    return stream.read()
                if not isinstance(packet, Frame):
                    return packet
                if camera.order == missed:
                    if counted:
                        stream.events.append(StreamEvent.OVERTRIGGER)
                    return None

                delivered += 1
                edge = camera.order if counted else delivered
                result.ChunkCounterValue.Value = stream.baseline + edge
                result.GetBlockID.return_value = delivered
                sample, phase = divmod(camera.order - 1, 2)
                result.GetTimeStamp.return_value = 100 + sample * 1_000_000 + phase * spacing
                if bad_tick and delivered == 2:
                    result.GetTimeStamp.return_value += 50
                result.Array = packet.pixels
                result.Array[1, 0] = delivered
                return stream.read()

            camera.read = accept_edge
            camera.read_event = stream.read_event
            camera.requires_complete_sequence = stream.requires_complete_sequence
            return camera

        self.devices.open_camera.side_effect = open_stream
        return self.capture_streams()

    def assert_unpaired_originals(self, rows):
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        for row in rows:
            self.assertIn('unpaired_', row['path'])
            self.assertEqual((row['sample'], row['exposure_role']), ('', ''))
            with Image.open(folder / row['path']) as image:
                description = json.loads(image.tag_v2[270])
            self.assertEqual(description['path'], row['path'])
            self.assertIsNone(description['sample'])
            self.assertIsNone(description['exposure_role'])

    def test_input_counter_misses_first_pulse_with_contiguous_chunks(self):
        report, rows = self.capture_with_input_counter(missed=1)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.devices.stop.assert_called_once()
        self.assertEqual(len(rows), sum(cam['received'] for cam in report['cameras'].values()))
        self.assert_unpaired_originals(rows)

    def test_interval_conflict_stops_before_the_next_external_trigger(self):
        self.hardware_timing()
        report, rows = self.capture_with_input_counter(bad_tick=True)

        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('measured interval', ' '.join(report['faults']))
        self.assertLess(report['cameras']['cam7']['received'], 4)
        self.assert_unpaired_originals(rows)

    def test_rejected_counted_edge_continues_without_losing_later_frames(self):
        self.document['capture']['on_overtrigger'] = 'continue'
        report, rows = self.capture_with_input_counter(missed=2, counted=True)
        self.devices.stop.assert_not_called()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['last_device_status'], 'IDLE')
        self.assertEqual(report['cameras']['cam7']['overtriggers'], 1)
        self.assertIn('counted input edges', ' '.join(report['faults']))
        self.assertEqual(len(rows), 7)
        self.assert_unpaired_originals(rows)

    def test_shifted_basler_phase_with_exact_local_counts_stays_unpaired(self):
        report, rows = self.capture_with_input_counter(missed=1, extra=True)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 8)
        self.assert_unpaired_originals(rows)

    def test_complete_input_counter_run_confirms_all_ab_roles(self):
        report, rows = self.capture_with_input_counter()
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(report['completed_samples'], 2)
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        for row in rows:
            sample, role = divmod(int(row['acquisition_order']) - 1, 2)
            self.assertEqual(row['sample'], str(sample + 1))
            self.assertEqual(row['exposure_role'], ('A', 'B')[role])
            with Image.open(folder / row['path']) as image:
                metadata = json.loads(image.tag_v2[270])
            self.assertEqual(metadata['sample'], sample + 1)
            self.assertEqual(metadata['exposure_role'], row['exposure_role'])

    def test_uncertain_alignment_index_reply_keeps_its_referenced_tiffs(self):
        self.use_frame_start_camera()
        publish = RunDataset.publish_confirmed_index

        def lose_reply(dataset, samples, progress=None):
            publish(dataset, samples, progress)
            raise OSError('lost index acknowledgement')

        with patch.object(RunDataset, 'publish_confirmed_index', lose_reply):
            report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 2)
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        names = {file.relative_to(folder).as_posix() for file in folder.rglob('*.tif')}
        self.assertEqual(names, {row['path'] for row in rows})
        self.assertTrue(all(row['sample'] for row in rows))

    def test_uncertain_index_and_failed_reread_retains_copy_cleanup(self):
        self.use_frame_start_camera()
        publish = RunDataset.publish_confirmed_index

        def lose_reply(dataset, samples, progress=None):
            publish(dataset, samples, progress)
            raise OSError('lost index acknowledgement')

        with (
            patch.object(RunDataset, 'publish_confirmed_index', lose_reply),
            patch.object(RunDataset, 'reconcile_writes', side_effect=OSError('index offline')),
        ):
            report, rows = self.capture_streams()

        final = self.controller.snapshot(self.run_id)
        folder = Path(final.output_directory)
        self.assertTrue(final.report_pending)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(list(folder.rglob('*.tif'))), 2 * len(rows))

        self.controller.retry_cleanup(self.run_id)
        final = self.controller.snapshot(self.run_id)
        self.assertFalse(final.report_pending)
        self.assertEqual(final.completed_samples, 2)
        names = {file.relative_to(folder).as_posix() for file in folder.rglob('*.tif')}
        self.assertEqual(names, {row['path'] for row in rows})

    def test_locked_provisional_tiff_does_not_block_other_removals(self):
        self.use_frame_start_camera()
        discard = RunDataset.discard_frame_copy

        def sharing_violation(dataset, slot, order, *, confirmed):
            if (slot, order) == ('cam7', 1):
                raise PermissionError('TIFF is open')
            discard(dataset, slot, order, confirmed=confirmed)

        with patch.object(RunDataset, 'discard_frame_copy', sharing_violation):
            report, rows = self.capture_streams()

        final = self.controller.snapshot(self.run_id)
        folder = Path(final.output_directory)
        self.assertTrue(final.report_pending)
        self.assertIn('TIFF is open', ' '.join(report['faults']))
        self.assertEqual(len(list(folder.rglob('*.tif'))), len(rows) + 1)

        self.controller.retry_cleanup(self.run_id)
        self.assertFalse(self.controller.snapshot(self.run_id).report_pending)
        names = {file.relative_to(folder).as_posix() for file in folder.rglob('*.tif')}
        self.assertEqual(names, {row['path'] for row in rows})

    def test_alignment_write_failure_preserves_index_and_originals(self):
        self.use_frame_start_camera()
        prepare = RunDataset.prepare_confirmed_frame

        def full_disk(dataset, slot, order):
            prepare(dataset, slot, order)
            if order == 2:
                raise OSError('disk full after publishing confirmed frame')

        with patch.object(RunDataset, 'prepare_confirmed_frame', full_disk):
            report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertTrue(any('disk full' in fault for fault in report['faults']))
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertEqual(len(list(folder.rglob('*.tif'))), len(rows))
        self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def test_mismatched_index_with_exact_counts_preserves_unpaired_group(self):
        def skew_last_index(camera, read):
            frame = read()
            if isinstance(frame, Frame) and camera.order == 4:
                return replace(frame, sample=1)
            return frame

        def status():
            # Deliver the mismatch while a device stop can still take effect.
            if self.sync.state == 'DISARMING':
                if self.streams['cam7'].order < self.sync.total:
                    return 'DISARMING'
            return self.sync.status()

        self.reads['cam7'] = skew_last_index
        self.devices.status.side_effect = status
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 1)
        self.assertIn('expected sample 2 role B', report['faults'][0])
        self.devices.stop.assert_called_once()
        self.assertEqual(len(rows), 8)
        for camera in report['cameras'].values():
            self.assertEqual([camera[k] for k in ('expected', 'received', 'saved')], [4, 4, 4])
        for row in rows:
            if int(row['acquisition_order']) > 2:
                self.assertEqual((row['sample'], row['exposure_role']), ('', ''))
                self.assertIn('unpaired_', row['path'])
            else:
                self.assertEqual(row['sample'], '1')

    def test_skewed_second_sample_preserves_a_delayed_first_pair(self):
        def late(camera, read):
            return read() if camera.finishing else None

        def skew_second(camera, read):
            packet = read()
            if isinstance(packet, Frame) and camera.order == 3:
                return replace(packet, sample=3)
            return packet

        self.document['capture']['samples'] = 3
        self.reads = {'cam7': late, 'cam0': skew_second}
        report, rows = self.capture_streams()

        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 1)
        self.assertIn('expected sample 2 role A', report['faults'][0])
        for camera in ('cam0', 'cam7'):
            stream = [row for row in rows if row['camera_slot'] == camera]
            identities = [(row['sample'], row['exposure_role']) for row in stream]
            self.assertEqual(identities[:2], [('1', 'A'), ('1', 'B')])
            self.assertGreater(len(stream), 2)
            self.assertEqual(identities[2:], [('', '')] * (len(stream) - 2))

    def test_extra_frame_on_fast_stream_keeps_the_complete_pair(self):
        def late_pair(camera, read):
            if not camera.finishing:
                return None
            packet = read()
            if isinstance(packet, Frame) and camera.order > 2:
                return None
            return packet

        def extra_edge():
            if self.sync.state == 'DISARMING':
                self.sync.edges += 1
            return self.sync.status()

        self.document['capture']['samples'] = 1
        self.reads['cam7'] = late_pair
        self.devices.status.side_effect = extra_edge
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(len(rows), 5)
        paired = {
            (row['camera_slot'], row['exposure_role'])
            for row in rows
            if row['sample'] == '1'
        }
        expected = {(slot, role) for slot in ('cam0', 'cam7') for role in ('A', 'B')}
        self.assertEqual(paired, expected)

        (extra,) = [row for row in rows if row['sample'] == '']
        self.assertEqual(extra['exposure_role'], '')
        self.assertEqual(extra['path'], 'images/cam0/unpaired_000003.tif')

    def test_duplicate_exposure_role_invalidates_whole_sample(self):
        def duplicate_a(camera, read):
            frame = read()
            if isinstance(frame, Frame) and camera.order == 2:
                return replace(frame, role='A')
            return frame

        self.reads['cam0'] = duplicate_a
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertTrue(rows)
        self.assertTrue(all(row['exposure_role'] == '' for row in rows))

    def test_late_camera_delivers_valid_frames_during_drain(self):
        def delayed(camera, read):
            if not camera.finishing:
                return None
            return read()

        self.reads['cam7'] = delayed
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(row['exposure_role'] in ('A', 'B') for row in rows))

    def test_physical_wait_and_short_run_seen_only_through_frames(self):
        self.document['capture'].update(start='physical', samples=1)
        states = []

        def short_status():
            if self.streams:
                state = self.controller.snapshot(self.run_id).state
                states.append(state)
                if len(states) == 4:
                    self.sync.edges = self.sync.total
                    self.sync.illuminated = self.sync.total
            return 'IDLE'

        self.devices.status.side_effect = short_status
        report, rows = self.capture_streams()

        self.assertEqual(states[:4], ['Armed'] * 4)
        self.assertIn('Acquiring', report['timestamps'])
        self.assertTrue(report['started'])
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(len(rows), 4)
        self.devices.start.assert_not_called()

    def test_software_start_waits_for_writer_and_every_camera(self):
        def start():
            snapshot = self.controller.snapshot(self.run_id)
            self.assertEqual(snapshot.state, 'Armed')
            self.assertEqual(set(self.streams), {'cam0', 'cam7'})
            self.assertTrue(all(camera.armed for camera in self.streams.values()))
            folder = Path(snapshot.output_directory)
            for name in ('experiment.yaml', 'run.yaml', 'frames.csv'):
                self.assertTrue((folder / name).is_file())
            self.sync.start()

        self.devices.start.side_effect = start
        report, _ = self.capture()
        self.assertEqual(report['outcome'], 'success')
        self.devices.start.assert_called_once()

    def test_stale_aborted_status_does_not_abort_new_physical_run(self):
        self.document['capture']['start'] = 'physical'
        latched = ['ABORTED'] * 4

        def status():
            if latched:
                return latched.pop()
            return self.sync.status()

        self.devices.status.side_effect = status
        report, rows = self.capture_streams()

        self.assertEqual(report['first_device_status'], 'ABORTED')
        self.assertEqual(report['last_device_status'], 'IDLE')
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(len(rows), 8)

    def test_physical_abort_during_preparation_cancels_software_start(self):
        self.devices.status.side_effect = ['IDLE', 'ABORTED']
        report, rows = self.capture_streams()

        self.devices.start.assert_not_called()
        self.devices.stop.assert_not_called()
        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['abort_source'], 'synchronizer')
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.assertTrue(report['terminal_confirmed'])
        self.assertFalse(rows)

    def test_software_start_can_clear_an_existing_abort_latch(self):
        latch = ['ABORTED', 'ABORTED']

        def status():
            return latch.pop() if latch else self.sync.status()

        self.devices.status.side_effect = status
        report, _ = self.capture_streams()

        self.devices.start.assert_called_once()
        self.assertEqual(report['outcome'], 'success')

    def hardware_timing(self, **settings):
        self.document['capture'].update(
            timing='hardware',
            interframe_us=100_000,
            **settings,
        )
        self.document['opensync']['trigger'] = ['rising']

    def test_stop_during_external_trigger_delay_saves_no_frames(self):
        self.hardware_timing(trigger_delay_us=1_000_000)

        def during_delay():
            if self.sync.state == 'RUNNING' and self.elapsed > 0.05:
                self.controller.stop(self.run_id)

        self.on_tick = during_delay
        report, rows = self.capture_streams()

        self.assertTrue(report['started'])
        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(rows, [])

    def test_stop_between_hardware_a_and_b_preserves_only_a(self):
        self.hardware_timing()

        def after_a():
            if self.sync.edges == 1 and self.sync.state == 'RUNNING':
                self.elapsed += 0.01
                self.controller.stop(self.run_id)

        self.on_tick = after_a
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['acquisition_order'], '1')
            self.assertEqual((row['sample'], row['exposure_role']), ('', ''))

    def test_only_accepted_external_inputs_schedule_camera_edges(self):
        self.hardware_timing(trigger_skips=2, trigger_delay_us=1_000_000)
        self.sync.program(self.plan().as_dict())
        self.sync.start()
        self.assertEqual(self.sync.status(), 'ARMING')

        # Two skipped inputs, then an accepted input at t=0.4 seconds.
        for instant, edges in ((0, 0), (0.2, 0), (0.4, 0), (1.3, 0), (1.41, 1)):
            self.elapsed = instant
            self.assertEqual(self.sync.status(), 'RUNNING')
            self.assertEqual(self.sync.edges, edges)

        self.elapsed = 1.51
        self.sync.stop()
        self.assertEqual(self.sync.edges, 2)

    def test_late_arm_after_final_hardware_pulse_cannot_schedule_another(self):
        self.hardware_timing()
        self.document['capture'].update(
            mode='single_exposure',
            samples=1,
            interframe_us=None,
        )
        plan = self.plan().as_dict()

        self.sync.program(plan)
        self.sync.start()
        self.assertEqual(self.sync.status(), 'ARMING')
        self.assertEqual(self.sync.status(), 'RUNNING')
        self.assertEqual(self.sync.edges, 1)

        self.elapsed = 1.0
        late = self.sync.open_camera(plan['cameras'][0])
        late.arm()
        states = [self.sync.status() for _ in range(3)]
        late.finish()

        self.assertEqual(states, ['RUNNING', 'DISARMING', 'IDLE'])
        self.assertEqual(self.sync.edges, 1)
        self.assertIs(late.read(), StreamEvent.DRAINED)
        late.close()

    def test_simulator_finishes_after_the_last_light_pulse(self):
        self.document['capture'].update(
            mode='autocorrelation',
            samples=2,
            repetition_frequency_hz=1,
            interframe_us=500_000,
        )
        for camera in self.document['cameras']:
            camera['exposure_us'] = 750_000
        self.document['opensync']['laser_profile']['minDurationUs'] = 10_000

        for timing in ('free_run', 'hardware'):
            with self.subTest(timing=timing):
                self.elapsed = 0
                if timing == 'hardware':
                    self.document['capture'].update(timing=timing, repetition_frequency_hz=None)
                    self.document['opensync']['trigger'] = ['rising']

                self.sync.program(self.plan().as_dict())
                self.sync.start()
                self.assertEqual(self.sync.status(), 'ARMING')
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.assertEqual(self.sync.edges, 1)

                self.elapsed = 0.505
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.assertEqual(self.sync.edges, 1)
                self.elapsed = 0.52
                self.sync.status()
                self.elapsed = 1
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.assertEqual(self.sync.edges, 2)

                self.elapsed = 1.505
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.elapsed = 1.52
                self.assertEqual(self.sync.status(), 'RUNNING')
                self.assertEqual(self.sync.status(), 'DISARMING')
                self.assertEqual(self.sync.status(), 'IDLE')

    def test_physical_start_deadline(self):
        self.document['capture']['start'] = 'physical'
        self.devices.status.return_value = 'IDLE'
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['started'])
        self.assertIn('Start deadline', report['faults'][0])
        self.assertFalse(rows)
        self.devices.start.assert_not_called()
        self.devices.stop.assert_called_once()

    def test_final_camera_frame_leaves_time_for_programmed_illumination(self):
        self.hardware_timing()
        self.document['capture'].update(
            mode='autocorrelation',
            samples=1,
            interframe_us=500_000,
        )
        for camera in self.document['cameras']:
            camera['exposure_us'] = 750_000

        report, rows = self.capture_streams()

        self.devices.stop.assert_not_called()
        self.assertGreaterEqual(self.elapsed, 0.5)
        self.assertEqual(report['last_device_status'], 'IDLE')
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(len(rows), 2)

    def test_stop_while_waiting_for_physical_start_disarms_once(self):
        self.document['capture']['start'] = 'physical'

        def waiting():
            if self.streams and self.sync.state == 'IDLE':
                self.controller.stop(self.run_id)
                return 'IDLE'
            return self.sync.status()

        self.devices.status.side_effect = waiting
        report, rows = self.capture_streams()

        self.assertFalse(rows)
        self.assertFalse(report['started'])
        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.devices.stop.assert_called_once()

    def test_late_start_observation_cannot_produce_success(self):
        self.document['capture']['start'] = 'physical'

        def late_status():
            status = self.sync.status()
            if status == 'ARMING':
                self.elapsed += 1
            return status

        self.devices.status.side_effect = late_status
        report, _ = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Start deadline', report['faults'][0])
        self.devices.stop.assert_called_once()

    def test_intents_are_scoped_and_idempotent_while_host_is_held(self):
        paused = threading.Event()
        resume = threading.Event()
        self.addCleanup(resume.set)

        def pause_after_first_sample():
            snapshot = self.controller.snapshot(self.run_id)
            if all(camera.received == 2 for camera in snapshot.cameras):
                paused.set()
                if not resume.wait(5):
                    raise RuntimeError('Test did not release the worker.')

        self.on_tick = pause_after_first_sample
        plan = self.plan()
        initial = self.controller.start(self.run_id, plan)
        self.assertTrue(paused.wait(5))
        try:
            snapshot = self.controller.start(self.run_id, plan)
            self.assertEqual(initial.state, 'Preparing')
            self.assertEqual(snapshot.state, 'Acquiring')
            with self.assertRaises(FrozenInstanceError):
                snapshot.cameras[0].saved = 10
            with self.assertRaises(ProjectError):
                self.controller.stop('unknown')
            with self.assertRaises(ProjectError):
                self.controller.start('other', plan)

            calibration = CalibrationService(Mock(), lock_path=self.lock)
            with self.assertRaises(ProjectError) as busy:
                calibration.open('project', str(uuid4()))
            self.assertEqual(busy.exception.status, 409)
            self.assertTrue(self.controller.stop(self.run_id).stop_requested)
            self.controller.stop(self.run_id)
        finally:
            resume.set()

        report, rows = self.results()
        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['abort_source'], 'operator')
        self.assertTrue(report['stop_requested'])
        self.assertGreaterEqual(len(rows), 4)
        final = self.controller.start(self.run_id, plan)
        self.assertEqual(self.controller.stop(self.run_id), final)
        self.devices.start.assert_called_once()
        self.devices.stop.assert_called_once()

    def test_physical_abort_drains_the_partial_sample(self):
        def delayed(camera, read):
            return read() if camera.finishing else None

        def physical_abort():
            if self.sync.state == 'RUNNING' and self.sync.edges == 3:
                self.sync.state = 'ABORTING'
            return self.sync.status()

        self.reads['cam7'] = delayed
        self.devices.status.side_effect = physical_abort
        report, rows = self.capture()

        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['abort_source'], 'synchronizer')
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(len(rows), 6)
        self.assertEqual(sum(row['sample'] == '' for row in rows), 2)
        self.devices.stop.assert_not_called()

    def test_stop_during_first_arm_drains_only_the_opened_camera(self):
        self.document['capture']['start'] = 'physical'
        arming = threading.Event()
        resume = threading.Event()

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            arm = stream.arm

            def pause_arm():
                arm()
                arming.set()
                if not resume.wait(5):
                    raise RuntimeError('Test did not release the first camera.')

            stream.arm = pause_arm
            return stream

        def stop():
            self.sync.edges = 1
            self.sync.stop()

        self.devices.open_camera.side_effect = open_camera
        self.devices.stop.side_effect = stop
        self.controller.start(self.run_id, self.plan())
        try:
            self.assertTrue(arming.wait(5))
            self.controller.stop(self.run_id)
        finally:
            resume.set()

        report, rows = self.results()
        self.devices.open_camera.assert_called_once()
        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'abort')
        self.assertNotIn('Armed', report['timestamps'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['exposure_role'], '')

    def test_interrupted_launch_keeps_host_until_worker_cleanup(self):
        preparing = self.processes.Event()
        resume = self.processes.Semaphore(0)
        launch = threading.Thread.start

        def interrupt_after_launch(worker):
            launch(worker)
            if threading.current_thread() is threading.main_thread():
                raise KeyboardInterrupt

        plan = self.plan()
        other = AcquisitionController(self.roots, self.factory, self.lock)
        with instrument_writer(
            StalledMetadataDataset,
            operation='allocation',
            entered=preparing,
            release=resume,
        ):
            try:
                with (
                    patch.object(threading.Thread, 'start', interrupt_after_launch),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.controller.start(self.run_id, plan)

                self.assertTrue(preparing.wait(5))
                with self.assertRaises(ProjectError) as busy:
                    other.start('other', plan)
                self.assertEqual(busy.exception.status, 409)
            finally:
                resume.release()

            final = self.controller.wait(self.run_id)

        self.assertTrue(final.stop_requested)
        self.assertEqual(final.outcome, 'abort')
        self.assertFalse(self.controller.host.is_locked)
        self.factory.assert_not_called()

    def test_worker_with_revoked_reservation_cannot_capture(self):
        delayed = []

        def interrupt_before_ident(worker):
            delayed.append(worker)
            raise KeyboardInterrupt

        plan = self.plan()
        with (
            patch.object(threading.Thread, 'start', interrupt_before_ident),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.controller.start(self.run_id, plan)

        self.assertFalse(self.controller.host.is_locked)
        self.controller.start(self.run_id, plan)
        delayed[0].start()
        delayed[0].join(5)
        report, _ = self.results()

        self.assertFalse(delayed[0].is_alive())
        self.assertEqual(report['outcome'], 'success')
        self.factory.assert_called_once()

    def test_operator_stop_is_recorded_even_if_device_returns_idle(self):
        def stop_at_idle():
            status = self.sync.status()
            if status == 'IDLE' and self.sync.edges:
                self.controller.stop(self.run_id)
            return status

        self.devices.status.side_effect = stop_at_idle
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'abort')
        self.assertTrue(report['stop_requested'])
        self.assertEqual(report['last_device_status'], 'IDLE')
        self.assertEqual(len(rows), 8)

    def test_stop_at_previous_deadline_gets_a_full_confirmation_window(self):
        def hold_running():
            if self.sync.state == 'DISARMING':
                return 'RUNNING'
            return self.sync.status()

        def stop_on_deadline():
            snapshot = self.controller.snapshot(self.run_id)
            if snapshot.state == 'Draining' and not snapshot.stop_requested:
                self.elapsed += self.controller.drain_timeout
                self.controller.stop(self.run_id)

        self.devices.status.side_effect = hold_running
        self.on_tick = stop_on_deadline
        report, rows = self.capture_streams()

        self.devices.stop.assert_called_once()
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['faults'], [])
        self.assertEqual(len(rows), 8)

    def test_terminal_at_deadline_drains_frames_delivered_after_finish(self):
        self.document['capture']['start'] = 'physical'
        empty_reads = set()
        stop_time = None

        def stop():
            nonlocal stop_time
            stop_time = self.elapsed
            self.sync.stop()

        def delayed(camera, read):
            if not camera.finishing:
                return None
            if camera.slot not in empty_reads:
                empty_reads.add(camera.slot)
                return None
            return read()

        def status():
            if not self.streams:
                return 'IDLE'
            if stop_time is not None:
                self.elapsed = stop_time + self.controller.drain_timeout
                return 'ABORTED'

            self.controller.stop(self.run_id)
            self.sync.edges = 1
            return 'RUNNING'

        self.devices.status.side_effect = status
        self.devices.stop.side_effect = stop
        self.reads = {'cam7': delayed, 'cam0': delayed}
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'abort')
        self.assertTrue(report['terminal_confirmed'])
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['camera_slot'] for row in rows}, empty_reads)
        self.assertTrue(all(row['exposure_role'] == '' for row in rows))

    def test_stuck_free_run_stops_after_programmed_periods_and_grace(self):
        self.document['capture'].update(repetition_frequency_hz=4, warm_up_triggers=2)
        stop_times = []

        def missing_last(camera, read):
            packet = read()
            if isinstance(packet, Frame) and camera.order == 4:
                return None
            return packet

        def stuck_status():
            if self.sync.state == 'DISARMING':
                return 'RUNNING'
            return self.sync.status()

        def stop():
            stop_times.append(self.elapsed)
            self.sync.stop()

        def watchdog():
            if self.elapsed > 1.5:
                raise RuntimeError('Capture exceeded the test watchdog.')

        self.reads['cam7'] = missing_last
        self.devices.status.side_effect = stuck_status
        self.devices.stop.side_effect = stop
        self.on_tick = watchdog
        report, rows = self.capture_streams()

        self.devices.stop.assert_called_once()
        self.assertGreaterEqual(stop_times[0], 1 + self.controller.drain_timeout)
        self.assertLess(stop_times[0], 1.2)
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Free-run completion deadline expired.', report['faults'])
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.assertEqual(len(rows), 7)
        self.assertEqual(sum(row['sample'] == '1' for row in rows), 4)

    def overtrigger(self, policy):
        emitted = False

        def event(camera, read):
            nonlocal emitted
            if camera.order == 2 and not emitted:
                emitted = True
                return StreamEvent.OVERTRIGGER
            return read()

        self.document['capture']['on_overtrigger'] = policy
        self.reads['cam7'] = event
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['overtriggers'], 1)
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(sum(row['sample'] == '1' for row in rows), 4)
        return rows

    def test_overtrigger_stop_requests_one_abort(self):
        self.overtrigger('stop')
        self.devices.stop.assert_called_once()

    def test_overtrigger_continue_collects_remaining_frames(self):
        rows = self.overtrigger('continue')
        self.assertEqual(len(rows), 8)
        self.assertEqual(sum(row['sample'] == '' for row in rows), 4)
        self.devices.stop.assert_not_called()

    def test_continue_policy_stops_on_conflicting_identity_after_overtrigger(self):
        events = [StreamEvent.OVERTRIGGER]
        stop_states = []

        def conflict(camera, read):
            if camera.order == 2 and events:
                return events.pop()

            packet = read()
            if isinstance(packet, Frame) and camera.order == 3:
                return replace(packet, sample=99)
            return packet

        def stop():
            stop_states.append(self.sync.state)
            self.sync.stop()

        self.document['capture'].update(on_overtrigger='continue', samples=8)
        self.reads['cam7'] = conflict
        self.devices.stop.side_effect = stop
        report, rows = self.capture_streams()

        self.assertEqual(stop_states, ['RUNNING'])
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['overtriggers'], 1)
        self.assertIn('supplied sample 99', ' '.join(report['faults']))
        self.assertEqual(sum(row['sample'] == '1' for row in rows), 4)
        self.assertTrue(any(row['sample'] == '' for row in rows))

    def test_fast_camera_overtrigger_stops_while_peer_is_waiting(self):
        events = [StreamEvent.OVERTRIGGER]
        stop_states = []

        def delayed(camera, read):
            return read() if camera.finishing else None

        def overtrigger_after_pair(camera, read):
            if camera.order == 2 and events:
                return events.pop()
            return read()

        def stop():
            stop_states.append(self.sync.state)
            self.sync.stop()

        self.document['capture']['samples'] = 12
        self.reads = {'cam7': delayed, 'cam0': overtrigger_after_pair}
        self.devices.stop.side_effect = stop
        report, rows = self.capture_streams()

        self.assertEqual(stop_states, ['RUNNING'])
        self.assertLess(self.sync.edges, self.sync.total)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam0']['overtriggers'], 1)
        self.assertEqual(len(rows), self.sync.edges * 2)
        self.assertEqual(report['completed_samples'], 1)

        for slot in self.streams:
            stream = [row for row in rows if row['camera_slot'] == slot]
            labels = [(row['sample'], row['exposure_role']) for row in stream]
            self.assertEqual(labels[:2], [('1', 'A'), ('1', 'B')])
            self.assertTrue(all(label == ('', '') for label in labels[2:]))

    def test_fast_camera_writes_while_peer_is_still_waiting(self):
        self.document['capture'].update(samples=12, interframe_us=20_000)
        observed = []
        deadline = time.monotonic() + 10

        def wait_for_fast_stream(camera, read):
            if observed:
                return read()

            status = self.controller.snapshot(self.run_id)
            fast = next(item for item in status.cameras if item.slot == 'cam0')
            if fast.saved >= 5:
                folder = Path(status.output_directory)
                with (folder / 'frames.csv').open(newline='') as index:
                    observed.extend(csv.DictReader(index))
                return read()
            return None

        def advance(interval):
            if self.sync.edges >= 6 and not observed:
                if time.monotonic() >= deadline:
                    raise TimeoutError('The fast camera did not publish its frames.')
                time.sleep(0.001)
            else:
                self.tick(interval)

        self.pause = advance
        self.reads['cam7'] = wait_for_fast_stream
        with patch.object(acquisition, 'MAX_PENDING_FRAMES_PER_CAMERA', 4):
            report, rows = self.capture_streams()

        self.assertGreaterEqual(len(observed), 5, report['faults'])
        self.assertEqual({row['camera_slot'] for row in observed}, {'cam0'})
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(report['completed_samples'], 12)
        self.assertEqual(len(rows), 48)

    def test_missing_frame_preserves_partial_sample(self):
        def lose_last(camera, read):
            frame = read()
            if isinstance(frame, Frame) and camera.order == 4:
                return None
            return frame

        self.reads['cam7'] = lose_last
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['received'], 3)
        self.assertEqual(len(rows), 7)
        self.assertEqual(sum(row['sample'] == '' for row in rows), 3)

    def test_extra_frame_is_preserved_after_valid_samples(self):
        def extra_edge():
            if self.sync.state == 'DISARMING':
                self.sync.edges += 1
            return self.sync.status()

        self.devices.status.side_effect = extra_edge
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(row['sample'] == '' for row in rows), 2)

    def test_extra_frame_while_running_obeys_the_frame_fault_policy(self):
        def early_frames(camera, read):
            if self.sync.state != 'RUNNING' or camera.order >= 3:
                return read()

            camera.order += 1
            pixels = np.array([[7], [camera.order]], dtype=np.uint8)
            return Frame(camera.order, self.sync.roles[0], pixels)

        self.reads['cam7'] = early_frames
        self.document['capture']['mode'] = 'single_exposure'
        for policy, terminal in [('stop', 'ABORTED'), ('continue', 'IDLE')]:
            with self.subTest(policy=policy):
                self.document['capture']['on_overtrigger'] = policy
                self.run_id = str(uuid4())
                self.devices.reset_mock()
                self.sync.state = 'IDLE'

                report, rows = self.capture_streams()
                self.assertEqual(report['outcome'], 'failure')
                self.assertIn('cam7 supplied extra frames.', report['faults'])
                self.assertEqual(report['last_device_status'], terminal)
                self.assertEqual(self.devices.stop.call_count, int(policy == 'stop'))

                stream = [row for row in rows if row['camera_slot'] == 'cam7']
                self.assertEqual(len(stream), 3)
                self.assertEqual(stream[-1]['sample'], '')
                self.assertIn('unpaired_', stream[-1]['path'])
                if policy == 'continue':
                    roles = [row['exposure_role'] for row in stream[:2]]
                    self.assertEqual(roles, ['single_exposure'] * 2)
                    self.assertEqual(report['completed_samples'], 2)

    def test_transient_camera_errors_preserve_remaining_buffered_frames(self):
        for method in ('read', 'read_event'):
            with self.subTest(method=method):
                self.run_id = str(uuid4())
                self.devices.reset_mock()
                self.sync.state = 'IDLE'

                def open_camera(assignment):
                    camera = self.open_camera(assignment)
                    if camera.slot != 'cam7':
                        return camera

                    poll = getattr(camera, method)
                    failed = False

                    def lose_first_poll():
                        nonlocal failed
                        if self.sync.edges and not failed:
                            failed = True
                            raise OSError('transient grab error')
                        return poll()

                    setattr(camera, method, lose_first_poll)
                    return camera

                self.devices.open_camera.side_effect = open_camera
                report, rows = self.capture_streams()
                self.assertEqual(report['outcome'], 'failure')
                self.assertIn('transient grab error', ' '.join(report['faults']))
                self.devices.stop.assert_called_once()
                retained = [row for row in rows if row['camera_slot'] == 'cam7']
                self.assertEqual(len(retained), self.sync.edges)
                self.assertGreater(len(retained), 0)
                self.assert_unpaired_originals(retained)

    def test_camera_disconnect_preserves_other_stream(self):
        def disconnect(camera, read):
            if camera.order == 2 and self.sync.edges > camera.order:
                raise OSError('disconnected')
            return read()

        self.reads['cam7'] = disconnect
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('cam7 stream failed: disconnected', report['faults'])
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        self.assertGreater(len(rows), 4)
        self.devices.stop.assert_called_once()

    def test_overflow_preserves_recoverable_single_exposures(self):
        self.document['capture'].update(mode='single_exposure', samples=4)
        overflow = [StreamEvent.OVERFLOW]

        def event(camera, read):
            if camera.order == 1 and self.sync.edges > camera.order and overflow:
                return overflow.pop()
            return read()

        self.reads['cam7'] = event
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 1)
        self.assertIn('cam7 reported buffer overflow.', report['faults'])
        self.assertTrue(any('unpaired_' in row['path'] for row in rows))
        self.devices.stop.assert_called_once()

    def test_stop_after_first_indexed_frame_preserves_the_partial_pair(self):
        self.document['capture']['interframe_us'] = 50_000
        observed = []
        deadline = time.monotonic() + 10

        def pause(interval):
            if self.sync.edges != 1 or observed:
                self.tick(interval)
                return

            if time.monotonic() >= deadline:
                raise TimeoutError('The first camera frame was never indexed.')

            snapshot = self.controller.snapshot(self.run_id)
            if any(camera.saved for camera in snapshot.cameras):
                folder = Path(snapshot.output_directory)
                with (folder / 'frames.csv').open(newline='') as index:
                    observed.extend(csv.DictReader(index))
                self.controller.stop(self.run_id)
            else:
                time.sleep(0.001)

        self.pause = pause
        report, rows = self.capture()
        self.assertTrue(observed)
        self.assertEqual(report['outcome'], 'abort', report['faults'])
        self.devices.stop.assert_called_once()
        self.assertEqual(len(rows), 2)
        self.assert_unpaired_originals(rows)

    def test_operator_stop_and_terminal_observation_while_write_is_blocked(self):
        writing = self.processes.Event()
        release = self.processes.Event()
        aborted = threading.Event()
        hold_write = partial(gated_write, writing, release)

        def status():
            observed = self.sync.status()
            if observed == 'ABORTED':
                aborted.set()
            return observed

        def wait_at_first_pair(interval):
            if self.sync.edges < 2:
                self.tick(interval)

        self.devices.status.side_effect = status
        self.pause = wait_at_first_pair
        self.controller.drain_timeout = 5
        with instrument_writer(before=hold_write):
            self.controller.start(self.run_id, self.plan())
            try:
                self.assertTrue(writing.wait(5))
                self.controller.stop(self.run_id)
                self.assertTrue(aborted.wait(5))
                self.devices.stop.assert_called_once()
                self.assertTrue(self.controller.host.is_locked)
            finally:
                release.set()

            report, rows = self.results()

        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['abort_source'], 'operator')
        self.assertEqual(len(rows), 4)

    def test_full_writer_queue_allows_overtrigger_stop_before_write_resumes(self):
        writing = self.processes.Event()
        release = self.processes.Event()
        stopped = threading.Event()
        events = [StreamEvent.OVERTRIGGER]
        stop_states = []

        def event():
            if writing.is_set() and events:
                return events.pop()
            return None

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            if stream.slot == 'cam7':
                stream.read_event = event
            return stream

        def stop():
            stop_states.append(self.sync.state)
            self.sync.stop()
            stopped.set()

        def hold_at_pair(interval):
            if self.sync.edges < 2:
                self.tick(interval)

        self.devices.open_camera.side_effect = open_camera
        self.devices.stop.side_effect = stop
        self.pause = hold_at_pair
        with (
            patch('opencapture.acquisition.MAX_QUEUED_WRITES', 4),
            instrument_writer(before=partial(gated_write, writing, release)),
        ):
            self.controller.start(self.run_id, self.plan())
            try:
                self.assertTrue(stopped.wait(8))
                self.assertTrue(writing.is_set())
                self.assertEqual(stop_states, ['RUNNING'])
            finally:
                release.set()

            report, rows = self.results()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['overtriggers'], 1)
        self.assertEqual(len(rows), 4)

    def test_stalled_writer_is_gone_before_final_report_and_lock_release(self):
        writing = self.processes.Event()
        release = self.processes.Semaphore(0)
        stall = partial(stall_after_first_sample, writing, release)
        self.controller.write_timeout = 1

        # The last pair is still in the cameras when the first writer stalls.
        def hold_at_first_pair(interval):
            if self.sync.edges < 2:
                self.tick(interval)

        def buffered_tail(camera, read):
            if camera.order >= 2 and not camera.finishing:
                return None
            return read()

        def stop():
            self.sync.stop()
            self.sync.edges = self.sync.illuminated = 4

        self.pause = hold_at_first_pair
        self.reads = {'cam0': buffered_tail, 'cam7': buffered_tail}
        self.devices.stop.side_effect = stop
        with instrument_writer(after=stall):
            self.controller.start(self.run_id, self.plan())
            try:
                self.assertTrue(writing.wait(8))
                with self.controller.condition:
                    finished = self.controller.condition.wait_for(
                        lambda: self.controller.snapshot(self.run_id).state == 'Finalized',
                        timeout=5,
                    )

                self.assertTrue(finished, 'Run still waiting on the stalled write.')
                self.assertFalse(self.controller.host.is_locked)
                self.assertFalse(self.processes.active_children())
            finally:
                release.release()

        report, rows = self.results()
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Writer deadline expired', ' '.join(report['faults']))
        self.devices.stop.assert_called_once()
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)
        for counts in report['cameras'].values():
            self.assertEqual(counts['saved'], 4)

        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertEqual(len(list(folder.rglob('*.tif'))), len(rows))

    def test_writer_exit_after_commit_recounts_and_saves_buffered_tail(self):
        def hold_first_pair(interval):
            if self.sync.edges < 2:
                self.tick(interval)

        def stop():
            self.sync.stop()
            self.sync.edges = self.sync.illuminated = 4

        self.pause = hold_first_pair
        self.devices.stop.side_effect = stop
        with instrument_writer(after=exit_after_committed_frame):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Lost the dataset writer connection.', report['faults'])
        self.assertEqual(report['completed_samples'], 2)
        self.devices.stop.assert_called_once()
        self.assertEqual(len({row['path'] for row in rows}), 8)
        for slot, counts in report['cameras'].items():
            orders = [row['acquisition_order'] for row in rows if row['camera_slot'] == slot]
            self.assertEqual(orders, ['1', '2', '3', '4'])
            self.assertEqual(counts['saved'], len(orders))

    def test_interrupted_tiff_encoder_reclaims_only_owned_staging(self):
        self.controller.write_timeout = 1
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        with instrument_writer(StalledTiffDataset, entered=entered, release=release):
            self.controller.start(self.run_id, self.plan())
            try:
                self.assertTrue(entered.wait(8))
                folder = Path(self.controller.snapshot(self.run_id).output_directory)
                (staged,) = folder.rglob('*.tmp')
                with open_dataset_input(staged) as stream:
                    self.assertEqual(stream.read(), b'partial TIFF')

                unrelated = staged.with_name('operator.tmp')
                unrelated.write_bytes(b'keep')
                report, rows = self.results()
            finally:
                release.release()
                self.controller.wait(self.run_id)

        self.assertEqual(report['outcome'], 'failure')
        self.assertTrue(rows)
        self.assertEqual(list(folder.rglob('*.tmp')), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b'keep')

    def test_progressing_csv_scan_and_rewrite_can_exceed_five_seconds_each(self):
        with instrument_writer(SlowIndexDataset, stall=False):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(row['sample'] for row in rows))

    def test_absent_tiff_scan_renews_deadline_only_on_progress(self):
        self.controller.write_timeout = 1.5
        stalled = self.processes.Event()
        release = self.processes.Semaphore(0)
        plan = self.plan()
        run = acquisition._Run(self.run_id, plan, self.controller)
        run.dataset = SlowAbsentFiles(plan, self.roots)
        outstanding = [
            {
                'camera_slot': 'cam7',
                'acquisition_order': order,
                'sample': None,
                'exposure_role': None,
            }
            for order in range(1, 9)
        ]

        with instrument_writer(SlowAbsentFiles, stall=stalled, release=release):
            try:
                started = time.monotonic()
                _, _, absent, _ = run.run_metadata_io(acquisition._recover_index, outstanding)
                self.assertGreater(time.monotonic() - started, 5)
                self.assertEqual(absent, {('cam7', order) for order in range(1, 9)})

                stalled.set()
                with self.assertRaisesRegex(RuntimeError, 'deadline expired'):
                    run.run_metadata_io(acquisition._recover_index, outstanding)
                self.assertIsNone(run.writer)
            finally:
                release.release()
                run.close_writer(terminate=True)
                run.close_dataset()

    def test_stalled_index_replacement_times_out_and_reclaims_staging(self):
        self.controller.write_timeout = 1.5
        release = self.processes.Semaphore(0)
        try:
            with instrument_writer(SlowIndexDataset, stall=True, release=release):
                report, rows = self.capture()
        finally:
            release.release()

        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertIn('Dataset I/O deadline expired', ' '.join(report['faults']))
        self.assertEqual(list(folder.rglob('*.tmp')), [])
        self.assertEqual(len(rows), 8)
        self.assert_unpaired_originals(rows)

    def test_stalled_unpublished_frame_is_retried_from_retained_pixels(self):
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        self.controller.write_timeout = 1

        with instrument_writer(before=partial(stall_first_attempt, entered, release)):
            try:
                report, rows = self.capture()
            finally:
                release.release()

        self.assertTrue(entered.is_set())
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Writer deadline expired', ' '.join(report['faults']))
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row['path'] for row in rows}), 8)
        self.assertEqual(report['completed_samples'], 2)
        for counts in report['cameras'].values():
            self.assertEqual(counts['saved'], 4)

    def test_stop_retains_free_run_edges_due_since_last_status(self):
        requested = False

        def between_polls():
            nonlocal requested
            if self.sync.edges == 2 and not requested:
                requested = True
                self.elapsed += 1
                self.controller.stop(self.run_id)

        self.document['capture']['samples'] = 4
        self.on_tick = between_polls
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'abort')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)
        self.devices.stop.assert_called_once()

    def test_slow_writer_can_finish_after_a_timed_sequence(self):
        idle = self.processes.Event()
        writing = self.processes.Event()

        def status():
            observed = self.sync.status()
            if observed == 'IDLE' and self.sync.edges:
                idle.set()
            return observed

        def tick(interval):
            self.elapsed += 0.025 if self.sync.state == 'RUNNING' else interval

        self.document['capture'].update(samples=20, repetition_frequency_hz=100)
        self.devices.status.side_effect = status
        self.pause = tick
        with (
            patch('opencapture.acquisition.MAX_QUEUED_WRITES', 4),
            instrument_writer(before=partial(gated_write, writing, idle)),
        ):
            report, rows = self.capture()

        self.devices.stop.assert_not_called()
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 20)
        self.assertEqual(len(rows), 80)

    def test_repeated_writer_capacity_waits_leave_camera_drain_time(self):
        permit = self.processes.Semaphore(0)
        written = self.processes.Semaphore(0)
        delayed_writes = 0

        def wait_for_capacity(interval):
            nonlocal delayed_writes
            camera = self.streams['cam7']
            if camera.finishing and camera.order > delayed_writes:
                permit.release()
                if not written.acquire(timeout=3):
                    raise RuntimeError('Writer did not publish the permitted frame.')

                delayed_writes += 1
                self.elapsed += self.controller.drain_timeout / 3
            self.tick(interval)

        def backlog(camera, read):
            return read() if camera.finishing else None

        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        self.document['capture'].update(mode='single_exposure', samples=12)
        self.reads['cam7'] = backlog
        self.pause = wait_for_capacity
        with (
            patch('opencapture.acquisition.MAX_QUEUED_WRITES', 1),
            instrument_writer(
                before=partial(wait_for_permit, permit),
                after=partial(acknowledge_write, written),
            ),
        ):
            report, rows = self.capture()

        self.assertEqual(delayed_writes, 12)
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 12)
        self.assertEqual(len(rows), 12)

    def test_terminal_extra_frames_have_a_deadline_under_backpressure(self):
        self.check_unsolicited_frames(samples=1)

    def test_early_stop_bounds_unsolicited_frames_below_the_planned_count(self):
        self.check_unsolicited_frames(samples=100_000, stop_early=True)

    def test_early_idle_drains_late_transfer_and_bounds_unsolicited_frames(self):
        self.check_unsolicited_frames(samples=100_000)

    def test_stop_with_slow_writer_preserves_buffer_after_latch_failure(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        cutoff = Mock()

        def buffered_basler(camera, stream):
            def finish_by(deadline):
                camera.finish()
                stream.finish_by(deadline)

            camera.finish_by = finish_by
            camera.stop_accepting_triggers = stream.stop_accepting_triggers
            stream.camera.AcquisitionStop.Execute = cutoff
            latch = stream.adapter.timestamp_latch

            def read_latch(slot):
                if camera.order == 2:
                    raise OSError('Timestamp latch unavailable.')
                return latch(slot)

            stream.adapter.timestamp_latch = read_latch

        def stop_after_burst():
            if self.sync.state == 'DISARMING':
                self.controller.stop(self.run_id)

        def wait_for_storage(interval):
            run = self.controller._active
            if run.terminal and run.writer_full:
                self.elapsed += self.controller.drain_timeout
            self.tick(interval)

        def slow_save(dataset, pixels, **identity):
            time.sleep(0.025)
            return save(dataset, pixels, **identity)

        self.on_tick = stop_after_burst
        self.pause = wait_for_storage
        save = RunDataset.save_frame
        with (
            patch.object(acquisition, 'MAX_QUEUED_WRITES', 1),
            patch.object(RunDataset, 'save_frame', slow_save),
        ):
            report, rows = self.timestamped_run(
                'single_exposure',
                0,
                samples=4,
                deliver_on_drain=True,
                setup_stream=buffered_basler,
            )

        cutoff.assert_called_once()
        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['saved'], 4)
        self.assertEqual(len(rows), 4)
        self.assert_unpaired_originals(rows[1:])

    def check_unsolicited_frames(self, samples, stop_early=False):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        self.document['capture'].update(mode='single_exposure', samples=samples)
        written = self.processes.Semaphore(0)
        permitted = 0
        early_idle = samples > 1 and not stop_early

        def unsolicited(camera, read):
            if not camera.finishing:
                if samples > 1 and camera.order == 0:
                    return read()
                return None
            if camera.order >= 20:
                raise RuntimeError('Test watchdog reached twenty extra frames.')

            if camera.order < camera.end_order:
                return read()

            # This faulty adapter delivers another frame even after disarm.
            camera.order += 1
            order = camera.order
            pixels = np.array([[7, order], [order, 255]], dtype=np.uint8)
            return Frame(order, 'single_exposure', pixels)

        def slow_writer(interval):
            nonlocal permitted
            if self.streams['cam7'].order > permitted:
                if not written.acquire(timeout=3):
                    raise RuntimeError('Writer did not publish the permitted frame.')

                permitted += 1
                self.elapsed += self.controller.drain_timeout / 3
                if permitted == 1 and samples > 1:
                    if stop_early:
                        self.controller.stop(self.run_id)
                    else:
                        self.sync.state = 'IDLE'
                        self.sync.edges = self.sync.illuminated = 2
            self.tick(interval)

        self.reads['cam7'] = unsolicited
        self.pause = slow_writer
        with (
            patch('opencapture.acquisition.MAX_QUEUED_WRITES', 1),
            instrument_writer(
                before=slow_write,
                after=partial(acknowledge_write, written),
            ),
        ):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        if stop_early:
            self.devices.stop.assert_called_once()
        else:
            self.devices.stop.assert_not_called()

        deadline_fault = 'cam7 supplied frames past the terminal drain deadline.'
        self.assertIn(deadline_fault, report['faults'])
        self.assertLess(len(rows), 20)
        self.assertGreater(len(rows), 1)
        confirmed = 2 if early_idle else 1
        self.assertEqual(report['completed_samples'], confirmed, report)
        self.assertEqual(report['cameras']['cam7']['saved'], len(rows))
        self.assertEqual(rows[confirmed - 1]['sample'], str(confirmed))
        self.assertTrue(all(row['sample'] == '' for row in rows[confirmed:]))

    def test_writer_error_preserves_successful_tiffs_and_counts(self):
        with instrument_writer(before=fail_third_frame):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['saved'], 3)
        self.assertEqual(report['cameras']['cam7']['received'], 4)
        self.assertEqual(len(rows), 7)
        self.assertIn('cam7 write failed at frame 3: disk full', report['faults'])
        self.assertTrue(self.controller.snapshot(self.run_id).report_pending)

        self.controller.retry_cleanup(self.run_id)
        recovered, rows = self.results()
        self.assertFalse(self.controller.snapshot(self.run_id).report_pending)
        self.assertEqual(recovered['cameras']['cam7']['saved'], 4)
        self.assertEqual(len({row['path'] for row in rows}), 8)

    def test_full_recovery_queue_drains_each_camera_after_storage_returns(self):
        def stop():
            self.sync.stop()
            self.sync.edges = self.sync.illuminated = self.sync.total

        self.devices.stop.side_effect = stop
        with (
            patch.object(acquisition, 'MAX_QUEUED_WRITES', 1),
            patch.object(acquisition, 'MAX_PENDING_FRAMES_PER_CAMERA', 1),
        ):
            with instrument_writer(before=volume_full):
                self.controller.start(self.run_id, self.plan())
                final = self.controller.wait(self.run_id)
                self.assertTrue(final.cleanup_required or final.report_pending)
                with self.assertRaises(ProjectError):
                    self.controller.retry_cleanup(self.run_id)

            self.controller.retry_cleanup(self.run_id)
            report, rows = self.results()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row['path'] for row in rows}), 8)
        for counts in report['cameras'].values():
            self.assertEqual(counts['received'], 4)
            self.assertEqual(counts['saved'], 4)

    def test_repeated_write_failure_and_unavailable_index_retain_original(self):
        readable = self.processes.Event()
        readable.set()
        restored = self.processes.Event()
        fail = partial(fail_write_then_index, self.processes.Event(), readable, restored)
        with instrument_writer(UnavailableIndex, available=readable, before=fail):
            report, initial_rows = self.capture()
            self.assertEqual(len(initial_rows), 7)
            self.assertIn('index offline', ' '.join(report['faults']))
            with self.assertRaises(ProjectError):
                self.controller.retry_cleanup(self.run_id)
            self.assertTrue(self.controller.snapshot(self.run_id).report_pending)

            restored.set()
            readable.set()
            self.controller.retry_cleanup(self.run_id)
            report, rows = self.results()

        self.assertFalse(self.controller.snapshot(self.run_id).report_pending)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row['path'] for row in rows}), 8)
        recovered = [
            row for row in rows
            if row['camera_slot'] == 'cam7' and row['acquisition_order'] == '3'
        ]
        (frame,) = recovered
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        pixels = read_frame(folder / frame['path'])
        self.assertEqual(pixels.tolist(), [[7, 2], [3, 255]])

    def test_replacement_writer_exit_recovers_published_tiff_identity(self):
        with instrument_writer(DisconnectedReplacementDataset, first_exit=self.processes.Event()):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Writer recovery deadline expired.', report['faults'])
        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        published = {path.relative_to(folder).as_posix() for path in folder.rglob('*.tif')}
        self.assertEqual(published, {row['path'] for row in rows})
        received = {
            (slot, str(order))
            for slot, counts in report['cameras'].items()
            for order in range(1, counts['received'] + 1)
        }
        self.assertIn(('cam7', '2'), received)
        indexed = {(row['camera_slot'], row['acquisition_order']) for row in rows}
        self.assertEqual(indexed, received)

    def test_confirmed_unpublished_frame_retries_after_acknowledged_error(self):
        failed = False
        save = RunDataset.save_frame

        def interrupted(dataset, pixels, **identity):
            nonlocal failed
            if not failed and identity['acquisition_order'] == 4:
                failed = True
                raise OSError('temporary storage failure')
            return save(dataset, pixels, **identity)

        with patch.object(RunDataset, 'save_frame', interrupted):
            report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('temporary storage failure', ' '.join(report['faults']))
        self.assertEqual(len(rows), 8)
        self.assertEqual(report['completed_samples'], 2)

    def test_failed_index_append_preserves_subsequent_rows(self):
        with instrument_writer(PartialIndexDataset):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('partial index append', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)
        for slot, counts in report['cameras'].items():
            orders = [
                int(row['acquisition_order'])
                for row in rows
                if row['camera_slot'] == slot
            ]
            self.assertEqual(sorted(orders), [1, 2, 3, 4])
            self.assertEqual(counts['saved'], len(orders))

        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertEqual(len(list(folder.rglob('*.tif'))), 8)

    def test_final_incomplete_index_row_is_repaired_without_another_append(self):
        last_slot = self.document['cameras'][-1]['alias']
        with instrument_writer(PartialIndexDataset, failed_identity=(last_slot, 4)):
            report, rows = self.capture()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Could not roll back the index', ' '.join(report['faults']))
        self.assertEqual(report['cameras'][last_slot]['saved'], 4)
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)

        folder = Path(self.controller.snapshot(self.run_id).output_directory)
        self.assertTrue((folder / 'frames.csv').read_bytes().endswith(b'\n'))
        self.assertEqual(len(list(folder.rglob('*.tif'))), 8)

    def test_setup_io_deadlines_release_the_host_before_any_device_opens(self):
        self.controller.write_timeout = 1
        for operation in ('allocation', 'stat', 'images', 'experiment.yaml', 'run.yaml'):
            with self.subTest(operation=operation):
                entered = self.processes.Event()
                release = self.processes.Semaphore(0)
                with instrument_writer(
                    StalledMetadataDataset,
                    operation=operation,
                    entered=entered,
                    release=release,
                ):
                    self.controller.start(operation, self.plan())
                    try:
                        self.assertTrue(entered.wait(8))
                        self.assertEqual(self.controller.snapshot(operation).state, 'Preparing')
                        with self.controller.condition:
                            finished = self.controller.condition.wait_for(
                                lambda: self.controller.snapshot(operation).state == 'Finalized',
                                timeout=8,
                            )
                        self.assertTrue(finished)
                    finally:
                        release.release()
                        final = self.controller.wait(operation)

                self.assertEqual(final.outcome, 'failure')
                self.assertIn('Dataset I/O deadline expired', ' '.join(final.faults))
                self.factory.assert_not_called()
                self.assertFalse(self.processes.active_children())
                with CalibrationService(Mock(), lock_path=self.lock).host:
                    self.assertFalse(self.controller.host.is_locked)

                if operation == 'allocation':
                    self.assertIsNone(final.output_directory)
                else:
                    folder = Path(final.output_directory)
                    report = yaml.safe_load((folder / 'run.yaml').read_bytes())
                    self.assertEqual(report['outcome'], final.outcome)
                    self.assertFalse(report['started'])
                    self.assertEqual(list(folder.rglob('*.tif')), [])

    def test_failed_index_header_reports_the_allocated_folder(self):
        with instrument_writer(StalledMetadataDataset, operation='header'):
            self.controller.start(self.run_id, self.plan())
            final = self.controller.wait(self.run_id)

        self.factory.assert_not_called()
        self.assertFalse(self.controller.host.is_locked)
        folder = Path(final.output_directory)
        self.assertTrue((folder / 'images' / 'cam7').is_dir())
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['run_id'], self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('frame index header', ' '.join(report['faults']))

    @unittest.skipUnless(os.name == 'posix', 'mkdir and open are separate on POSIX')
    def test_created_directory_is_recovered_when_first_open_fails_or_stalls(self):
        self.controller.write_timeout = 1
        for operation in ('failed_open', 'stalled_open'):
            with self.subTest(operation=operation):
                release = self.processes.Semaphore(0)
                entered = self.processes.Event()
                with instrument_writer(
                    StalledMetadataDataset,
                    operation=operation,
                    release=release,
                    entered=entered,
                ):
                    self.controller.start(operation, self.plan())
                    try:
                        final = self.controller.wait(operation)
                    finally:
                        release.release()

                self.assertEqual(final.outcome, 'failure')
                self.factory.assert_not_called()
                self.assertFalse(self.controller.host.is_locked)
                folder = Path(final.output_directory)
                report = yaml.safe_load((folder / 'run.yaml').read_bytes())
                self.assertEqual(report['run_id'], operation)
                self.assertEqual(report['outcome'], final.outcome)
                if operation == 'stalled_open':
                    self.assertTrue(entered.is_set())
                    self.assertIn('I/O deadline expired', ' '.join(final.faults))
                else:
                    self.assertIn('Cannot open newly created directory', ' '.join(final.faults))

    def test_failed_directory_stat_uses_the_created_directory_handle(self):
        with instrument_writer(StalledMetadataDataset, operation='failed_stat'):
            self.controller.start(self.run_id, self.plan())
            final = self.controller.wait(self.run_id)

        self.factory.assert_not_called()
        self.assertFalse(self.controller.host.is_locked)
        folder = Path(final.output_directory)
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['run_id'], self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('directory attributes unavailable', ' '.join(report['faults']))

    def test_allocation_receipt_pins_failure_report_after_handle_loss(self):
        with instrument_writer(StalledMetadataDataset, operation='allocated'):
            self.controller.start(self.run_id, self.plan())
            final = self.controller.wait(self.run_id)

        self.factory.assert_not_called()
        self.assertFalse(self.controller.host.is_locked)
        folder = Path(final.output_directory)
        self.assertEqual(list((self.root / 'runs').iterdir()), [folder])
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['run_id'], self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('handle could not be transferred', ' '.join(report['faults']))

    def test_allocation_report_survives_deferred_writer_exit(self):
        with (
            instrument_writer(StalledMetadataDataset, operation='allocated'),
            patch.object(
                acquisition._DatasetWriter,
                'close',
                side_effect=OSError('writer exit unconfirmed'),
            ),
        ):
            self.controller.start(self.run_id, self.plan())
            pending = self.controller.wait(self.run_id)

        self.assertTrue(pending.cleanup_required)
        self.assertIn('handle could not be transferred', ' '.join(pending.faults))
        self.assertIn('writer exit unconfirmed', ' '.join(pending.faults))
        self.controller.retry_cleanup(self.run_id)

        final = self.controller.snapshot(self.run_id)
        folder = Path(final.output_directory)
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['run_id'], self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(final.report_pending)
        self.assertFalse(self.controller.host.is_locked)
        self.factory.assert_not_called()

    def test_committed_final_report_survives_timeout_waiting_for_reply(self):
        self.controller.write_timeout = 1
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        with instrument_writer(
            StalledMetadataDataset,
            operation='published',
            entered=entered,
            release=release,
        ):
            try:
                report, rows = self.capture()
            finally:
                release.release()

        self.assertTrue(entered.is_set())
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['faults'], [])
        self.assertEqual(len(rows), 8)
        self.assertFalse(self.processes.active_children())

    def test_revises_mismatched_final_report_after_uncertain_publication(self):
        with instrument_writer(LostReportAcknowledgement, stale_report=True):
            report, rows = self.capture()

        final = self.controller.snapshot(self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(report['faults'], list(final.faults))
        self.assertIn('acknowledgement lost', ' '.join(final.faults))
        self.assertEqual(len(rows), 8)

    def check_stalled_metadata(self, operation):
        writing = self.processes.Event()
        release_write = self.processes.Semaphore(0)
        metadata = self.processes.Event()
        release_metadata = self.processes.Semaphore(0)
        self.controller.write_timeout = 1
        fixture = instrument_writer(
            StalledMetadataDataset,
            after=partial(stall_after_first_sample, writing, release_write),
            operation=operation,
            entered=metadata,
            release=release_metadata,
        )

        snapshots = []
        responsive = threading.Event()

        def observe():
            snapshots.append(self.controller.snapshot(self.run_id))
            self.controller.stop(self.run_id)
            responsive.set()
            snapshots.append(self.controller.wait(self.run_id))

        with fixture:
            self.controller.start(self.run_id, self.plan())
            observer = threading.Thread(target=observe)
            try:
                self.assertTrue(writing.wait(8))
                self.assertTrue(metadata.wait(8))
                observer.start()
                self.assertTrue(responsive.wait(0.8))
                # A lost report can require two fresh writers for readback.
                observer.join(20)
                self.assertFalse(observer.is_alive())
            finally:
                release_metadata.release()
                release_write.release()
                if observer.ident is not None:
                    observer.join(10)

        pending, final = snapshots
        self.assertEqual(pending.state, 'Draining')
        self.assertEqual(final.state, 'Finalized')
        self.assertEqual(final.outcome, 'failure')
        self.assertIn('Dataset I/O deadline expired', ' '.join(final.faults))
        self.assertFalse(self.processes.active_children())
        calibration = CalibrationService(Mock(), lock_path=self.lock)
        with calibration.host:
            self.assertTrue(calibration.host.is_locked)

        folder = Path(final.output_directory)
        # Recovering the index makes the four queued tail frames writable.
        expected_tiffs = 4 if operation == 'index' else 8
        self.assertEqual(len(list(folder.rglob('*.tif'))), expected_tiffs)
        return yaml.safe_load((folder / 'run.yaml').read_bytes())

    def test_stalled_index_recounts_and_saves_retained_frames_on_retry(self):
        report = self.check_stalled_metadata('index')
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Could not reconcile frames.csv', ' '.join(report['faults']))
        final = self.controller.snapshot(self.run_id)
        self.assertTrue(final.report_pending)
        self.controller.retry_cleanup(self.run_id)

        recovered = self.controller.snapshot(self.run_id)
        self.assertFalse(recovered.report_pending)
        self.assertEqual(recovered.outcome, 'failure')
        self.assertEqual(recovered.faults, final.faults)
        folder = Path(recovered.output_directory)
        updated = yaml.safe_load((folder / 'run.yaml').read_bytes())
        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))

        self.assertEqual(len(rows), len(list(folder.rglob('*.tif'))))
        for camera in recovered.cameras:
            count = sum(row['camera_slot'] == camera.slot for row in rows)
            self.assertEqual(count, camera.received)
            self.assertEqual(count, camera.saved)
            self.assertEqual(updated['cameras'][camera.slot]['saved'], count)

    def test_stalled_final_report_releases_host_with_failed_snapshot(self):
        report = self.check_stalled_metadata('report')
        self.assertEqual(report['state'], 'Preparing')
        before = self.controller.snapshot(self.run_id)
        self.assertTrue(before.report_pending)
        self.controller.retry_cleanup(self.run_id)
        final = self.controller.snapshot(self.run_id)
        self.assertFalse(final.report_pending)
        folder = Path(final.output_directory)
        recovered = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(recovered['state'], final.state)
        self.assertEqual(recovered['outcome'], final.outcome)
        self.assertEqual(recovered['faults'], list(final.faults))

    def test_last_drain_confirmation_just_before_deadline(self):
        finish_time = None

        def near_deadline(camera, read):
            nonlocal finish_time
            if camera.finishing and finish_time is None:
                finish_time = self.elapsed

            packet = read()
            if packet is StreamEvent.DRAINED:
                self.elapsed = finish_time + self.controller.drain_timeout - 0.001
            return packet

        self.reads['cam7'] = near_deadline
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)

    def test_frame_start_empty_poll_straddles_transfer_grace(self):
        self.document['cameras'].pop()
        self.document['opensync']['outputs'][2] = 'unassigned'
        empty_polls = []

        def open_stream(assignment):
            camera = self.open_camera(assignment)
            read = camera.read
            stream = BaslerStream(assignment, ('single_exposure',), Mock())
            stream.frame_start_counter = True
            stream.camera = Mock()
            stream.camera.IsCameraDeviceRemoved.return_value = False
            stream.camera.GetGrabResultWaitObject.return_value.Wait.return_value = False

            def finish_by(deadline):
                camera.finish()
                stream.finish_by(deadline)

            def read_frame():
                packet = read()
                if packet is not StreamEvent.DRAINED:
                    return packet

                before = stream.finish_deadline - 0.001
                poll_time = self.elapsed if empty_polls else before
                with patch.object(time, 'monotonic', return_value=poll_time):
                    packet = stream.read()

                empty_polls.append(packet)
                self.elapsed = max(self.elapsed, stream.finish_deadline + 0.001)
                return packet

            camera.read = read_frame
            camera.finish_by = finish_by
            return camera

        self.devices.open_camera.side_effect = open_stream
        self.document['capture']['mode'] = 'single_exposure'
        report, rows = self.capture_streams()

        self.assertEqual(empty_polls, [None, StreamEvent.DRAINED])
        self.assertEqual(report['outcome'], 'success', report['faults'])
        self.assertEqual(len(rows), 2)

    def test_drain_deadline_preserves_completed_tiffs(self):
        def never_drained(camera, read):
            packet = read()
            return None if packet is StreamEvent.DRAINED else packet

        self.reads['cam7'] = never_drained
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertTrue(report['terminal_confirmed'])
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)
        self.assertIn('Drain deadline', ' '.join(report['faults']))

    def test_drain_timeout_preserves_queued_frames_from_a_healthy_peer(self):
        available_at = None

        def stall_after_first_pair(camera, read):
            if camera.order == 2:
                return None
            return read()

        def delayed_tail(camera, read):
            nonlocal available_at
            if camera.order == 4:
                if not camera.finishing:
                    return None
                if available_at is None:
                    available_at = self.elapsed + self.controller.drain_timeout + 0.02
                if self.elapsed < available_at:
                    return None
            return read()

        self.document['capture']['samples'] = 4
        self.reads['cam7'] = stall_after_first_pair
        self.reads['cam0'] = delayed_tail
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Drain deadline', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(report['cameras']['cam7']['saved'], 2)
        self.assertEqual(report['cameras']['cam0']['saved'], 8)

        paired = [row for row in rows if row['sample'] == '1']
        self.assertEqual(len(paired), 4)
        unresolved = [row for row in rows if row['sample'] == '']
        self.assertEqual(len(unresolved), 6)
        for order, row in enumerate(unresolved, 3):
            self.assertEqual(row['camera_slot'], 'cam0')
            self.assertEqual(row['exposure_role'], '')
            self.assertEqual(row['path'], f'images/cam0/unpaired_{order:06d}.tif')

    def test_failed_finish_keeps_reading_buffered_frames(self):
        def buffered(camera, read):
            return read() if camera.finishing else None

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            if stream.slot != 'cam7':
                return stream

            finish = stream.finish

            def failed_finish():
                finish()
                raise OSError('finish acknowledgement lost')

            stream.finish = failed_finish
            return stream

        self.reads['cam7'] = buffered
        self.devices.open_camera.side_effect = open_camera
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('cam7 drain failed: finish acknowledgement lost', report['faults'])
        self.assertEqual(report['cameras']['cam7']['saved'], 4)
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(row['sample'] == '' for row in rows))

    def test_lost_arm_acknowledgement_preserves_buffered_frame(self):
        def open_camera(assignment):
            stream = self.open_camera(assignment)
            arm = stream.arm

            def lost_acknowledgement():
                arm()
                self.sync.edges = 1
                raise OSError('arm acknowledgement lost')

            stream.arm = lost_acknowledgement
            return stream

        self.devices.open_camera.side_effect = open_camera
        report, rows = self.capture_streams()

        self.devices.open_camera.assert_called_once()
        self.devices.start.assert_not_called()
        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('arm acknowledgement lost', report['faults'][0])
        (frame,) = rows
        self.assertEqual((frame['sample'], frame['exposure_role']), ('', ''))
        self.assertIn('unpaired_000001.tif', frame['path'])

    def test_wrong_serial_is_closed_before_any_frame_can_be_attributed(self):
        def wrong_serial(assignment):
            stream = self.open_camera(assignment)
            if stream.slot == 'cam7':
                stream.serial = 'other'
                stream.read = Mock(side_effect=AssertionError('Wrong camera polled'))
            return stream

        self.devices.open_camera.side_effect = wrong_serial
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Camera identity', report['faults'][0])
        self.assertFalse(rows)
        self.streams['cam7'].read.assert_not_called()
        self.devices.start.assert_not_called()

    def test_late_terminal_observation_releases_buffered_frames(self):
        self.document['capture']['start'] = 'physical'
        stopped_at = None
        empty_reads = set()

        def stop():
            nonlocal stopped_at
            stopped_at = self.elapsed
            self.sync.stop()

        def status():
            if not self.streams:
                return 'IDLE'
            if stopped_at is None:
                self.sync.edges = 2
                self.controller.stop(self.run_id)
                return 'RUNNING'
            if self.elapsed < stopped_at + 2 * self.controller.drain_timeout - 0.005:
                return 'ABORTING'
            return 'ABORTED'

        def buffered(camera, read):
            if not camera.finishing:
                return None
            if camera.slot not in empty_reads:
                empty_reads.add(camera.slot)
                self.elapsed += 0.01
                return None
            return read()

        self.reads = {'cam0': buffered, 'cam7': buffered}
        self.devices.status.side_effect = status
        self.devices.stop.side_effect = stop
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('without a confirmed synchronizer stop', ' '.join(report['faults']))
        self.assertTrue(report['terminal_confirmed'])
        self.assertEqual(report['last_device_status'], 'ABORTED')
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['sample'] == '' and row['exposure_role'] == '' for row in rows))

    def test_unconfirmed_stop_disarms_and_preserves_buffered_pair(self):
        def status():
            if self.sync.edges >= 2:
                raise OSError('status unavailable')
            return self.sync.status()

        def buffered(camera, read):
            return read() if camera.finishing else None

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            error = OSError('cutoff acknowledgement lost') if stream.slot == 'cam7' else None
            stream.stop_accepting_triggers = Mock(side_effect=error)
            return stream

        self.devices.open_camera.side_effect = open_camera
        self.reads = {'cam0': buffered, 'cam7': buffered}
        self.devices.status.side_effect = status
        report, rows = self.capture_streams()

        self.devices.stop.assert_called_once()
        for stream in self.streams.values():
            stream.stop_accepting_triggers.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['terminal_confirmed'])
        self.assertIn('cutoff acknowledgement lost', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['sample'] == '' and row['exposure_role'] == '' for row in rows))

    def test_late_abort_observation_freezes_buffered_sample(self):
        def delayed(camera, read):
            return read() if camera.finishing else None

        def status():
            if self.sync.state == 'ABORT_REQUESTED':
                self.elapsed += self.controller.drain_timeout + 0.001
                return 'ABORTED'
            return self.sync.status()

        def stop_after_pair():
            if self.sync.edges == 2:
                self.controller.stop(self.run_id)

        self.reads = {'cam0': delayed, 'cam7': delayed}
        self.devices.status.side_effect = status
        self.on_tick = stop_after_pair
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertTrue(report['terminal_confirmed'])
        self.assertIn('observed after the deadline', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 4)
        self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def test_physical_abort_and_interrupted_frame_in_the_same_poll(self):
        def interrupted(camera, read):
            packet = read()
            if isinstance(packet, Frame) and camera.order == 1:
                self.sync.state = 'ABORTED'
                return replace(packet, sample=sample, role=role)
            return packet

        self.document['capture']['start'] = 'physical'
        self.reads['cam7'] = interrupted
        cases = (
            (None, None, 'abort'),
            (1, None, 'abort'),
            (None, 'A', 'abort'),
            (99, None, 'failure'),
            (None, 'B', 'failure'),
        )
        for sample, role, outcome in cases:
            with self.subTest(sample=sample, role=role):
                self.run_id = str(uuid4())
                self.devices.reset_mock()
                self.sync.state = 'IDLE'
                report, rows = self.capture_streams()

                self.devices.stop.assert_not_called()
                self.assertEqual(report['outcome'], outcome)
                self.assertEqual(report['abort_source'], 'synchronizer')
                self.assertEqual(bool(report['faults']), outcome == 'failure')
                self.assertEqual(report['completed_samples'], 0)
                self.assertTrue(rows)
                self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def test_stream_end_and_first_idle_in_the_same_poll(self):
        ended = set()

        def end_at_last_frame(camera, read):
            if camera.order == self.sync.total:
                ended.add(camera.slot)
                return StreamEvent.DRAINED
            return read()

        def status():
            if ended:
                return 'IDLE'
            if self.sync.state == 'DISARMING':
                return 'RUNNING'
            return self.sync.status()

        self.reads = {'cam0': end_at_last_frame, 'cam7': end_at_last_frame}
        self.devices.status.side_effect = status
        report, rows = self.capture_streams()

        self.devices.stop.assert_not_called()
        self.assertEqual(ended, {'cam0', 'cam7'})
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(report['completed_samples'], 2)
        self.assertEqual(len(rows), 8)

    def test_final_b_read_crossing_drain_deadline_is_unpaired(self):
        def delayed(camera, read):
            if not camera.finishing:
                return None

            packet = read()
            if isinstance(packet, Frame) and camera.order == 4:
                self.elapsed += self.controller.drain_timeout + 0.001
            return packet

        self.reads['cam7'] = delayed
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('Drain deadline', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 1)
        self.assertEqual(len(rows), 8)
        for row in rows:
            if int(row['acquisition_order']) > 2:
                self.assertEqual((row['sample'], row['exposure_role']), ('', ''))

    def test_stop_confirmation_includes_command_acknowledgement_time(self):
        def stop():
            self.sync.stop()
            self.elapsed += self.controller.drain_timeout + 0.001
            self.sync.state = 'ABORTED'

        def after_pair():
            if self.sync.edges == 2:
                self.controller.stop(self.run_id)

        def buffered(camera, read):
            return read() if camera.finishing else None

        self.devices.stop.side_effect = stop
        self.on_tick = after_pair
        self.reads = {'cam0': buffered, 'cam7': buffered}
        report, rows = self.capture_streams()

        self.devices.stop.assert_called_once()
        self.assertEqual(report['outcome'], 'failure')
        self.assertIn('observed after the deadline', ' '.join(report['faults']))
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 4)
        self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def test_active_physical_status_after_program_is_execution_evidence(self):
        def status():
            if not hasattr(self.sync, 'total'):
                return 'IDLE'
            if not self.streams:
                self.sync.edges = self.sync.total
                return 'RUNNING'
            return 'IDLE'

        self.document['capture']['start'] = 'physical'
        self.devices.status.side_effect = status
        report, rows = self.capture_streams()

        self.devices.start.assert_not_called()
        self.assertTrue(report['started'])
        self.assertIn('Acquiring', report['timestamps'])
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(rows, [])

    def test_physical_trigger_between_arms_keeps_global_exposure_roles(self):
        def open_camera(assignment):
            if self.streams:
                # The button starts the sequence after just one camera arms.
                self.assertEqual(self.sync.status(), 'ARMING')
                self.elapsed += 0.05
            return self.open_camera(assignment)

        self.document['capture'].update(
            start='physical',
            samples=1,
            interframe_us=100_000,
        )
        self.devices.open_camera.side_effect = open_camera
        report, rows = self.capture_streams()

        first, late = self.streams
        self.devices.start.assert_not_called()
        self.assertTrue(report['started'])
        self.assertEqual(report['outcome'], 'failure')
        mismatch = f'{late} frame 1 supplied sample 1 role B'
        self.assertIn(mismatch, ' '.join(report['faults']))
        self.assertEqual(report['cameras'][first]['received'], 2)
        self.assertEqual(report['cameras'][late]['received'], 1)
        self.assertEqual(report['completed_samples'], 0)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def test_new_abort_after_program_clears_old_latch(self):
        def open_camera(assignment):
            stream = self.open_camera(assignment)
            self.sync.physical_wait = None
            self.sync.state = 'ABORTED'
            return stream

        self.devices.open_camera.side_effect = open_camera
        for start in ('software', 'physical'):
            with self.subTest(start=start):
                self.document['capture']['start'] = start
                self.sync.state = 'ABORTED'
                self.devices.reset_mock()
                self.run_id = str(uuid4())
                report, rows = self.capture_streams()

                self.devices.start.assert_not_called()
                self.devices.stop.assert_not_called()
                self.assertEqual(report['first_device_status'], 'ABORTED')
                self.assertEqual(report['abort_source'], 'synchronizer')
                self.assertEqual(report['outcome'], 'abort')
                self.assertEqual(rows, [])

    def test_final_frame_read_can_queue_diagnostics(self):
        events = []

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            if stream.slot == 'cam7':
                stream.read_event = lambda: events.pop() if events else None
            return stream

        def tail_event(camera, read):
            packet = read()
            if packet is StreamEvent.DRAINED:
                events.extend([StreamEvent.OVERTRIGGER] * 2)
            return packet

        self.devices.open_camera.side_effect = open_camera
        self.reads['cam7'] = tail_event
        report, rows = self.capture_streams()

        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(report['cameras']['cam7']['overtriggers'], 2)
        self.assertEqual(len(rows), 8)

    def test_operator_can_stop_while_start_acknowledgement_is_pending(self):
        starting = threading.Event()
        resume = threading.Event()
        observed = []

        def slow_start():
            self.sync.start()
            starting.set()
            resume.wait(5)

        def operator():
            observed.append(self.controller.snapshot(self.run_id))
            observed.append(self.controller.stop(self.run_id))

        self.devices.start.side_effect = slow_start
        self.controller.start(self.run_id, self.plan())
        try:
            self.assertTrue(starting.wait(8))
            client = threading.Thread(target=operator)
            client.start()
            client.join(1)
            self.assertFalse(client.is_alive())
            self.assertEqual(observed[0].state, 'Armed')
            self.assertTrue(observed[1].stop_requested)
        finally:
            resume.set()
            final = self.controller.wait(self.run_id)

        self.assertEqual(final.outcome, 'abort')
        self.devices.stop.assert_called_once()

    def test_camera_close_failure_reserves_host_until_cleanup_succeeds(self):
        can_close = threading.Event()

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            close = stream.close

            def close_when_ready():
                if not can_close.is_set():
                    raise OSError('camera handle still busy')
                close()

            if stream.slot == 'cam7':
                stream.close = close_when_ready
            return stream

        self.devices.open_camera.side_effect = open_camera
        plan = self.plan()
        self.controller.start(self.run_id, plan)
        final = self.controller.wait(self.run_id)
        calibration = CalibrationService(Mock(), lock_path=self.lock)
        try:
            self.assertEqual(final.outcome, 'failure')
            self.assertTrue(self.streams['cam7'].armed)
            with self.assertRaises(ProjectError):
                self.controller.retry_cleanup(self.run_id)
            with self.assertRaises(ProjectError):
                self.controller.start('next', plan)
            with self.assertRaises(ProjectError) as busy:
                calibration.open('project', str(uuid4()))
            self.assertEqual(busy.exception.status, 409)
        finally:
            can_close.set()
            self.controller.retry_cleanup(self.run_id)

        self.controller.retry_cleanup(self.run_id)
        self.assertFalse(self.streams['cam7'].armed)
        with calibration.host:
            self.assertFalse(self.controller.host.is_locked)

    def test_stalled_camera_close_finalizes_with_one_owned_cleanup(self):
        entered = threading.Event()
        release = threading.Event()

        def open_camera(assignment):
            stream = self.open_camera(assignment)
            if stream.slot == 'cam7':
                close = stream.close

                def restore_settings():
                    entered.set()
                    release.wait(15)
                    close()

                stream.close = Mock(side_effect=restore_settings)
            return stream

        self.devices.open_camera.side_effect = open_camera
        self.controller.start(self.run_id, self.plan())
        try:
            self.assertTrue(entered.wait(10))
            final = self.controller.wait(self.run_id)
            self.assertEqual(final.outcome, 'failure')
            self.assertTrue(final.cleanup_required)
            self.assertIn('cleanup still pending for cam7', ' '.join(final.faults))
            with self.assertRaisesRegex(ProjectError, 'pending'):
                self.controller.retry_cleanup(self.run_id)
            with self.assertRaisesRegex(ProjectError, 'busy'):
                self.controller.start('another', self.plan())
        finally:
            release.set()
            self.controller.retry_cleanup(self.run_id)

        self.streams['cam7'].close.assert_called_once()
        self.assertFalse(self.controller.snapshot(self.run_id).cleanup_required)

    def test_failed_lock_release_publishes_failed_snapshot_and_report(self):
        plan = self.plan()
        with patch.object(self.controller.host, 'release', side_effect=OSError('unlock failed')):
            self.controller.start(self.run_id, plan)
            with self.controller.condition:
                finished = self.controller.condition.wait_for(
                    lambda: self.controller.snapshot(self.run_id).state == 'Finalized',
                    timeout=10,
                )
            self.assertTrue(finished)
            final = self.controller.wait(self.run_id)
            with self.assertRaises(ProjectError):
                self.controller.start('next', plan)
            self.assertTrue(self.controller.host.is_locked)

        self.controller.retry_cleanup(self.run_id)
        self.assertFalse(self.controller.host.is_locked)
        report = yaml.safe_load((Path(final.output_directory) / 'run.yaml').read_bytes())
        self.assertEqual(report['outcome'], 'failure')
        self.assertEqual(final.outcome, report['outcome'])
        self.assertEqual(list(final.faults), report['faults'])
        self.assertIn('unlock failed', ' '.join(final.faults))

    def test_stop_between_autocorrelation_pulses_preserves_unpaired_image(self):
        self.document['capture'].update(
            mode='autocorrelation',
            samples=1,
            repetition_frequency_hz=1,
            interframe_us=500_000,
        )
        for camera in self.document['cameras']:
            camera['exposure_us'] = 750_000

        def between_pulses():
            if self.sync.edges and self.elapsed >= 0.1:
                self.controller.stop(self.run_id)

        self.on_tick = between_pulses
        for timing in ('free_run', 'hardware'):
            with self.subTest(timing=timing):
                if timing == 'hardware':
                    self.document['capture'].update(timing=timing, repetition_frequency_hz=None)
                    self.document['opensync']['trigger'] = ['rising']

                self.run_id = str(uuid4())
                self.elapsed = 0
                self.devices.reset_mock()
                report, rows = self.capture_streams()

                self.assertEqual(report['outcome'], 'abort')
                self.assertEqual(report['completed_samples'], 0)
                self.assertEqual(len(rows), 2)
                self.assertTrue(all('unpaired_' in row['path'] for row in rows))
                self.assertTrue(all(row['exposure_role'] == '' for row in rows))

    def test_stop_while_first_autocorrelation_pulse_is_still_active(self):
        laser = read_record(SAMPLES / 'opensync.json')['laserProfiles'][0]
        laser['oscillators'][0]['qSwitchWidthUs'] = 200_000
        laser['oscillators'][1]['qSwitchWidthUs'] = 1_000
        for oscillator in laser['oscillators']:
            oscillator.update(fullPowerDelayUs=0, lowPowerDelayUs=0)
        self.document['opensync'].update(
            laser_profile=laser,
            outputs=[
                'flashlamp-1',
                'q-switch-1',
                'flashlamp-2',
                'q-switch-2',
                'camera-7',
                'camera-0',
                'unassigned',
                'unassigned',
            ],
        )

        self.document['capture'].update(
            mode='autocorrelation',
            samples=1,
            repetition_frequency_hz=1,
            interframe_us=100_000,
        )
        for camera in self.document['cameras']:
            camera['exposure_us'] = 300_000

        def stop_during_first_pulse():
            if self.elapsed >= 0.12 and self.sync.state == 'RUNNING':
                self.controller.stop(self.run_id)

        self.on_tick = stop_during_first_pulse
        for timing in ('free_run', 'hardware'):
            with self.subTest(timing=timing):
                if timing == 'hardware':
                    self.document['capture'].update(timing=timing, repetition_frequency_hz=None)
                    self.document['opensync']['trigger'] = ['rising']

                self.run_id = str(uuid4())
                self.elapsed = 0
                self.devices.reset_mock()
                report, rows = self.capture_streams()

                self.assertEqual(report['outcome'], 'abort')
                self.assertEqual(report['completed_samples'], 0)
                self.assertEqual(len(rows), 2)
                for row in rows:
                    self.assertIn('unpaired_', row['path'])
                    self.assertEqual((row['sample'], row['exposure_role']), ('', ''))

    def test_stop_after_camera_edge_before_delayed_light(self):
        for camera in self.document['cameras']:
            camera['profile']['triggerDelayUs'] = 100_000

        def before_final_light():
            if self.sync.edges == self.sync.total and self.elapsed >= stop_at:
                self.controller.stop(self.run_id)

        self.on_tick = before_final_light
        for mode in ('single_exposure', 'double_exposure_ab'):
            paired = mode == 'double_exposure_ab'
            stop_at = 0.45 if paired else 0.05
            for timing in ('free_run', 'hardware'):
                with self.subTest(mode=mode, timing=timing):
                    hardware = timing == 'hardware'
                    trigger = 'rising' if hardware else 'disabled'
                    self.document['opensync']['trigger'] = [trigger]
                    self.document['capture'].update(
                        mode=mode,
                        samples=1,
                        timing=timing,
                        interframe_us=400_000 if paired else None,
                        repetition_frequency_hz=None if hardware else 1,
                    )
                    self.run_id = str(uuid4())
                    self.elapsed = 0
                    self.devices.reset_mock()
                    report, rows = self.capture_streams()

                    self.assertEqual(report['outcome'], 'abort')
                    self.assertEqual(report['faults'], [])
                    self.assertEqual(report['completed_samples'], 0)
                    self.assertEqual(len(rows), 4 if paired else 2)
                    self.assertTrue(all('unpaired_' in row['path'] for row in rows))

    def check_cleanup_with_buffered_tail(self, samples, capacity, *, offline_index=False):
        self.document['capture']['samples'] = samples
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        self.controller.write_timeout = 1
        stall = partial(stall_first_attempt, entered, release)
        plan = self.plan()

        def hold_at_first_pair(interval):
            if self.sync.edges < 2:
                self.tick(interval)

        def buffered_tail(camera, read):
            if camera.order >= 2 and not camera.finishing:
                return None
            return read()

        def stop_with_pair_buffered():
            self.sync.stop()
            self.sync.edges = self.sync.illuminated = self.sync.total

        self.pause = hold_at_first_pair
        self.reads = {'cam0': buffered_tail, 'cam7': buffered_tail}
        self.devices.stop.side_effect = stop_with_pair_buffered

        available = self.processes.Event()
        if offline_index:
            writer = instrument_writer(UnavailableIndex, available=available, after=stall)
            uncertain_exit = nullcontext()
        else:
            writer = instrument_writer(after=stall)
            uncertain_exit = patch.object(
                acquisition._DatasetWriter,
                'close',
                side_effect=OSError('writer exit unconfirmed'),
            )

        with writer, patch.object(acquisition, 'MAX_PENDING_FRAMES_PER_CAMERA', capacity):
            try:
                with uncertain_exit:
                    self.controller.start(self.run_id, plan)
                    final = self.controller.wait(self.run_id)

                self.assertTrue(entered.is_set())
                self.assertTrue(self.controller.host.is_locked)
                self.assertEqual(final.outcome, 'failure')
                self.assertEqual(sum(camera.saved for camera in final.cameras), 0)

                retained = min(samples * 2, 2 + capacity)
                self.assertEqual([camera.received for camera in final.cameras], [retained] * 2)
                self.assertTrue(all(camera.finishing for camera in self.streams.values()))

                available.set()
                self.controller.retry_cleanup(self.run_id)
            finally:
                release.release()

        report, rows = self.results()
        snapshot = self.controller.snapshot(self.run_id)
        self.assertEqual(report['outcome'], 'failure')
        cause = 'index offline' if offline_index else 'writer exit unconfirmed'
        self.assertIn(cause, ' '.join(snapshot.faults))
        self.assertEqual(report['completed_samples'], snapshot.completed_samples)
        self.assertEqual(snapshot.completed_samples, samples)
        self.assertEqual(len(rows), samples * 4)
        self.assertEqual(len({row['path'] for row in rows}), len(rows))
        for counts in snapshot.cameras:
            self.assertEqual(counts.received, samples * 2)
            self.assertEqual(counts.saved, counts.received)
            self.assertEqual(report['cameras'][counts.slot]['saved'], counts.saved)
        self.assertFalse(self.processes.active_children())

    def test_unavailable_index_retains_frames_released_only_during_drain(self):
        self.check_cleanup_with_buffered_tail(3, 2, offline_index=True)

    def test_cleanup_reconciles_and_finishes_unacknowledged_frames(self):
        self.check_cleanup_with_buffered_tail(2, acquisition.MAX_PENDING_FRAMES_PER_CAMERA)

    def test_cleanup_resumes_disarmed_cameras_after_retention_fills(self):
        self.check_cleanup_with_buffered_tail(3, 2)

    def test_unconfirmed_writer_exit_revises_report_when_cleanup_succeeds(self):
        close = acquisition._DatasetWriter.close

        for exited in (False, True):
            with self.subTest(exited=exited):
                def uncertain_exit(writer, terminate, timeout):
                    if exited:
                        close(writer, terminate, timeout)
                    raise OSError('writer exit not confirmed')

                self.run_id = str(uuid4())
                self.devices.reset_mock()
                with patch.object(acquisition._DatasetWriter, 'close', uncertain_exit):
                    self.controller.start(self.run_id, self.plan())
                    final = self.controller.wait(self.run_id)

                self.assertEqual(final.outcome, 'failure')
                self.assertTrue(self.controller.host.is_locked)
                self.assertIn('writer exit not confirmed', ' '.join(final.faults))
                self.controller.retry_cleanup(self.run_id)

                report, rows = self.results()
                self.assertEqual(report['faults'], list(final.faults))
                self.assertEqual(report['outcome'], 'failure')
                self.assertEqual(len(rows), 8)
                self.assertFalse(self.processes.active_children())

    def test_acknowledged_report_with_stalled_process_teardown(self):
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        self.controller.write_timeout = 1

        # Exercise hard termination even on a host without POSIX signals.
        with (
            instrument_writer(StalledWriterExit, entered=entered, release=release),
            patch.object(self.processes.Process, 'terminate') as soft_stop,
        ):
            self.controller.start(self.run_id, self.plan())
            try:
                self.assertTrue(entered.wait(8))
                self.assertTrue(self.controller.host.is_locked)
                with self.controller.condition:
                    finished = self.controller.condition.wait_for(
                        lambda: self.controller.snapshot(self.run_id).state == 'Finalized',
                        timeout=6,
                    )
                self.assertTrue(finished)
                soft_stop.assert_called_once()
                self.assertFalse(self.processes.active_children())
            finally:
                release.release()

        report, rows = self.results()
        self.assertEqual(report['outcome'], 'success')
        self.assertEqual(len(rows), 8)

    @unittest.skipUnless(os.name == 'posix', 'POSIX SIGTERM disposition')
    def test_stalled_writer_inheriting_ignored_sigterm_is_killed(self):
        entered = self.processes.Event()
        release = self.processes.Semaphore(0)
        self.controller.write_timeout = 1
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            with instrument_writer(
                StalledMetadataDataset,
                operation='allocation',
                entered=entered,
                release=release,
            ):
                self.controller.start(self.run_id, self.plan())
                self.assertTrue(entered.wait(8))
                with self.controller.condition:
                    finished = self.controller.condition.wait_for(
                        lambda: self.controller.snapshot(self.run_id).state == 'Finalized',
                        timeout=6,
                    )
                self.assertTrue(finished)
        finally:
            release.release()
            signal.signal(signal.SIGTERM, previous)

        self.assertEqual(self.controller.wait(self.run_id).outcome, 'failure')
        self.assertFalse(self.processes.active_children())
        self.assertFalse(self.controller.host.is_locked)

    def test_unconfirmed_stop_and_fresh_quiescence_check(self):
        def lose_status():
            if self.sync.edges >= 2:
                raise OSError('status unavailable')
            return self.sync.status()

        self.devices.status.side_effect = lose_status
        report, rows = self.capture()
        self.assertEqual(report['outcome'], 'failure')
        self.assertFalse(report['terminal_confirmed'])
        self.assertIn('Drain deadline', ' '.join(report['faults']))
        self.assertEqual(len(rows), 4)
        self.devices.stop.assert_called_once()

        plan = self.plan()
        self.devices.status.side_effect = None
        self.devices.status.return_value = 'RUNNING'
        self.controller.start('next', plan)
        retry = self.controller.wait('next')
        self.assertEqual(retry.outcome, 'failure')
        self.assertIn('not quiescent', retry.faults[0])
        self.devices.program.assert_called_once()
        self.devices.start.assert_called_once()
