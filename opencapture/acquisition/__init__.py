from ..adapters.camera import CameraStream, Frame, StreamEvent

__all__ = [
    'AcquisitionController',
    'CameraCounts',
    'CameraStream',
    'CaptureDevices',
    'Frame',
    'RunSnapshot',
    'StreamEvent',
]


def __getattr__(name):
    # Experiment planning imports acquisition.camera before the dataset
    # writer can import the experiment's path helpers.
    if name not in __all__:
        raise AttributeError(name)

    from . import controller

    return getattr(controller, name)
