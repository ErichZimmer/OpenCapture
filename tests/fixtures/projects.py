import shutil
from pathlib import Path
from unittest.mock import Mock

from opencapture.app import create_app
from opencapture.projects.store import read_record
from opencapture.user_state import UserState

SAMPLES = Path(__file__).resolve().parents[2] / 'opencapture' / 'samples'
JET_PROJECT = SAMPLES / 'jet-experiment'
CATALOG = Path(__file__).with_name('catalog.json')


def simulated_app(root, **options):
    root = Path(root)
    catalog = read_record(CATALOG)
    devices = {key: catalog[key] for key in ('devices', 'cameraDevices')}
    inventory = Mock()
    inventory.latest = {**devices, 'issues': []}
    inventory.snapshot.return_value = inventory.latest
    return create_app(
        root,
        demo=True,
        user_state=UserState(root / '.host'),
        inventory=inventory,
        **options,
    )


def open_examples(client, root, *names):
    for name in names:
        folder = Path(root) / name
        shutil.copytree(
            SAMPLES / name,
            folder,
            ignore=shutil.ignore_patterns('calibration', 'images'),
        )
        response = client.post('/api/projects/open', json={'path': str(folder)})
        if response.status_code != 200:
            raise AssertionError(response.get_json())
