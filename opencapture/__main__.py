"""Start a local OpenCapture workspace."""

import argparse
from importlib import import_module

from .app import create_app
from .capture_rig import BaslerOpenSyncRig, FixtureRig
from .hardware import hardware_rig_factory


def main():
    parser = argparse.ArgumentParser(description="Open the local OpenCapture project workspace.")
    parser.add_argument("--projects", metavar="DIRECTORY", help="capture-host directory for project folders")
    parser.add_argument("--demo", action="store_true", help="use the prototype sample projects and device inventory")
    parser.add_argument("--port", type=int, default=5000, help="loopback HTTP port (default 5000)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--calibration-hardware", metavar="WIRING.json",
                        help="use connected Basler cameras and OpenSync with the supplied host wiring")
    source.add_argument("--calibration-adapters", metavar="MODULE:FACTORY",
                        help="use a host factory returning existing Basler and OpenSync adapters")
    args = parser.parse_args()

    rig_factory = FixtureRig
    if args.calibration_hardware:
        try:
            rig_factory = hardware_rig_factory(args.calibration_hardware)
        except (ValueError, OSError) as error:
            parser.error(str(error))
    elif args.calibration_adapters:
        try:
            module, name = args.calibration_adapters.split(":", 1)
            adapters = getattr(import_module(module), name)
            if not callable(adapters):
                raise ValueError("factory must be callable")
        except (ImportError, AttributeError, ValueError) as error:
            parser.error(f"Cannot load calibration adapters: {error}")

        def rig_factory(workspace):
            basler, opensync = adapters(workspace)
            return BaslerOpenSyncRig(workspace, basler, opensync)

    app = create_app(args.projects, capture_rig=rig_factory, demo=args.demo)
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
