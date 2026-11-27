"""Check bundled files before producing a distribution."""

import runpy
from pathlib import Path

from setuptools import setup


source = Path(__file__).parent / "opencapture"
checks = runpy.run_path(str(source / "assets.py"))
checks["verify_vendor"](source / "static" / "vendor")
checks["verify_starter"](source / "defaults")
setup()
