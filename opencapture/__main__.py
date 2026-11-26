"""Start a local OpenCapture workspace."""

import argparse

from .app import create_app


def main():
    parser = argparse.ArgumentParser(description="Open the local OpenCapture project workspace.")
    parser.add_argument("--projects", metavar="DIRECTORY", help="capture-host directory for project folders")
    parser.add_argument("--port", type=int, default=5000, help="loopback HTTP port (default 5000)")
    args = parser.parse_args()

    app = create_app(args.projects)
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
