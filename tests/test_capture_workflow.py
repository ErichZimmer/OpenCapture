import base64
import csv
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from html import unescape
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml
from PIL import Image

from opencapture import acquisition
from opencapture.app import create_app
from opencapture.dataset import open_dataset_input
from opencapture.experiment import load_experiment
from opencapture.opensync_adapter import finite_settings
from opencapture.sharpness import focus_preview
from opencapture.simulated_acquisition import SimulatedDevices
from opencapture.store import ProjectStore
from opencapture.validation import ProjectError


class CaptureWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.app = create_app(
            root / 'projects',
            profile_root=root / 'profiles',
            capture_lock=root / 'host.lock',
            demo=True,
        )
        self.client = self.app.test_client()
        self.project = '/api/projects/jet-experiment'
        workspace = self.client.get(self.project).get_json()
        self.folder = Path(workspace['projectPath'])
        self.settings = workspace['project']['acquisition']
        self.settings.update(interframeUs=500, sampleCount=2, repetitionFrequencyHz=5)
        self.revision = workspace['project']['revision']
        self.save()

    def save(self):
        response = self.client.put(
            self.project + '/acquisition',
            json={'revision': self.revision, 'acquisition': self.settings},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.revision = response.get_json()['project']['revision']

    def start(self, **options):
        url = self.project + '/capture/' + str(uuid4())
        response = self.client.post(url, json={'revision': self.revision, **options})
        self.assertEqual(response.status_code, 201, response.data)
        return url

    def wait(self, url, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            status = response.get_json()
            if predicate(status):
                return status
            time.sleep(0.03)
        self.fail(f'Capture wait timed out: {status}')

    def test_open_indexed_image_and_replay_effective_yaml(self):
        self.settings['onOvertrigger'] = 'continue'
        self.save()

        apply = self.client.post(
            self.project + '/capture/apply', json={'revision': self.revision},
        ).get_json()
        self.assertTrue(apply['ready'])
        self.assertEqual(apply['source'], 'simulated')
        self.assertEqual(apply['commands'], [])
        current = self.client.get(self.project + '/capture/current').get_json()
        self.assertEqual(current, {})

        url = self.start()
        status = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertEqual(status['outcome'], 'success', status['faults'])
        folder = Path(status['output_directory'])
        snapshot = folder / 'experiment.yaml'
        replay = load_experiment(snapshot, {'projects': self.folder})
        self.assertEqual(replay.as_dict(), yaml.safe_load(snapshot.read_bytes()))
        self.assertEqual(replay.as_dict()['image_layout'], 'Single folder')
        self.assertEqual(replay.as_dict()['capture']['on_overtrigger'], 'continue')

        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 4)
        image_url = self.project + '/file'
        selection = {'path': status['image']}
        for view, media_type in (('1', 'text/html'), ('', 'image/tiff')):
            response = self.client.get(
                image_url, query_string={**selection, 'view': view},
            )
            self.assertEqual(response.mimetype, media_type)
            if view:
                self.assertIn(b'Download original TIFF', response.data)
            else:
                with Image.open(BytesIO(response.data)) as image:
                    self.assertEqual(image.getpixel((1, 1)), 255)
                    metadata = json.loads(image.tag_v2[270])
                    for key in rows[0]:
                        value = metadata[key]
                        self.assertEqual('' if value is None else str(value), rows[0][key])
            response.close()

        preview = self.client.get(image_url, query_string={**selection, 'preview': '1'})
        self.assertEqual(preview.mimetype, 'image/png')
        preview.close()

        cli = subprocess.run(
            [
                sys.executable,
                '-B',
                '-m',
                'opencapture',
                'run',
                str(snapshot),
                '--simulate',
                '--projects',
                str(self.folder),
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        replay_folder = Path(cli.stdout.split('Output directory: ')[-1].strip())
        self.assertNotEqual(replay_folder, folder)
        frame_index = (folder / 'frames.csv').read_bytes()
        self.assertEqual((replay_folder / 'frames.csv').read_bytes(), frame_index)
        for row in rows:
            image = Path(row['path'])
            self.assertEqual((replay_folder / image).read_bytes(), (folder / image).read_bytes())

    def test_frame_fault_preference_survives_an_older_client_save(self):
        self.settings['onOvertrigger'] = 'continue'
        self.save()

        del self.settings['onOvertrigger']
        self.settings['exposureUs'] = 350
        self.save()
        project = self.client.get(self.project).get_json()['project']
        self.assertEqual(project['acquisition']['onOvertrigger'], 'continue')

        invalid = {**self.settings, 'onOvertrigger': None}
        response = self.client.put(
            self.project + '/acquisition',
            json={'revision': self.revision, 'acquisition': invalid},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get(self.project).get_json()['project'], project)

    def test_physical_start_waits_for_device_without_software_start(self):
        program = SimulatedDevices.program
        physical_start = threading.Event()

        def wait_for_button(devices, plan):
            program(devices, plan)
            devices.physical_wait = None

        status = SimulatedDevices.status

        def observe_button(devices):
            if physical_start.is_set():
                physical_start.clear()
                devices.physical_wait = 0
            return status(devices)

        with (
            patch.object(SimulatedDevices, 'program', wait_for_button),
            patch.object(SimulatedDevices, 'status', observe_button),
            patch.object(SimulatedDevices, 'start') as software_start,
        ):
            url = self.start(start='physical')
            armed = self.wait(url, lambda row: row['state'] == 'Armed')
            self.assertEqual(armed['device_status'], 'IDLE')
            self.assertEqual(armed['completed_samples'], 0)
            physical_start.set()
            final = self.wait(url, lambda row: row['state'] == 'Finalized')

        software_start.assert_not_called()
        self.assertEqual(final['outcome'], 'success', final['faults'])
        folder = Path(final['output_directory'])
        plan = yaml.safe_load((folder / 'experiment.yaml').read_bytes())
        self.assertEqual(plan['capture']['start'], 'physical')

    def test_reconnect_after_losing_a_busy_start_reply(self):
        self.settings['sampleCount'] = 100
        self.save()
        active = self.start()
        rejected = self.project + '/capture/' + str(uuid4())
        body = {'revision': self.revision}

        try:
            self.assertEqual(self.client.post(rejected, json=body).status_code, 409)
            current = self.client.get(self.project + '/capture/current').get_json()
            receipt = self.client.get(rejected).get_json()
            self.assertEqual(receipt['outcome'], 'failure')
            self.assertEqual(receipt['state'], 'Finalized')
            self.assertEqual(current['run']['run_id'], active.rsplit('/', 1)[1])
            self.assertEqual(self.client.post(rejected, json=body).get_json(), receipt)
        finally:
            self.client.post(active + '/stop', json={})
            stopped = self.wait(active, lambda row: row['state'] == 'Finalized')

        self.assertEqual(stopped['outcome'], 'abort')

    def test_apply_rejects_external_delay_shorter_than_flashlamp_lead(self):
        manifest = self.folder / 'project.json'
        project = json.loads(manifest.read_bytes())
        project['acquisition'].update(
            triggerMode='triggered',
            repetitionFrequencyHz=None,
            triggerDelayUs=1,
        )
        project['synchronizer']['trigger'] = 'rising'
        manifest.write_text(json.dumps(project), encoding='utf-8')

        with patch.object(SimulatedDevices, 'program') as program:
            result = self.client.post(
                self.project + '/capture/apply',
                json={'revision': self.revision},
            )
        self.assertEqual(result.status_code, 422, result.data)
        self.assertIn('pulse lead', result.get_json()['error'])
        program.assert_not_called()

    def test_open_original_download_survives_confirmed_index_publication(self):
        ready = threading.Event()
        release = threading.Event()
        open_camera = SimulatedDevices.open_camera
        confirm = acquisition._Run.confirm_complete_sequence

        def provisional_camera(devices, assignment):
            camera = open_camera(devices, assignment)
            camera.requires_complete_sequence = True
            return camera

        def pause_before_confirmation(run):
            ready.set()
            if not release.wait(10):
                raise RuntimeError('Test did not open the download.')
            confirm(run)

        with (
            patch.object(SimulatedDevices, 'open_camera', provisional_camera),
            patch.object(acquisition._Run, 'confirm_complete_sequence', pause_before_confirmation),
        ):
            url = self.start()
            try:
                self.assertTrue(ready.wait(10))
                status = self.client.get(url).get_json()
                folder = Path(status['output_directory'])
                with (folder / 'frames.csv').open(newline='') as index:
                    original = next(csv.DictReader(index))
                path = folder / original['path']
                parent = path.parent.relative_to(self.folder).as_posix()
                listing = self.client.get(self.project + '/files', query_string={'path': parent})
                entries = listing.get_json()['entries']
                entry = next(item for item in entries if item['name'] == path.name)
                tree_link = entry['view']
                viewer = self.client.get(
                    self.project + '/file',
                    query_string={'folder': status['image_folder'], 'view': '1'},
                )
                href = viewer.get_data(as_text=True).split('<p><a href="')[1].split('"')[0]
                response = self.client.get(
                    self.project + '/file',
                    query_string={'path': path.relative_to(self.folder).as_posix()},
                    buffered=False,
                )
                self.addCleanup(response.close)
                self.assertEqual(response.status_code, 200)
            finally:
                release.set()

            final = self.wait(url, lambda row: row['state'] == 'Finalized')

        self.assertEqual(final['outcome'], 'success', final['faults'])
        with Image.open(BytesIO(response.data)) as image:
            self.assertEqual(image.getpixel((1, 1)), 255)
            self.assertIsNone(json.loads(image.tag_v2[270])['exposure_role'])
        response.close()
        self.assertFalse(path.exists())
        tree_viewer = self.client.get(tree_link)
        self.assertEqual(tree_viewer.status_code, 200, tree_viewer.data)
        self.assertIn(b'Download original TIFF', tree_viewer.data)
        confirmed = self.client.get(unescape(href))
        self.addCleanup(confirmed.close)
        with Image.open(BytesIO(confirmed.data)) as image:
            metadata = json.loads(image.tag_v2[270])
        self.assertEqual(metadata['camera_slot'], original['camera_slot'])
        self.assertEqual(str(metadata['acquisition_order']), original['acquisition_order'])
        self.assertEqual(metadata['exposure_role'], 'A')

    def test_rejected_sharpness_start_returns_recoverable_fault_details(self):
        url = self.project + '/capture/' + str(uuid4())
        body = {'revision': self.revision - 1, 'focus_camera': 'cam0'}
        rejected = self.client.post(url, json=body)
        self.assertEqual(rejected.status_code, 409)

        snapshot = self.client.get(url).get_json()
        self.assertEqual(snapshot['outcome'], 'failure')
        self.assertEqual(snapshot['cameras'], [])
        self.assertEqual(snapshot['faults'], [rejected.get_json()['error']])
        self.assertIn('Reload', snapshot['faults'][0])

    def test_lost_busy_sharpness_reply_restores_active_stop_target(self):
        active = self.start(focus_camera='cam0')
        second = self.app.test_client()
        capture = self.project + '/capture'
        rejected = capture + '/' + str(uuid4())
        body = {'revision': self.revision, 'focus_camera': 'cam0'}
        try:
            self.assertEqual(second.post(rejected, json=body).status_code, 409)
            receipt = second.get(rejected).get_json()
            self.assertEqual(receipt['outcome'], 'failure')
            self.assertEqual(second.post(rejected, json=body).get_json(), receipt)
            self.assertEqual(second.post(rejected + '/close', json={}).status_code, 409)

            current = second.get(capture + '/current').get_json()['sharpness']
            restored = capture + '/' + current['run_id']
            self.assertEqual(restored, active)
            stopped = second.post(restored + '/stop', json={'sharpness': True}).get_json()
            self.assertEqual(stopped['run_id'], current['run_id'])
        finally:
            self.client.post(active + '/stop', json={'sharpness': True})
            final = self.wait(active, lambda row: row['state'] == 'Finalized')
            self.assertEqual(second.post(active + '/close', json={}).status_code, 204)

        self.assertEqual(final['outcome'], 'abort')
        self.assertNotIn('sharpness', second.get(capture + '/current').get_json())

    def test_focus_feedback_reconnect_stop_and_release(self):
        url = self.start(focus_camera='cam0')
        try:
            status = self.wait(url, lambda row: row['cameras'][0]['saved'] or row['outcome'])
            focus = self.client.get(url + '/focus').get_json()['focus']
            self.assertGreater(focus['score'], 0)
            with Image.open(BytesIO(base64.b64decode(focus['png']))) as image:
                self.assertEqual(image.format, 'PNG')

            latest = self.app.test_client().get(self.project + '/capture/current').get_json()
            self.assertEqual(latest['sharpness']['run_id'], status['run_id'])
            denied = self.client.post(
                self.project + '/capture/' + str(uuid4()),
                json={'revision': self.revision},
            )
            self.assertEqual(denied.status_code, 409)
            self.assertEqual(self.client.post(url + '/close', json={}).status_code, 409)
        finally:
            self.client.post(url + '/stop', json={})
            final = self.wait(url, lambda row: row['state'] == 'Finalized')
            self.assertEqual(self.client.post(url + '/close', json={}).status_code, 204)

        self.assertEqual(final['outcome'], 'abort')
        self.assertTrue(final['terminal_confirmed'])
        self.assertFalse(Path(final['output_directory']).exists())
        with patch.object(SimulatedDevices, 'start') as start:
            body = {'revision': self.revision, 'focus_camera': 'cam0'}
            replay = self.client.post(url, json=body)
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.get_json()['state'], 'Finalized')
            current = self.client.get(self.project + '/capture/current').get_json()
            self.assertNotIn('sharpness', current)
            start.assert_not_called()

        other = self.start(start='physical')
        self.assertEqual(self.wait(other, lambda row: row['outcome'])['outcome'], 'success')

    def test_sharpness_close_during_preview_read_preserves_outcome(self):
        url = self.start(focus_camera='cam0')
        try:
            self.wait(url, lambda row: row['cameras'][0]['saved'] > 0)
        finally:
            self.client.post(url + '/stop', json={})

        stopped = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertEqual(stopped['outcome'], 'abort')
        other = self.app.test_client()

        def close_before_image_open(path):
            closed = other.post(url + '/close', json={})
            self.assertEqual(closed.status_code, 204)
            return focus_preview(path)

        with patch('opencapture.acquisition_api.focus_preview', close_before_image_open):
            response = self.client.get(url + '/focus')

        self.assertEqual(response.status_code, 404, response.data)
        status = self.client.get(url).get_json()
        self.assertEqual(status['outcome'], stopped['outcome'])
        self.assertEqual(status['cameras'], stopped['cameras'])

    def test_early_sharpness_stop_prevents_late_admission(self):
        self.check_delayed_admission('sharpness', {'focus_camera': 'cam0'})

    def test_early_recorded_stop_prevents_late_admission(self):
        previous = self.start()
        self.wait(previous, lambda run: run['state'] == 'Finalized')
        self.check_delayed_admission('run', {})

    def check_delayed_admission(self, kind, settings):
        url = self.project + '/capture/' + str(uuid4())
        body = {'revision': self.revision, **settings}
        entered = threading.Event()
        release = threading.Event()
        capture_project = ProjectStore.capture_project
        replies = []

        def wait_for_project(store, project, revision):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('Project read remained blocked.')
            return capture_project(store, project, revision)

        def request_start():
            with self.app.test_client() as client:
                replies.append(client.post(url, json=body))

        with (
            patch.object(ProjectStore, 'capture_project', wait_for_project),
            patch.object(acquisition.AcquisitionController, 'start') as start,
        ):
            worker = threading.Thread(target=request_start)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                pending = self.client.get(url).get_json()
                current = self.client.get(self.project + '/capture/current').get_json()
                self.assertEqual(current[kind], pending)
                self.assertEqual(pending['state'], 'Preparing')

                stopped = self.client.post(url + '/stop', json={'sharpness': kind == 'sharpness'}).get_json()
                self.assertEqual(stopped['outcome'], 'abort')
                if kind == 'sharpness':
                    self.assertEqual(self.client.post(url + '/close', json={}).status_code, 204)
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(5)

            self.assertEqual(replies[0].get_json(), stopped)
            self.assertEqual(self.client.post(url, json=body).get_json(), stopped)
            start.assert_not_called()

    def test_earlier_report_can_be_retried_after_another_capture(self):
        dataset_io = acquisition._Run.run_metadata_io

        def fail_final_write(run, operation, *args):
            if operation is acquisition._write_metadata and args[1].get('state') == 'Finalized':
                raise OSError('disk offline')
            return dataset_io(run, operation, *args)

        with patch.object(acquisition._Run, 'run_metadata_io', fail_final_write):
            first = self.start()
            pending = self.wait(first, lambda run: run['state'] == 'Finalized')
        self.assertTrue(pending['report_pending'])

        second = self.start()
        final = self.wait(second, lambda run: run['state'] == 'Finalized')
        self.assertEqual(final['outcome'], 'success', final['faults'])
        current = self.client.get(self.project + '/capture/current').get_json()
        self.assertEqual(current['run']['run_id'], final['run_id'])
        repair, = current['pending_reports']
        self.assertEqual(repair['run_id'], pending['run_id'])

        retried = self.client.post(first + '/stop', json={}).get_json()
        self.assertFalse(retried['report_pending'])
        report = Path(retried['output_directory']) / 'run.yaml'
        self.assertEqual(yaml.safe_load(report.read_bytes())['run_id'], pending['run_id'])
        current = self.client.get(self.project + '/capture/current').get_json()
        self.assertNotIn('pending_reports', current)

    def test_cancel_unknown_focus_uuid_before_start_reaches_server(self):
        url = self.project + '/capture/' + str(uuid4())
        self.assertEqual(self.client.get(url).status_code, 404)
        stop = self.client.post(url + '/stop', json={'sharpness': True})
        self.assertEqual(stop.get_json()['state'], 'Finalized')

        with patch.object(acquisition.AcquisitionController, 'start') as start:
            body = {'revision': self.revision, 'focus_camera': 'cam0'}
            response = self.client.post(url, json=body)
            self.assertEqual(response.get_json(), stop.get_json())
            self.assertEqual(self.client.post(url + '/close', json={}).status_code, 204)
            start.assert_not_called()

    def test_stalled_image_lookup_leaves_stop_and_reconnect_responsive(self):
        self.settings.update(sampleCount=100)
        self.save()
        url = self.start()
        entered = threading.Event()
        release = threading.Event()
        def stalled(path):
            if path.name == 'frames.csv':
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('Frame index read remained blocked.')
            return open_dataset_input(path)

        status = self.wait(url, lambda row: row['cameras'][0]['saved'])
        with patch('opencapture.acquisition_api.open_dataset_input', stalled):
            def view_image():
                with self.app.test_client() as client:
                    client.get(
                        self.project + '/file',
                        query_string={'folder': status['image_folder'], 'view': 1},
                    )

            reading = threading.Thread(target=view_image)
            reading.start()
            try:
                self.assertTrue(entered.wait(2))
                stopped = self.client.post(url + '/stop', json={}).get_json()
                self.assertTrue(stopped['stop_requested'])
                current = self.client.get(self.project + '/capture/current').get_json()
                self.assertEqual(current['run']['run_id'], status['run_id'])
                self.assertTrue(reading.is_alive())
            finally:
                release.set()
                reading.join(5)
                self.client.post(url + '/stop', json={})
                self.wait(url, lambda row: row['state'] == 'Finalized')

    def test_competing_project_read_leaves_stop_and_reconnect_responsive(self):
        self.settings.update(sampleCount=100)
        self.save()
        url = self.start()
        entered = threading.Event()
        release = threading.Event()
        self.wait(url, lambda row: row['cameras'][0]['saved'])

        def stalled_read(store, identifier, revision):
            entered.set()
            release.wait(5)
            raise ProjectError('Competing project is unavailable.', 409)

        def competing_start():
            with self.app.test_client() as client:
                client.post('/api/projects/other/capture/' + str(uuid4()), json={'revision': 1})

        with patch.object(ProjectStore, 'capture_project', stalled_read):
            worker = threading.Thread(target=competing_start)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                stopped = self.client.post(url + '/stop', json={}).get_json()
                self.assertTrue(stopped['stop_requested'])
                current = self.client.get(self.project + '/capture/current').get_json()['run']
                self.assertEqual(current['run_id'], stopped['run_id'])
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(5)
                self.client.post(url + '/stop', json={})
                self.wait(url, lambda row: row['state'] == 'Finalized')

    def test_sharpness_rate_allows_camera_recovery(self):
        catalog = self.folder / 'opensync.json'
        definitions = json.loads(catalog.read_bytes())
        definitions['profiles'][0]['clockDriftPpm'] = 100
        definitions['cameraProfiles'][0].update(blindTimeUs=100_000, maxExposureUs=500_000)
        catalog.write_text(json.dumps(definitions), encoding='utf-8')
        self.settings.update(exposureUs=500_000)
        self.save()

        url = self.start(focus_camera='cam0')
        try:
            status = self.wait(url, lambda row: row['cameras'][0]['saved'] or row['outcome'])
            self.assertTrue(status['cameras'][0]['saved'], status['faults'])
            folder = Path(status['output_directory'])
            plan = yaml.safe_load((folder / 'experiment.yaml').read_bytes())
            frequency = plan['capture']['repetition_frequency_hz']
            self.assertLessEqual(frequency, 999_900 / 600_000)
        finally:
            self.client.post(url + '/stop', json={})
            self.wait(url, lambda row: row['state'] == 'Finalized')
            self.client.post(url + '/close', json={})

    def test_library_edit_takes_effect_only_on_saving_laser_assignment(self):
        workspace = self.client.get(self.project).get_json()
        original = workspace['assignedLaser']
        self.assertEqual(original['kind'], 'flashlamp')
        diode = {'kind': 'diode', 'name': 'New diode', 'minDurationUs': 8}
        updated = self.client.put(
            '/api/profiles/laserProfiles/' + original['id'],
            json={'revision': workspace['profileRevision'], 'profile': diode},
        )
        self.assertEqual(updated.status_code, 200, updated.data)

        workspace = self.client.get(self.project).get_json()
        self.assertEqual(workspace['assignedLaser'], original)
        settings = []

        def record(devices, plan):
            settings.append(dict(finite_settings(plan)))

        with patch.object(SimulatedDevices, 'program', record):
            url = self.project + '/capture/apply'
            applied = self.client.post(url, json={'revision': self.revision}).get_json()
            self.assertTrue(applied['ready'], applied)
            self.assertNotIn('illumination', applied)
            self.assertIn(':PULS2:BUF', settings[-1])

            assignment = workspace['project']['synchronizer']
            assignment['outputs'][:4] = ['diode-1', 'unassigned', 'unassigned', 'unassigned']
            saved = self.client.put(
                self.project + '/synchronizer',
                json={
                    'revision': self.revision,
                    'profileRevision': workspace['profileRevision'],
                    'synchronizer': assignment,
                },
            )
            self.assertEqual(saved.status_code, 200, saved.data)
            workspace = saved.get_json()
            self.assertEqual(workspace['assignedLaser']['kind'], 'diode')
            self.assertEqual(workspace['assignedLaser']['name'], 'New diode')

            revision = workspace['project']['revision']
            applied = self.client.post(url, json={'revision': revision}).get_json()
            self.assertTrue(applied['ready'], applied)
            self.assertIn('8 µs', applied['illumination'])
            self.assertIn('ON,8US', settings[-1][':PULS1:BUF'])
            self.assertNotIn(':PULS2:BUF', settings[-1])

    def test_diode_apply_and_sharpness_use_the_selected_pulse_width_and_spacing(self):
        manifest = self.folder / 'project.json'
        project = json.loads(manifest.read_bytes())
        project['synchronizer']['laserProfileId'] = 'laser-openlds'
        outputs = project['synchronizer']['outputs']
        outputs[:4] = ['diode-1', 'unassigned', 'unassigned', 'unassigned']
        manifest.write_text(json.dumps(project), encoding='utf-8')

        catalog = self.folder / 'opensync.json'
        definitions = json.loads(catalog.read_bytes())
        lasers = definitions['laserProfiles']
        diode = next(profile for profile in lasers if profile['kind'] == 'diode')
        diode.update(minDurationUs=8, minSeparationUs=750_000)
        catalog.write_text(json.dumps(definitions), encoding='utf-8')

        program = SimulatedDevices.program
        waveforms = []

        def inspect_waveform(devices, plan):
            waveforms.append(dict(finite_settings(plan))[':PULS1:BUF'])
            program(devices, plan)

        with patch.object(SimulatedDevices, 'program', inspect_waveform):
            for energy in (0, 100):
                self.settings.update(
                    mode='single_exposure',
                    pulseEnergyPercent=energy,
                    repetitionFrequencyHz=1,
                )
                self.save()
                applied = self.client.post(
                    self.project + '/capture/apply',
                    json={'revision': self.revision},
                )
                result = applied.get_json()
                self.assertTrue(result['ready'], result)
                self.assertIn('8 µs', result['illumination'])
                self.assertIn('unsupported', result['illumination'])

        self.assertEqual(waveforms, ['ON,8US,OFF,0.044US'] * 2)

        url = self.start(focus_camera='cam0')
        try:
            status = self.wait(url, lambda row: row['cameras'][0]['saved'] or row['outcome'])
            self.assertTrue(status['cameras'][0]['saved'], status['faults'])
            effective = Path(status['output_directory']) / 'experiment.yaml'
            plan = yaml.safe_load(effective.read_bytes())
            self.assertNotIn('pulse_energy_percent', plan['capture'])
            self.assertLessEqual(plan['capture']['repetition_frequency_hz'], 1_000_000 / 750_000)
            event = plan['sequence']['events_per_sample'][0]
            self.assertEqual(event['illumination_duration_us'], 8)
        finally:
            self.client.post(url + '/stop', json={})
            self.wait(url, lambda row: row['state'] == 'Finalized')
            self.client.post(url + '/close', json={})

    def test_run_identity_and_fault_reconnect(self):
        class Disconnected(SimulatedDevices):
            def open_camera(self, assignment):
                raise RuntimeError('Camera cable disconnected')

        token = str(uuid4())
        url = self.project + '/capture/' + token
        with patch.object(SimulatedDevices, 'open_camera', Disconnected.open_camera):
            self.client.post(url, json={'revision': self.revision})
            final = self.wait(url, lambda row: row['state'] == 'Finalized')

        self.assertEqual(final['outcome'], 'failure')
        self.assertIn('Camera cable disconnected', ' '.join(final['faults']))
        repeated = self.client.post(url, json={'revision': self.revision}).get_json()
        self.assertEqual(repeated['output_directory'], final['output_directory'])
        self.assertEqual(self.client.get(url.replace(token, str(uuid4()))).status_code, 404)
