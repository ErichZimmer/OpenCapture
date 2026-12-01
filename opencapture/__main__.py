import argparse
import json
import os
import signal
import subprocess
import sys
from functools import partial
from importlib import import_module
from pathlib import Path
from threading import current_thread, main_thread
from time import sleep
from uuid import uuid4

from filelock import Timeout

from .acquisition.controller import AcquisitionController
from .acquisition.hardware import HardwareDevices
from .acquisition.simulated import SimulatedDevices
from .adapters.cti import install_cti
from .adapters.discovery import DISCOVERY_TIMEOUT
from .adapters.registry import AdapterRegistry, selected_synchronizer
from .app import create_app
from .calibration.hardware import hardware_rig_factory
from .calibration.rig import HardwareCaptureRig
from .experiment import load_experiment
from .host import capture_lock_path
from .projects.folders import app_data_root, default_project_root
from .projects.store import ROOT
from .user_state import UserState
from .validation import ProjectError


def main(argv=None):
    parser = argparse.ArgumentParser(description='OpenCapture capture host')
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve', help='open the local project workspace')
    validate = commands.add_parser('validate', help='print a resolved experiment plan')
    run = commands.add_parser('run', help='record a finite camera capture')

    run.add_argument(
        '--simulate',
        action='store_true',
        help='use deterministic simulated devices',
    )
    for command in (validate, run):
        command.add_argument('experiment', metavar='experiment.yaml')
        command.add_argument(
            '--projects',
            metavar='DIRECTORY',
            help='authorized capture root',
        )

    commands.add_parser('devices', help='list devices using identification queries')
    cti = commands.add_parser('install-cti', help='import a local GenTL producer bundle')
    cti.add_argument('vendor', metavar='VENDOR', help='vendor folder name')
    cti.add_argument(
        'files',
        nargs='+',
        metavar='FILE',
        help='producers, dependencies and licenses',
    )
    _serve_options(serve)

    arguments = list(sys.argv[1:] if argv is None else argv)
    first = arguments[0] if arguments else ''
    if not first or (first.startswith('-') and first not in ('-h', '--help')):
        arguments.insert(0, 'serve')
    args = parser.parse_args(arguments)

    try:
        if args.command in ('validate', 'run'):
            root = (
                args.projects
                or os.environ.get('OPENCAPTURE_PROJECT_ROOT')
                or default_project_root(app_data_root())
            )
            roots = {ROOT['id']: root}
            plan = load_experiment(args.experiment, roots)
            if args.command == 'run':
                return _run_capture(plan, roots, args.simulate)

            print(json.dumps(plan.as_dict(), indent=2))
        elif args.command == 'devices':
            return _discover_devices()
        elif args.command == 'install-cti':
            state = UserState(app_data_root())
            folder = install_cti(state, args.vendor, args.files)
            print(f'Installed GenTL bundle in {folder}')
        else:
            _serve(serve, args)
    except (OSError, ProjectError, Timeout) as error:
        parser.error(str(error))


def _run_capture(plan, roots, simulate):
    devices = SimulatedDevices
    if not simulate:
        sync = plan.as_dict()['opensync']
        adapter = selected_synchronizer(sync['profile']['adapter'])
        adapter.validate_selector(sync['device'])
        devices = partial(HardwareDevices, adapter_class=adapter)

    controller = AcquisitionController(
        roots,
        devices,
        capture_source='simulated' if simulate else 'hardware',
    )
    run_id = str(uuid4())
    print(f'Run {run_id}', flush=True)

    snapshot = None
    previous = None
    stop_pending = False
    while True:
        try:
            if stop_pending:
                snapshot = controller.stop(run_id)
                stop_pending = False
            elif snapshot is None:
                snapshot = controller.start(run_id, plan)

            if snapshot.state == 'Finalized':
                break

            received = sum(camera.received for camera in snapshot.cameras)
            saved = sum(camera.saved for camera in snapshot.cameras)
            progress = (snapshot.state, snapshot.completed_samples, received, saved)
            if progress != previous:
                count = f'{snapshot.completed_samples}/{snapshot.samples}'
                print(
                    f'{snapshot.state} {count} samples, {received} received, {saved} saved',
                    flush=True,
                )
                previous = progress

            # Periodically return to Python to dispatch console interrupts.
            snapshot = controller.wait_for_change(snapshot, timeout=0.1)
        except KeyboardInterrupt:
            stop_pending = True
        except ProjectError as error:
            if not stop_pending or error.status != 404:
                raise
            print('Interrupted before capture started.', file=sys.stderr)
            return 1

    if snapshot.cleanup_required or snapshot.report_pending:
        snapshot = _finish_cleanup(controller, snapshot)

    ready_to_save = not (snapshot.cleanup_required or snapshot.report_pending)
    if snapshot.review_pending and ready_to_save:
        try:
            snapshot = controller.save_review(run_id, [])
        except ProjectError as error:
            print(str(error), file=sys.stderr)
            snapshot = controller.snapshot(run_id)

    print(f'Finalized {snapshot.outcome} {snapshot.completed_samples}/{snapshot.samples}')
    if snapshot.discarded_frames:
        print(f'Discarded {snapshot.discarded_frames} buffered frames.')
    if snapshot.output_directory:
        print(f'Output directory: {snapshot.output_directory}')
    for fault in snapshot.faults:
        print(fault, file=sys.stderr)
    if snapshot.cleanup_required:
        print(f'Last observed device status: {snapshot.device_status}', file=sys.stderr)

    saved = ready_to_save and not snapshot.review_pending
    return 0 if snapshot.outcome == 'success' and saved else 1


