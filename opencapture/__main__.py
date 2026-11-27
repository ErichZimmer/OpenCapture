import argparse
import json
import os
import sys
import tempfile
from importlib import import_module
from pathlib import Path

from filelock import Timeout

from .adapter_registry import ADAPTER_EXPORTS, AdapterRegistry
from .app import create_app
from .capture_rig import BaslerOpenSyncRig, FixtureRig
from .discovery import DeviceInventory
from .experiment import load_experiment
from .hardware import hardware_rig_factory
from .project_folders import default_project_root, outside_state
from .store import ROOT
from .user_state import MANIFEST, UserState
from .validation import ProjectError


def main(argv=None):
    parser = argparse.ArgumentParser(description='OpenCapture capture host')
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve', help='open the local project workspace')
    validate = commands.add_parser('validate', help='print a resolved experiment plan')
    validate.add_argument('experiment', metavar='experiment.yaml')
    validate.add_argument(
        '--projects',
        metavar='DIRECTORY',
        help='authorized capture root',
    )
    commands.add_parser('devices', help='list devices using identification queries')
    _serve_options(serve)

    arguments = list(sys.argv[1:] if argv is None else argv)
    first = arguments[0] if arguments else ''
    if not first or (first.startswith('-') and first not in ('-h', '--help')):
        arguments.insert(0, 'serve')
    args = parser.parse_args(arguments)

    try:
        if args.command == 'validate':
            root = (
                args.projects
                or os.environ.get('OPENCAPTURE_PROJECT_ROOT')
                or default_project_root((Path.home() / '.opencapture').resolve())
            )
            plan = load_experiment(args.experiment, {ROOT['id']: root})
            print(json.dumps(plan.as_dict(), indent=2))
        elif args.command == 'devices':
            print(json.dumps(_discover_devices(), indent=2))
        else:
            _serve(serve, args)
    except (OSError, ProjectError, Timeout) as error:
        parser.error(str(error))


def _discover_devices():
    state_root = (Path.home() / '.opencapture').resolve()
    registry = None
    if (state_root / MANIFEST).exists():
        state = UserState(state_root, initialize=False)
        registry = AdapterRegistry(state)

    lock = os.environ.get('OPENCAPTURE_HOST_LOCK')
    if not lock:
        lock = Path(tempfile.gettempdir()) / 'opencapture-acquisition.lock'

    inventory = DeviceInventory(outside_state(lock, state_root), registry)
    return inventory.snapshot(refresh=True)


def _serve_options(parser):
    parser.add_argument(
        '--projects',
        metavar='DIRECTORY',
        help='capture-host directory for project folders',
    )
    parser.add_argument(
        '--demo',
        action='store_true',
        help='use the prototype sample projects and device inventory',
    )
    parser.add_argument('--port', type=int, default=5000, help='loopback HTTP port (default 5000)')

    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        '--calibration-hardware',
        metavar='WIRING.json',
        help='use connected Basler cameras and OpenSync with the supplied host wiring',
    )
    source.add_argument(
        '--calibration-adapters',
        metavar='MODULE:FACTORY',
        help='use a host factory returning existing Basler and OpenSync adapters',
    )
    source.add_argument(
        '--install-adapter',
        nargs=2,
        metavar=('ID', 'FILE.py'),
        help='install a local GenICam or OpenSync adapter and update its SHA-256',
    )
    source.add_argument(
        '--verify-state',
        action='store_true',
        help='verify the complete local app-data manifest',
    )


def _serve(parser, args):
    if args.install_adapter and args.install_adapter[0] not in ADAPTER_EXPORTS:
        parser.error('Choose genicam or opensync for --install-adapter.')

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

    rig_factory = FixtureRig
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
            basler, opensync = adapters(workspace)
            return BaslerOpenSyncRig(workspace, basler, opensync)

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
    main()
