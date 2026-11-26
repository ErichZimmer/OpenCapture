"""Check the offline browser dependency before producing a distribution."""

import runpy
from pathlib import Path

from setuptools import setup


source = Path(__file__).parent / "opencapture"
verify = runpy.run_path(str(source / "assets.py"))["verify_vendor"]
verify(source / "static" / "vendor")
setup()
