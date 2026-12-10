import base64
import csv
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml
from PIL import Image

from tests.fixtures.assignments import assignment_request
from tests.fixtures.projects import open_examples, simulated_app
from opencapture.acquisition import api as capture_api
from opencapture.acquisition import controller as acquisition
from opencapture.acquisition.sequence import synchronizer_config
from opencapture.acquisition.sharpness import focus_preview
from opencapture.acquisition.simulated import SimulatedDevices
from opencapture.adapters.opensync import pulse_settings
from opencapture.dataset import RunDataset
from opencapture.experiment import load_experiment
from opencapture.projects.store import ProjectStore
from opencapture.validation import ProjectError


class CaptureWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.app = simulated_app(
            root / 'projects',
            profile_root=root / 'profiles',
            capture_lock=root / 'host.lock',
        )
        self.client = self.app.test_client()
        open_examples(self.client, root / "projects", "jet-experiment")
        self.project = '/api/projects/jet-experiment'
        workspace = self.client.get(self.project).get_json()
        self.folder = Path(workspace['projectPath'])
        self.settings = workspace['project']['acquisition']
        self.settings.update(
            interframeUs=300,
            sampleCount=2,
            repetitionFrequencyHz=5,
        )
        self.revision = workspace['project']['revision']
        self.save()

    def save(self):
        response = self.client.put(
            self.project + '/acquisition',
            json={'revision': self.revision, 'acquisition': self.settings},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.revision = response.get_json()['project']['revision']

    def set_exposure(self, slot, device, exposure):
        response = self.client.put(self.project + '/roi', json={
            'revision': self.revision,
            'roi': {
                'slot': slot,
                'deviceId': device,
                'bounds': None,
                'exposureUs': exposure,
            },
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.revision = response.json['project']['revision']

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

    def save_review(self, url, removed=()):
        response = self.client.post(
            url + '/review/save', json={'removed_samples': list(removed)},
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.get_json()

    def test_other_server_preserves_project_during_frame_review(self):
        root = Path(self.temp.name)
        other = simulated_app(
            root / 'projects',
            profile_root=root / 'profiles',
            capture_lock=root / 'host.lock',
        ).test_client()
        open_examples(other, root / 'projects', 'wake-experiment')

        url = self.start()
        status = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertTrue(status['review_pending'], status)
        paths = {
            'jet-experiment': str(self.folder),
            'wake-experiment': str(self.folder.parent / 'wake-experiment'),
        }
        removal = '/api/projects/remove'
        result = other.post(removal, json={
            'ids': list(paths), 'paths': paths, 'removeData': True,
        }).get_json()
        self.assertEqual(result['removed'], ['wake-experiment'])
        error, = result['errors']
        self.assertIn('frame review', error['message'])
        self.assertTrue((self.folder / 'project.json').is_file())

        unregister = {'ids': ['jet-experiment']}
        self.assertEqual(other.post(removal, json=unregister).json['removed'], [])
        self.save_review(url)
        self.assertEqual(
            other.post(removal, json=unregister).json,
            {'removed': ['jet-experiment'], 'errors': []},
        )

    def test_single_internal_bound_leaves_other_endpoint_open(self):
        for low, high, allowed, rejected, permitted in (
            (None, 6, 0.0001, 7, 'at most 6 Hz'),
            (6, None, 3125001, 5, 'at least 6 Hz'),
        ):
            library = self.client.get('/api/profiles').json
            profile = library['profiles'][0]
            identifier = profile.pop('id')
            profile.update(minInternalRateHz=low, maxInternalRateHz=high)
            response = self.client.put(
                f'/api/profiles/profiles/{identifier}',
                json={'revision': library['revision'], 'profile': profile},
            )
            self.assertEqual(response.status_code, 200, response.data)

            self.settings['repetitionFrequencyHz'] = allowed
            self.save()
            self.settings['repetitionFrequencyHz'] = rejected
            response = self.client.put(
                self.project + '/acquisition',
                json={'revision': self.revision, 'acquisition': self.settings},
            )
            self.assertEqual(response.status_code, 422, response.data)
            self.assertIn(permitted, response.json['error'])

    def test_current_trigger_limits_guard_save_send_and_start(self):
        library = self.client.get('/api/profiles').json
        profile = library['profiles'][0]
        identifier = profile.pop('id')
        self.assertEqual(profile['minInternalRateHz'], 0.0625)
        self.assertIsNone(profile['minExternalRateHz'])
        self.assertEqual(profile['maxInternalRateHz'], 3125000)
        self.assertEqual(profile['maxExternalRateHz'], 3125000)

        for rate in (0.0625, 3125000, 5):
            self.settings['repetitionFrequencyHz'] = rate
            self.save()

        profile.update(
            name='Bench timer',
            minInternalRateHz=6,
            maxInternalRateHz=9,
            maxExternalRateHz=20,
        )
        response = self.client.put(
            f'/api/profiles/profiles/{identifier}',
            json={'revision': library['revision'], 'profile': profile},
        )
        self.assertEqual(response.status_code, 200, response.data)
        reopened = self.client.get(self.project).json
        self.assertEqual(reopened['project']['revision'], self.revision)
        self.assertIn(
            {'id': identifier, **profile},
            reopened['opensync']['profiles'],
        )

        path = self.folder / 'project.json'
        original = path.read_bytes()
        with patch('opencapture.acquisition.api.SimulatedDevices') as devices:
            responses = [
                self.client.put(
                    self.project + '/acquisition',
                    json={
                        'revision': self.revision,
                        'acquisition': self.settings,
                    },
                ),
            ]
            responses.append(self.client.get(self.project + '/capture/timing'))
            for action in ('apply', str(uuid4())):
                response = self.client.post(
                    self.project + '/capture/' + action,
                    json={'revision': self.revision, 'start': 'physical'},
                )
                responses.append(response)

            for response in responses:
                self.assertEqual(response.status_code, 422, response.data)
                for detail in ('Bench timer', '5 Hz', '6 to 9 Hz'):
                    self.assertIn(detail, response.json['error'])
            devices.assert_not_called()

        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.folder / 'synchronizer-timing.json').exists())

        for rate in (6, 9, None):
            self.settings['repetitionFrequencyHz'] = rate
            self.save()

        self.settings.update(triggerMode='triggered', repetitionFrequencyHz=42)
        self.save()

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
        status = self.save_review(url)
        folder = Path(status['output_directory'])
        snapshot = folder / 'experiment.yaml'
        replay = load_experiment(snapshot, {'projects': self.folder})
        self.assertEqual(replay.as_dict(), yaml.safe_load(snapshot.read_bytes()))
        self.assertEqual(replay.as_dict()['image_layout'], 'Single folder')
        self.assertEqual(replay.as_dict()['capture']['on_overtrigger'], 'continue')

        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 4)
        spacing = str(replay.as_dict()['capture']['interframe_us'])
        self.assertEqual({row['interframe_us'] for row in rows}, {spacing})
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
                    for key in rows[0].keys() - {'interframe_us'}:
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

    def test_direct_run_image_download_waits_for_index_publication(self):
        run = self.folder / 'images' / 'run_example'
        images = run / 'images'
        images.mkdir(parents=True)
        image = images / 'cam0_frame_000001.tif'
        index = run / 'frames.csv'
        header = 'path,camera_slot,acquisition_order\n'
        index.write_text(header, encoding='utf-8')
        image.write_bytes(b'partial')
        query = {'path': image.relative_to(self.folder).as_posix()}
        url = self.project + '/file'

        for options in ({}, {'preview': '1'}, {'view': '1'}):
            with self.subTest(options=options):
                response = self.client.get(url, query_string=query | options)
                self.assertEqual(response.status_code, 404)

        Image.new('L', (2, 2)).save(image)
        row = f'images/{image.name},cam0,1\n'
        index.write_text(header + row, encoding='utf-8')
        with self.client.get(url, query_string=query) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, image.read_bytes())

        standalone = self.folder / 'images' / 'reference.tif'
        image.rename(standalone)
        query = {'path': standalone.relative_to(self.folder).as_posix()}
        with self.client.get(url, query_string=query) as response:
            self.assertEqual(response.data, standalone.read_bytes())

    def test_imported_images_with_unrelated_csv_are_browsable(self):
        imported = self.folder / 'images' / 'imported'
        images = imported / 'images'
        images.mkdir(parents=True)
        image = images / 'reference.tif'
        Image.new('L', (2, 2), 42).save(image)
        (imported / 'frames.csv').write_text(
            'frame,timestamp\n1,100\n', encoding='utf-8',
        )

        listing = self.client.get(
            self.project + '/files',
            query_string={'path': images.relative_to(self.folder).as_posix()},
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(
            listing.get_json()['entries'],
            [{'name': image.name, 'directory': False}],
        )

        url = self.project + '/file'
        query = {'path': image.relative_to(self.folder).as_posix()}
        with self.client.get(url, query_string=query) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, image.read_bytes())

        with self.client.get(url, query_string=query | {'preview': '1'}) as preview:
            self.assertEqual(preview.status_code, 200)
            with Image.open(BytesIO(preview.data)) as png:
                self.assertEqual(png.format, 'PNG')
                self.assertEqual(png.getpixel((0, 0)), 42)

    def test_buffered_capture_reviews_and_saves_matching_pairs(self):
        workspace = self.client.get(self.project + "/devices").get_json()
        project = workspace['project']
        first, = project['cameras']
        devices = workspace['opensync']['cameraDevices']
        peer = next(device for device in devices if device['id'] != first['deviceId'])
        cameras = [first, {**first, 'slot': 'cam1', 'deviceId': peer['id']}]
        response = self.client.put(
            self.project + '/cameras',
            json=assignment_request(workspace, 'cameras', cameras),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.revision = response.get_json()['project']['revision']

        self.set_exposure('cam1', peer['id'], 390)
        assignment = project['synchronizer']
        index = assignment['outputs'].index('unassigned')
        assignment['outputs'][index] = 'camera-1'
        response = self.client.put(
            self.project + '/synchronizer',
            json={'revision': self.revision, 'synchronizer': assignment},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.revision = response.get_json()['project']['revision']

        preview = self.client.get(self.project + '/capture/timing')
        self.assertEqual(preview.status_code, 422)
        self.assertIn('identical', preview.get_json()['error'])
        self.set_exposure('cam0', first['deviceId'], 390)

        url = self.start()
        status = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertEqual(status['outcome'], 'success', status['faults'])
        self.assertTrue(status['review_pending'])
        self.assertEqual(status['buffered_frames'], 8)
        self.assertEqual(status['completed_samples'], 2)
        self.assertEqual([row['received'] for row in status['cameras']], [4, 4])
        folder = Path(status['output_directory'])
        plan = yaml.safe_load((folder / 'experiment.yaml').read_bytes())
        exposures = [camera['exposure_us'] for camera in plan['cameras']]
        self.assertEqual(exposures, [390, 390])
        self.assertEqual(list(folder.rglob('*.tif')), [])

        review = self.client.get(url + '/review').get_json()
        self.assertTrue(review['aligned'])
        self.assertEqual(review['roles'], ['A', 'B'])
        preview = self.client.get(url + '/review/cam1/4')
        self.assertEqual(preview.mimetype, 'image/png')
        with Image.open(BytesIO(preview.data)) as image:
            self.assertEqual(image.getpixel((1, 0)), 2)

        save_frame = RunDataset.save_frame

        def publish_then_fail(dataset, pixels, **identity):
            save_frame(dataset, pixels, **identity)
            raise OSError('Save response lost after publication.')

        selection = {'removed_samples': [1]}
        with patch.object(RunDataset, 'save_frame', publish_then_fail):
            failed = self.client.post(url + '/review/save', json=selection)
        self.assertEqual(failed.status_code, 409)
        review = self.client.get(url + '/review').get_json()
        self.assertEqual(review['removed_samples'], [1])
        self.assertTrue(review['saving_started'])

        response = self.client.post(url + '/review/save', json=selection)
        self.assertEqual(response.status_code, 200, response.data)
        saved = response.get_json()
        self.assertFalse(saved['review_pending'])
        self.assertEqual(saved['buffered_frames'], 0)
        self.assertEqual([row['saved'] for row in saved['cameras']], [2, 2])
        self.assertEqual(
            self.client.post(url + '/review/save', json=selection).get_json(),
            saved,
        )

        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 4)
        self.assertEqual({row['sample'] for row in rows}, {'2'})
        self.assertEqual({row['exposure_role'] for row in rows}, {'A', 'B'})
        self.assertEqual(len(list(folder.rglob('*.tif'))), 4)

    def test_triggered_capture_can_review_before_saving_tiffs(self):
        manifest = self.folder / 'project.json'
        project = json.loads(manifest.read_bytes())
        project['synchronizer']['trigger'] = 'rising'
        manifest.write_text(json.dumps(project), encoding='utf-8')
        self.settings.update(
            triggerMode='triggered',
            repetitionFrequencyHz=3125001,
            triggerDelayUs=1000,
            triggerSkips=0,
        )
        self.save()

        url = self.start()
        status = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertEqual(status['outcome'], 'success', status['faults'])
        self.assertTrue(status['review_pending'])
        self.assertEqual(status['buffered_frames'], 4)
        removal = self.client.post(
            '/api/projects/remove', json={'ids': ['jet-experiment']},
        )
        self.assertEqual(removal.json['removed'], [])
        self.assertIn('review', removal.json['errors'][0]['message'])

        folder = Path(status['output_directory'])
        self.assertEqual(list(folder.rglob('*.tif')), [])

        response = self.client.post(
            url + '/review/save', json={'removed_samples': [1]},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.get_json()['review_pending'])
        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(
            [(row['sample'], row['exposure_role']) for row in rows],
            [('2', 'A'), ('2', 'B')],
        )

    def test_incomplete_capture_uses_the_keep_preference_after_count_check(self):
        open_camera = SimulatedDevices.open_camera

        def open_short_stream(devices, assignment):
            camera = open_camera(devices, assignment)
            read = camera.read

            def miss_last_frame():
                packet = read()
                if isinstance(packet, acquisition.Frame) and camera.order == 4:
                    return None
                return packet

            camera.read = miss_last_frame
            return camera

        def capture_short():
            with patch.object(SimulatedDevices, 'open_camera', open_short_stream):
                url = self.start()
                status = self.wait(url, lambda row: row['state'] == 'Finalized')

            self.assertEqual(status['outcome'], 'failure')
            self.assertIn('Received 3 of 4.', ' '.join(status['faults']))
            return url, status

        url, discarded = capture_short()
        self.assertEqual(discarded['discarded_frames'], 3)
        self.assertFalse(discarded['review_pending'])
        folder = Path(discarded['output_directory'])
        self.assertEqual(list(folder.rglob('*.tif')), [])
        report = yaml.safe_load((folder / 'run.yaml').read_bytes())
        self.assertEqual(report['discarded_frames'], 3)
        self.assertEqual(self.client.get(url + '/review').status_code, 404)

        self.settings['keepIncompleteCapture'] = True
        self.save()
        url, status = capture_short()
        self.assertEqual(status['buffered_frames'], 3)
        self.assertEqual(status['discarded_frames'], 0)
        review = self.client.get(url + '/review').get_json()
        self.assertFalse(review['aligned'])

        invalid = self.client.post(url + '/review/save', json={'removed_samples': [1]})
        self.assertEqual(invalid.status_code, 422)
        saved = self.client.post(url + '/review/save', json={'removed_samples': []})
        self.assertEqual(saved.status_code, 200, saved.data)

        folder = Path(status['output_directory'])
        with (folder / 'frames.csv').open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['sample'] == '' for row in rows))

    def test_incomplete_acquisition_save_preserves_frame_fault_preferences(self):
        self.settings.update(onOvertrigger='continue', keepIncompleteCapture=True)
        self.save()
        path = self.folder / 'project.json'
        before = path.read_bytes()

        incomplete = self.settings.copy()
        del incomplete['onOvertrigger']
        del incomplete['keepIncompleteCapture']
        invalid = {**self.settings, 'onOvertrigger': None}
        for acquisition in (incomplete, invalid):
            with self.subTest(acquisition=acquisition):
                response = self.client.put(
                    self.project + '/acquisition',
                    json={'revision': self.revision, 'acquisition': acquisition},
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(path.read_bytes(), before)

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
        self.save_review(url)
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
        preview = self.client.get(self.project + '/capture/timing')
        self.assertEqual(preview.status_code, result.status_code)
        self.assertEqual(preview.get_json(), result.get_json())
        program.assert_not_called()

    def test_active_capture_has_no_tiffs_and_stopping_discards_by_default(self):
        self.settings['sampleCount'] = 100
        self.save()
        url = self.start()
        try:
            active = self.wait(url, lambda row: row['buffered_frames'] > 0)
            folder = Path(active['output_directory'])
            self.assertEqual(list(folder.rglob('*.tif')), [])
            self.assertNotIn('image_folder', active)
        finally:
            self.client.post(url + '/stop', json={})
            final = self.wait(url, lambda row: row['state'] == 'Finalized')

        self.assertEqual(final['outcome'], 'abort')
        self.assertGreater(final['discarded_frames'], 0)
        self.assertFalse(final['review_pending'])
        self.assertEqual(list(folder.rglob('*.tif')), [])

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

    def test_sharpness_confirmation_waits_for_open_preview_index(self):
        url = self.start(focus_camera='cam0')
        opened = threading.Event()
        release = threading.Event()
        prepared = threading.Event()
        replacing = threading.Event()
        frame_index = capture_api.frame_index
        metadata_io = acquisition._Run.run_metadata_io

        @contextmanager
        def hold_open_index(folder):
            with frame_index(folder) as rows:
                opened.set()
                if not release.wait(10):
                    raise RuntimeError('Preview index remained blocked.')
                yield rows

        def observe_confirmation(run, operation, *args):
            if operation is acquisition._publish_confirmed_index:
                replacing.set()
            result = metadata_io(run, operation, *args)
            if (
                operation is acquisition._prepare_confirmed_frame
                and args[1] == run.matched
            ):
                prepared.set()
            return result

        with (
            patch.object(capture_api, 'frame_index', hold_open_index),
            patch.object(acquisition._Run, 'run_metadata_io', observe_confirmation),
            ThreadPoolExecutor(max_workers=1) as requests,
        ):
            try:
                self.wait(url, lambda status: status['cameras'][0]['saved'])
                preview = requests.submit(self.app.test_client().get, url + '/focus')
                self.assertTrue(opened.wait(3))
                self.client.post(url + '/stop', json={})
                self.assertTrue(prepared.wait(5))
                self.assertFalse(replacing.wait(0.2))
            finally:
                release.set()
                self.client.post(url + '/stop', json={})

            response = preview.result(timeout=5)
            self.assertEqual(response.status_code, 200, response.data)
            status = self.wait(url, lambda result: result['state'] == 'Finalized')
            self.assertEqual(status['faults'], [])
            self.assertTrue(replacing.is_set())
            self.assertGreater(status['completed_samples'], 0)
            folder = Path(status['output_directory'])
            with frame_index(folder) as rows:
                self.assertTrue(any(row['sample'] for row in rows))
            closed = self.client.post(url + '/close', json={})
            self.assertEqual(closed.status_code, 204)

    def test_sharpness_close_during_preview_read_preserves_outcome(self):
        url = self.start(focus_camera='cam0')
        try:
            self.wait(url, lambda row: row['cameras'][0]['saved'] > 0)
        finally:
            self.client.post(url + '/stop', json={})

        stopped = self.wait(url, lambda row: row['state'] == 'Finalized')
        self.assertEqual(stopped['outcome'], 'abort')
        other = self.app.test_client()

        def close_before_decode(source):
            closed = other.post(url + '/close', json={})
            self.assertEqual(closed.status_code, 204)
            return focus_preview(source)

        with patch('opencapture.acquisition.api.focus_preview', close_before_decode):
            response = self.client.get(url + '/focus')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertGreater(response.get_json()['focus']['score'], 0)
        status = self.client.get(url).get_json()
        self.assertEqual(status['outcome'], stopped['outcome'])
        self.assertEqual(status['cameras'], stopped['cameras'])

    def test_early_sharpness_stop_prevents_late_admission(self):
        self.check_delayed_admission('sharpness', {'focus_camera': 'cam0'})

    def test_early_recorded_stop_prevents_late_admission(self):
        previous = self.start()
        self.wait(previous, lambda run: run['state'] == 'Finalized')
        self.save_review(previous)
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

    def test_pending_report_keeps_buffer_for_retry_and_save(self):
        dataset_io = acquisition._Run.run_metadata_io

        def fail_final_write(run, operation, *args):
            if operation is acquisition._write_metadata and args[1].get('state') == 'Finalized':
                raise OSError('disk offline')
            return dataset_io(run, operation, *args)

        with patch.object(acquisition._Run, 'run_metadata_io', fail_final_write):
            first = self.start()
            pending = self.wait(first, lambda run: run['state'] == 'Finalized')
        self.assertTrue(pending['report_pending'])

        competing = self.project + '/capture/' + str(uuid4())
        response = self.client.post(competing, json={'revision': self.revision})
        self.assertEqual(response.status_code, 409)

        retried = self.client.post(first + '/stop', json={}).get_json()
        self.assertFalse(retried['report_pending'])
        self.assertTrue(retried['review_pending'])
        saved = self.save_review(first)
        self.assertEqual(saved['cameras'][0]['saved'], 4)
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
        previous = self.start()
        self.wait(previous, lambda row: row['state'] == 'Finalized')
        saved = self.save_review(previous)
        self.settings.update(sampleCount=100)
        self.save()
        url = self.start()
        entered = threading.Event()
        release = threading.Event()
        path_open = Path.open

        def stalled(path, *args, **kwargs):
            if path.name == 'frames.csv':
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('Frame index read remained blocked.')
            return path_open(path, *args, **kwargs)

        status = self.wait(url, lambda row: row['buffered_frames'] > 0)
        with patch.object(Path, 'open', stalled):
            def view_image():
                with self.app.test_client() as client:
                    client.get(
                        self.project + '/file',
                        query_string={'folder': saved['image_folder'], 'view': 1},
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
        self.wait(url, lambda row: row['buffered_frames'] > 0)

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
        library = self.client.get('/api/profiles').get_json()
        camera = next(
            row for row in library['cameraProfiles']
            if row['id'] == 'camera-a2a1920-160umbas'
        )
        identifier = camera.pop('id')
        camera.update(blindTimeUs=100_000, maxExposureUs=500_000)
        saved = self.client.put(
            '/api/profiles/cameraProfiles/' + identifier,
            json={'revision': library['revision'], 'profile': camera},
        )
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.set_exposure('cam0', 'gentl-cti:demo:fixture.cti:USB3:40192001:Basler:40192001', 500_000)

        url = self.start(focus_camera='cam0')
        try:
            status = self.wait(url, lambda row: row['cameras'][0]['saved'] or row['outcome'])
            self.assertTrue(status['cameras'][0]['saved'], status['faults'])
            folder = Path(status['output_directory'])
            plan = yaml.safe_load((folder / 'experiment.yaml').read_bytes())
            frequency = plan['capture']['repetition_frequency_hz']
            self.assertLessEqual(frequency, 1_000_000 / 600_000)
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
            settings.append(dict(pulse_settings(*synchronizer_config(plan))))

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
        project['synchronizer']['laserProfileId'] = 'test-diode'
        outputs = project['synchronizer']['outputs']
        outputs[:4] = ['diode-1', 'unassigned', 'unassigned', 'unassigned']
        manifest.write_text(json.dumps(project), encoding='utf-8')

        manifest = self.folder / 'project.json'
        project = json.loads(manifest.read_bytes())
        definitions = project['setupRecords']
        definitions['laserProfiles'].append({
            'id': 'test-diode',
            'name': 'Test diode',
            'kind': 'diode',
            'minDurationUs': 8,
            'minSeparationUs': 750_000,
        })
        manifest.write_text(json.dumps(project), encoding='utf-8')

        program = SimulatedDevices.program
        waveforms = []

        def inspect_waveform(devices, plan):
            waveforms.append(dict(pulse_settings(*synchronizer_config(plan)))[':PULS1:BUF'])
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

        self.assertEqual(waveforms, ['OFF,17US,ON,8US'] * 2)

        url = self.start(focus_camera='cam0')
        try:
            status = self.wait(url, lambda row: row['cameras'][0]['saved'] or row['outcome'])
            self.assertTrue(status['cameras'][0]['saved'], status['faults'])
            effective = Path(status['output_directory']) / 'experiment.yaml'
            plan = yaml.safe_load(effective.read_bytes())
            self.assertNotIn('pulse_energy_percent', plan['capture'])
            self.assertLessEqual(plan['capture']['repetition_frequency_hz'], 1_000_000 / 750_000)
            events = plan['sequence']['events_per_sample']
            lights = [
                (event['offset_us'], event['illumination_duration_us'])
                for event in events if event['illumination_output']
            ]
            self.assertEqual(lights, [(17, 8)])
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
