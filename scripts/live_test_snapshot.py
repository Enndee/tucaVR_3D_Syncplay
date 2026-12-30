"""Create an LF-only disposable test snapshot; never build or deploy an APK."""
from pathlib import Path
import shutil
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
destination = Path(tempfile.mkdtemp(prefix='tucavr-live-tests-'))
files = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'])
for raw in set(files.split(b'\0')) - {b''}:
    name = raw.decode('utf8')
    source = root / name
    if not source.is_file():
        continue
    target = destination / name
    target.parent.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    if b'\0' not in data:
        data = data.replace(b'\r\n', b'\n')
    target.write_bytes(data)
print(destination, flush=True)
sdk = Path(r'D:\3DSyncBuild\tucavr-audio-lab-20261117-135117\sdk')
if not (sdk / 'meta-openxr-sdk' / 'OpenXR').is_dir():
    raise SystemExit('INVALID: SDK missing')
command = ['docker', 'run', '--rm', '--user', '1000:1000', '-v', str(destination) + ':/project',
           '-v', str(sdk) + ':/project/sdk:ro', '-v', 'tucavr-gradle-cache:/cache/gradle',
           '-v', 'tucavr-cargo-cache:/cache/cargo', '--entrypoint', '/bin/bash', 'tucavr-builder:latest',
           '-c', 'cd /project; bash ./gradlew :app:testDebugUnitTest --tests com.tucavr.sync.LiveRoutePolicyTest --tests com.tucavr.sync.SharedServerClientTest -PrustBuildMode=skip --offline --no-daemon']
result = subprocess.run(command, check=False)
print('TEST_SNAPSHOT', destination, 'EXIT', result.returncode, flush=True)
raise SystemExit(result.returncode)