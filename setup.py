import os
import runpy
from pathlib import Path

from setuptools import setup


source = Path(__file__).parent / 'opencapture'
checks = runpy.run_path(str(source / 'assets.py'))
checks['verify_vendor'](source / 'static' / 'vendor')
checks['verify_starter'](source / 'defaults')

# Give independently built wheels stable ZIP timestamps.
os.environ.setdefault('SOURCE_DATE_EPOCH', '315532800')
setup()
