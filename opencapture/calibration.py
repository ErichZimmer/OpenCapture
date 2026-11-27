"""One capture-host owner for preview, acquisition, storage and confirmed cleanup."""

import logging
import math
import os
import tempfile
import threading
import time
from bisect import bisect_right
from pathlib import Path
from uuid import UUID

from filelock import FileLock, Timeout

from .calibration_dataset import CalibrationDataset
from .capture_rig import FixtureRig, SynchronizationLost
from .validation import ProjectError, object_fields

LOG = logging.getLogger(__name__)


def number(value, label, low, high):
    valid = type(value) in (int, float) and low <= value <= high and math.isfinite(value)
    if not valid:
        message = f'{label} must be between {low:g} and {high:g}.'
        raise ProjectError(message)

    return value


def save_tiffs_flag(value):
    if type(value) is not bool:
        raise ProjectError('Save TIFFs must be true or false.')

    return value


class CalibrationService:
    def __init__(self, projects, rig_factory=FixtureRig, lock_path=None):
        self.projects = projects
        self.rig_factory = rig_factory

        path = (
            lock_path
            or os.environ.get('OPENCAPTURE_HOST_LOCK')
            or Path(tempfile.gettempdir()) / 'opencapture-acquisition.lock'
        )
        self.host = FileLock(
            path,
            thread_local=False,
            timeout=0,
            preserve_lock_file=os.name == 'nt',
        )

        self.guard = threading.RLock()
        self.owner = None

    def open(self, project_id, token, *, save_tiffs=True):
        save_tiffs_flag(save_tiffs)

        try:
            if str(UUID(token)) != token:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ProjectError('A valid calibration session ID is required.') from None

        with self.guard:
            if self.owner:
                self._check(project_id, token)
                return self.snapshot()

            workspace = self.projects.load(project_id)

            try:
                self.host.acquire()
            except Timeout:
                message = 'Another acquisition or camera utility is using the capture host.'
                raise ProjectError(message, 409) from None

            try:
                calibration_folder = self.projects.calibration_folder(project_id)
                self.dataset = CalibrationDataset(calibration_folder)
                self.rig = self.rig_factory(workspace)
            except Exception:
                self.host.release()
                raise

            self.owner = (project_id, token)
            self.state = 'idle'
            self.ready = False
            self.error = None
            self.error_id = 0
            self.last_trigger = None
            self.last_frames = {}
            self.z, self.units = None, 'mm'
            self.save_tiffs = save_tiffs
            self.sync_assigned = workspace['project']['synchronizer']['deviceId'] is not None
            self.heartbeat = time.monotonic()

            try:
                self.rig.open()
                self.groups = self.dataset.groups()
                self.requested_exposures = self.rig.exposures.copy()
                self.ready = True
            except Exception:
                try:
                    self.rig.close()
                except Exception as cleanup_error:
                    self.state = 'fault'
                    self._report(cleanup_error)
                    self._watch(self.owner)
                    message = (
                        f'Opening failed and cleanup requires another Exit attempt: {cleanup_error}'
                    )
                    raise ProjectError(message, 503) from cleanup_error
                self._release()
                raise
            self._watch(self.owner)

            return self.snapshot()

    def _watch(self, owner):
        threading.Thread(
            target=self._run,
            args=(owner,),
            daemon=True,
            name='calibration-acquisition',
        ).start()

    def _check(self, project_id, token):
        if self.owner != (project_id, token):
            message = (
                'Another utility owns the capture host.'
                if self.owner
                else 'This calibration session has ended.'
            )
            raise ProjectError(message, 409)

        self.heartbeat = time.monotonic()

    def snapshot(self):
        if not self.ready:
            raise ProjectError('Opening the cameras failed. Choose Exit to retry cleanup.', 503)

        return {
            'state': self.state,
            'cameras': self.rig.cameras,
            'exposures': self.rig.exposures,
            'limits': self.rig.limits,
            'supportsTrigger': self.rig.supports_trigger,
            'rateLimits': [self.rig.min_rate, self.rig.max_rate],
            'source': self.rig.source,
            'canAcquire': bool(self.rig.cameras and self.sync_assigned),
            'saveTiffs': self.save_tiffs,
            'groups': self.groups,
            'error': self.error,
            'errorId': self.error_id,
        }

    def status(self, project_id, token):
        with self.guard:
            self._check(project_id, token)
            return self.snapshot()

    def _report(self, error):
        self.error = str(error) or type(error).__name__
        self.error_id += 1
        LOG.warning('Calibration acquisition: %s', self.error)

    def _run(self, owner):
        wait = 0.005
        while True:
            time.sleep(wait)
            wait = 0.005

            with self.guard:
                if self.owner is not owner:
                    return

                if time.monotonic() - self.heartbeat > 150:
                    try:
                        self._close()
                        return
                    except Exception as error:
                        self.state = 'fault'
                        self._report(error)
                        self.heartbeat = time.monotonic()

                if self.state not in ('timed', 'triggered'):
                    wait = 0.05
                    continue

                try:
                    packet = self.rig.next_group()
                    if packet is None:
                        continue

                    self._accept(packet)
                    wait = 0  # Yield the lock, then drain queued hardware frames immediately.
                except SynchronizationLost as error:
                    try:
                        self.rig.stop()
                        self.rig.start(self.state, self.rate)
                        self.last_trigger = None
                        self.last_frames = {}
                        message = f'{error} Group discarded. Cameras are synchronized again.'
                        self._report(message)
                    except Exception as recovery_error:
                        self._fault(recovery_error)
                except Exception as error:
                    self._fault(error)

    def _accept(self, packet):
        identity, frames = packet
        expected = {item['deviceId'] for item in self.rig.cameras}

        invalid_group = (
            identity is None
            or identity == self.last_trigger
            or set(frames) != expected
            or any(frame['triggerId'] != identity for frame in frames.values())
        )
        if invalid_group:
            raise SynchronizationLost('A frame was missing or out of sequence.')

        self.last_trigger = identity
        self.last_frames = frames

        # Saving and Z apply at the common trigger, including frames still in flight at Stop.
        windows = [frame['triggerWindowNs'] for frame in frames.values()]
        first = min(interval[0] for interval in windows)
        last = max(interval[1] for interval in windows)
        first_index = bisect_right(self.capture_history, first, key=lambda entry: entry[0]) - 1

        if first_index < 0:
            raise SynchronizationLost('The trigger predates the available capture settings.')

        self.capture_history = self.capture_history[first_index:]
        end = bisect_right(self.capture_history, last, key=lambda entry: entry[0])
        if end > 1:
            changed = (
                'Save TIFFs' if any(pose is None for _, pose in self.capture_history[:end]) else 'Z'
            )
            message = (
                f'Capture discarded because {changed} changed within the uncertainty '
                f'of trigger {identity}.'
            )
            self._report(message)
            return

        _, pose = self.capture_history[0]
        if pose is not None:
            position, units = pose
            group = self.dataset.save(
                self.rig.cameras,
                frames,
                identity,
                position,
                units,
                self.rig.source,
                self.state,
            )
            self.groups = [group, *self.groups]

    def _saved_pose(self):
        # None means display only. A recorded capture can itself have an unspecified Z.
        return (self.z, self.units) if self.save_tiffs else None

    def _remember_capture_settings(self):
        if self.state in ('timed', 'triggered'):
            pose = self._saved_pose()
            if pose != self.capture_history[-1][1]:
                self.capture_history.append((time.perf_counter_ns(), pose))

    def _fault(self, error):
        self.state = 'fault'

        try:
            self.rig.stop()
        except Exception as stop_error:
            message = f'{error} Stop could not be confirmed: {stop_error}'
            self._report(message)
        else:
            self._report(error)

    def _release(self):
        self.owner = None
        self.host.release()

    def _close(self):
        if self.ready and self.state in ('timed', 'triggered'):
            self._finish()

        self.rig.close()
        self._release()

    def _finish(self):
        previous_error = self.error_id

        try:
            if self.state in ('timed', 'triggered'):
                for packet in self.rig.finish_groups():
                    self._accept(packet)
        finally:
            self.rig.stop()

        self.state = 'idle'
        self.last_frames = {}

        if self.error_id > previous_error:
            raise ProjectError(self.error, 409)

    def action(self, project_id, token, action, data):
        with self.guard:
            if action == 'close' and self.owner != (project_id, token):
                return {'state': 'closed'}

            self._check(project_id, token)
            if not self.ready and action != 'close':
                message = 'Exit the incomplete camera session before starting another.'
                raise ProjectError(message, 409)

            if action in ('close', 'stop'):
                object_fields(data, ())
                try:
                    if action == 'close':
                        self._close()
                        return {'state': 'closed'}
                    self._finish()
                except ProjectError:
                    raise
                except Exception as error:
                    self.state = 'fault'
                    self._report(error)
                    raise ProjectError(self.error, 503) from error

            elif action == 'save-tiffs':
                object_fields(data, ('saveTiffs',), ('saveTiffs',))
                self.save_tiffs = save_tiffs_flag(data['saveTiffs'])
                self._remember_capture_settings()

            elif action == 'settings':
                self._apply_settings(data)

            elif action == 'start':
                self._start_acquisition(data)

            elif action == 'trigger':
                object_fields(data, ())
                if self.state != 'triggered' or not self.rig.supports_trigger:
                    message = 'On-screen triggering is unavailable for this acquisition.'
                    raise ProjectError(message, 409)
                self.rig.software_trigger()

            elif action == 'remove':
                object_fields(data, ('number',), ('number',))
                if type(data['number']) is not int or not 1 <= data['number'] < 2**63:
                    raise ProjectError('Select a saved capture group.')
                self.dataset.remove(data['number'])
                self.groups = self.dataset.groups()

            else:
                raise ProjectError('Unknown calibration action.', 404)

            return self.snapshot()

    def _apply_settings(self, data):
        fields = ('exposures', 'z', 'units')
        object_fields(data, fields, fields)

        exposures = data['exposures']
        if not isinstance(exposures, dict) or exposures.keys() != self.rig.exposures.keys():
            raise ProjectError('Set an exposure for each participating camera.')

        for key, value in exposures.items():
            number(value, 'Exposure (µs)', *self.rig.limits[key])

        z = data['z']
        if z is not None and (type(z) not in (int, float) or not -1e308 <= z <= 1e308):
            raise ProjectError('Z position must be a finite number.')

        units = data['units']
        if units not in ('mm', 'µm', 'cm', 'm', 'in'):
            raise ProjectError('Choose a supported Z unit.')

        exposure_changed = exposures != self.requested_exposures and exposures != self.rig.exposures
        if exposure_changed:
            if self.state != 'idle':
                raise ProjectError('Stop acquisition to change a camera exposure.', 409)
            self.rig.set_exposures(exposures)

        self.requested_exposures = exposures.copy()
        self.z = z
        self.units = units
        self._remember_capture_settings()

    def _start_acquisition(self, data):
        object_fields(data, ('mode', 'rate'), ('mode', 'rate'))

        mode = data['mode']
        if mode not in ('timed', 'triggered') or self.state != 'idle':
            raise ProjectError('Stop the current acquisition before starting another.', 409)

        if not self.rig.cameras or not self.sync_assigned:
            raise ProjectError('Assign cameras and a synchronizer before acquisition.', 409)

        self.rate = number(data['rate'], 'Rate (Hz)', self.rig.min_rate, self.rig.max_rate)
        self.capture_history = [(0, self._saved_pose())]

        try:
            self.rig.start(mode, self.rate)
        except Exception as error:
            self._fault(error)
            raise

        self.state = mode
        self.last_trigger = None

    def image(self, project_id, token, slot, group):
        with self.guard:
            self._check(project_id, token)
            if group is not None:
                return self.dataset.frame(group, slot)

            camera = next((item for item in self.rig.cameras if item['slot'] == slot), None)
            if not camera:
                raise ProjectError('Choose a participating camera.', 404)

            device = camera['deviceId']
            if self.state == 'idle':
                return self.rig.preview(device)

            frame = self.last_frames.get(device)
            return frame['image'] if frame else None
