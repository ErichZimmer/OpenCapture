project('opencapture', version: '0.3.0', meson_version: '>=1.3')

system = host_machine.system()
cpu = host_machine.cpu_family()

if system == 'windows' and cpu == 'x86_64'
  bundle = 'windows-x86_64'
elif system == 'linux' and cpu == 'x86_64'
  bundle = 'linux-x86_64'
elif system == 'darwin' and cpu in ['x86_64', 'aarch64']
  bundle = 'macos-universal2'
else
  error('No OpenCapture CTI bundle for ' + system + ' / ' + cpu)
endif

python = import('python').find_installation(pure: false)
package_dir = python.get_install_dir() / 'opencapture'
producers = 'external/cti/basler'
checks = run_command(
  python, files('opencapture/assets.py'), producers,
  check: false,
)
if checks.returncode() != 0
  error(checks.stderr().strip())
endif

install_data(
  producers / bundle / 'ProducerGEV.cti',
  producers / bundle / 'ProducerU3V.cti',
  producers / bundle / 'License.txt',
  producers / bundle / 'pylon_Third-Party_Licenses.txt',
  install_dir: package_dir / 'adapters/cti/basler',
)

python.install_sources(
  'opencapture/__init__.py',
  'opencapture/__main__.py',
  'opencapture/acquisition/__init__.py',
  'opencapture/acquisition/api.py',
  'opencapture/acquisition/buffer.py',
  'opencapture/acquisition/camera.py',
  'opencapture/acquisition/controller.py',
  'opencapture/acquisition/hardware.py',
  'opencapture/acquisition/sequence.py',
  'opencapture/acquisition/sharpness.py',
  'opencapture/acquisition/simulated.py',
  'opencapture/adapters/__init__.py',
  'opencapture/adapters/camera.py',
  'opencapture/adapters/cti.py',
  'opencapture/adapters/discovery.py',
  'opencapture/adapters/genicam.py',
  'opencapture/adapters/opensync.py',
  'opencapture/adapters/registry.py',
  'opencapture/adapters/synchronizer.py',
  'opencapture/app.py',
  'opencapture/assets.py',
  'opencapture/calibration/__init__.py',
  'opencapture/calibration/api.py',
  'opencapture/calibration/cameras.py',
  'opencapture/calibration/dataset.py',
  'opencapture/calibration/hardware.py',
  'opencapture/calibration/rig.py',
  'opencapture/calibration/service.py',
  'opencapture/calibration/synchronizer.py',
  'opencapture/dataset.py',
  'opencapture/experiment.py',
  'opencapture/host.py',
  'opencapture/profiles/__init__.py',
  'opencapture/profiles/definitions.py',
  'opencapture/profiles/library.py',
  'opencapture/profiles/records.py',
  'opencapture/projects/__init__.py',
  'opencapture/projects/assignments.py',
  'opencapture/projects/folder_picker.py',
  'opencapture/projects/folders.py',
  'opencapture/projects/native_directory.py',
  'opencapture/projects/settings.py',
  'opencapture/projects/store.py',
  'opencapture/user_state.py',
  'opencapture/validation.py',
  preserve_path: true,
)

foreach directory : ['samples', 'static', 'templates']
  install_subdir('opencapture/' + directory, install_dir: package_dir)
endforeach

install_subdir(
  'opencapture/defaults',
  install_dir: package_dir,
  exclude_directories: ['adapters/__pycache__'],
)