def _finish_cleanup(controller, snapshot):
    # The stop intent has already been handled. Keep the owning process
    # alive through retries, including while a disconnected Pico returns.
    interrupt = None
    if current_thread() is main_thread():
        interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)

    try:
        while True:
            try:
                controller.retry_cleanup(snapshot.run_id)
            except ProjectError as error:
                print(f'Cleanup pending for {snapshot.run_id}: {error}', file=sys.stderr)

            snapshot = controller.snapshot(snapshot.run_id)
            if not (snapshot.cleanup_required or snapshot.report_pending):
                return snapshot

            if not (snapshot.cleanup_required or snapshot.frames_pending):
                print('Final report publication remains pending.', file=sys.stderr)
                return snapshot

            if snapshot.cleanup_required:
                reason = 'Host reserved. Restore the device or storage connection.'
            else:
                reason = 'Dataset recovery pending. Restore the storage connection.'
            print(
                f'{reason} Cleanup will retry in two seconds.',
                file=sys.stderr,
                flush=True,
            )
            sleep(2)
    finally:
        if interrupt is not None:
            signal.signal(signal.SIGINT, interrupt)


def _discover_devices():
    state_root = app_data_root()
    lock = capture_lock_path(state_root=state_root)
    command = [
        sys.executable,
        '-B',
        '-m',
        'opencapture.adapters.discovery',
        str(state_root),
        str(lock),
        str(Path.cwd()),
    ]

    # Use this installation for the worker. run() kills and reaps the
    # scanner on timeout, including when a vendor ignores SIGTERM.
    try:
        result = subprocess.run(
            command,
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=DISCOVERY_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        message = 'Device discovery timed out. The scanner was stopped.'
        raise ProjectError(message) from error

    if result.returncode:
        message = result.stderr.strip() or (
            f'Discovery scanner exited with code {result.returncode}.'
        )
        raise ProjectError(message)

    sys.stderr.write(result.stderr)
    print(result.stdout, end='')


def _serve_options(parser):
    parser.add_argument(
        '--projects',
        metavar='DIRECTORY',
        help='capture-host directory for project folders',
    )
    parser.add_argument(
        '--demo',
        action='store_true',
        help='use the sample workspace and simulated acquisition devices',
    )
    parser.add_argument('--port', type=int, default=5000, help='loopback HTTP port (default 5000)')

    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        '--calibration-hardware',
        metavar='WIRING.json',
        help='use assigned cameras and a synchronizer with the supplied host wiring',
    )
    source.add_argument(
        '--calibration-adapters',
        metavar='MODULE:FACTORY',
        help='use a host factory returning camera and synchronizer adapters',
    )
    source.add_argument(
        '--install-adapter',
        nargs=2,
        metavar=('ID', 'FILE.py'),
        help='install a local adapter and update its SHA-256',
    )
    source.add_argument(
        '--verify-state',
        action='store_true',
        help='verify the complete local app-data manifest',
    )


def _serve(parser, args):
    user_state = None
    registry = None
    try:
        if args.calibration_hardware or args.install_adapter or args.verify_state:
            state_root = Path.home() / '.opencapture'
            user_state = UserState(state_root, initialize=not args.verify_state)
            registry = AdapterRegistry(user_state)

        if args.install_adapter:
            file = registry.install(*args.install_adapter)
            print(f'Installed {file} in {user_state.root}')
            return

        if args.verify_state:
            file_count = user_state.verify()
            print(f'Verified {file_count} files in {user_state.root}')
            return
    except (OSError, ProjectError, Timeout) as error:
        parser.error(str(error))

    rig_factory = None
    if args.calibration_hardware:
        try:
            rig_factory = hardware_rig_factory(args.calibration_hardware, registry)
        except (ValueError, OSError, ProjectError, Timeout) as error:
            parser.error(str(error))
    elif args.calibration_adapters:
        try:
            module, name = args.calibration_adapters.split(':', 1)
            adapters = getattr(import_module(module), name)
            if not callable(adapters):
                raise ValueError('factory must be callable')
        except (ImportError, AttributeError, ValueError) as error:
            message = f'Cannot load calibration adapters: {error}'
            parser.error(message)

        def rig_factory(workspace):
            camera_devices, synchronizer = adapters(workspace)
            return HardwareCaptureRig(workspace, camera_devices, synchronizer)

    try:
        app = create_app(
            args.projects,
            capture_rig=rig_factory,
            demo=args.demo,
            user_state=user_state,
        )
    except (OSError, ProjectError, Timeout) as error:
        parser.error(str(error))

    app.run(host='127.0.0.1', port=args.port, debug=False, use_reloader=False)


if __name__ == '__main__':
    sys.exit(main())
