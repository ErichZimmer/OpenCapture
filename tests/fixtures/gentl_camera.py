import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from genicam import genapi

from opencapture.adapters.cti import camera_route, install_cti
from opencapture.adapters.registry import AdapterRegistry, selected_camera
from opencapture.user_state import UserState


class Feature:
    def __init__(self, value, *, maximum=None):
        self.value = value
        self.min = 1
        self.max = maximum


class GenTLCameraFixture(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = UserState(root / '.opencapture')
        self.registry = AdapterRegistry(self.state)
        source = root / 'custom.cti'
        source.write_bytes(b'fixture producer')
        bundle = install_cti(self.state, 'fixture', [source])
        self.path = bundle / source.name

        self.devices = {}
        self.producers = []
        self.infos = []
        for serial in ('A', 'B'):
            info = SimpleNamespace(
                parent=SimpleNamespace(id_='usb'),
                id_=f'id-{serial}',
                serial_number=serial,
                vendor='Fixture',
                model='Test',
                tl_type='U3V',
            )
            self.infos.append(info)
            nodes = SimpleNamespace(
                ExposureTime=Feature(100, maximum=10000),
                TriggerMode=Feature('Off'),
                TriggerSource=Feature('Line2'),
                TriggerActivation=Feature('FallingEdge'),
                TriggerSoftware=Mock(),
                AcquisitionStop=Mock(),
                PixelFormat=Feature('Mono16'),
                Width=Feature(3, maximum=3),
                Height=Feature(2, maximum=2),
            )
            nodes.PixelFormat.get_int_value = lambda: 0x01100007
            device = Mock(data_streams=[object()])
            device._module_event_monitor_thread_dict = {}
            device.remote_device.node_map = nodes
            device.try_fetch.return_value = None
            self.devices[serial] = device

        class Producer:
            def __enter__(producer):
                return producer

            def __exit__(producer, *args):
                producer.closed = True

            def add_file(producer, path, *, check_existence):
                self.assertEqual(path, str(self.path))
                self.assertTrue(check_existence)

            def update(producer):
                producer.device_info_list = list(reversed(self.infos))
                producer.has_revised_device_info_list = True

            def create(producer, info, *, config):
                self.assertIn(info, self.infos)
                return self.devices[info.serial_number]

        def make_producer():
            producer = Producer()
            producer.closed = False
            self.producers.append(producer)
            return producer

        sdk = SimpleNamespace(
            Harvester=make_producer,
            Callback=object,
            ParameterKey=SimpleNamespace(
                ENABLE_EVENT_MONITOR=1,
                TIMEOUT_PERIOD_ON_UPDATE_EVENT_DATA_CALL=2,
            ),
            ParameterSet=dict,
        )
        self.enterContext(patch.dict(sys.modules, {'harvesters.core': sdk}))
        self.enterContext(patch.object(genapi, 'is_available', return_value=True))

    def camera(self, serial):
        driver = selected_camera('genicam', self.registry)
        info = next(info for info in self.infos if info.serial_number == serial)
        assignment = {
            'alias': 'cam0' if serial == 'A' else 'cam1',
            'device_id': camera_route(self.path, info),
            'serial': serial,
            'pixel_format': 'Mono16',
            'trigger_input': 'Line1',
            'trigger_edge': 'rising',
            'exposure_us': 400,
        }
        return driver(), assignment
