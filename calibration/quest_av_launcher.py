"""Interactive USB Quest / PC audio experiment. Not a physical sync guarantee."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from server import create_server
from control import ControlError, request

ADB = Path(r'D:\Gaussian_Splatting\Tools\UnityAndroidToolchain\sdk\platform-tools\adb.exe')
MEDIA = ROOT / 'calibration' / 'generated' / 'sync_reference_peak_minus1db.mkv'
PACKAGE = 'com.syncplayer.quest'
OVERRIDE = f'/sdcard/Android/data/{PACKAGE}/files/server.txt'
PORT = 18771


def connected_devices(output):
    return [line.split()[0] for line in output.splitlines()[1:]
            if len(line.split()) >= 2 and line.split()[1] == 'device']


def run_adb(serial, *args, check=True):
    return subprocess.run([str(ADB), '-s', serial, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=check)


def play_once(port, duration=6):
    request(port, 'POST', '/control', {'position': 0.0, 'playing': True})
    print('Playback requested. Physical audio and headset output are not verified.')
    try:
        time.sleep(duration)
    finally:
        request(port, 'POST', '/control', {'position': 0.0, 'playing': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', help='ADB serial when several devices are connected')
    args = parser.parse_args()
    if not ADB.is_file() or not MEDIA.is_file() or not shutil.which('ffplay'):
        raise RuntimeError(f'Need adb at {ADB}, media at {MEDIA}, and ffplay on PATH')
    devices = connected_devices(subprocess.run([str(ADB), 'devices'], check=True,
                                               capture_output=True, text=True).stdout)
    serial = args.serial or (devices[0] if len(devices) == 1 else None)
    if serial not in devices:
        raise RuntimeError(f'Connect and authorize exactly one Quest, or pass --serial. Devices: {devices}')
    installed = run_adb(serial, 'shell', 'pm', 'path', PACKAGE)
    if b'package:' not in installed.stdout:
        raise RuntimeError('Quest app is not installed; install the existing marker APK first.')
    mappings = run_adb(serial, 'reverse', '--list').stdout.decode('utf-8', 'replace')
    if any(f'tcp:{PORT}' in line.split()[:-1] for line in mappings.splitlines()):
        raise RuntimeError(f'Device reverse port {PORT} is already in use; existing mapping preserved.')
    existing = run_adb(serial, 'shell', 'test', '-e', OVERRIDE, check=False)
    if existing.returncode not in (0, 1):
        raise RuntimeError('Could not determine whether the headset override exists.')
    previous = run_adb(serial, 'exec-out', 'cat', OVERRIDE).stdout if existing.returncode == 0 else None
    os.environ.setdefault('SYNCPLAYER_AUDIO_VOLUME', '100')
    os.environ.setdefault('SYNCPLAYER_AUDIO_DELAY_MS', '0')
    server = create_server('127.0.0.1', PORT, MEDIA, 'SBS', independent_audio_reference=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    reverse_created = False
    override_changed = False
    try:
        run_adb(serial, 'reverse', f'tcp:{PORT}', f'tcp:{PORT}')
        reverse_created = True
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / 'server.txt'
            local.write_text(f'http://127.0.0.1:{PORT}/', encoding='ascii')
            override_changed = True
            run_adb(serial, 'push', str(local), OVERRIDE)
        run_adb(serial, 'shell', 'am', 'force-stop', PACKAGE)
        run_adb(serial, 'shell', 'monkey', '-p', PACKAGE, '1')
        print(f'Headset {serial}: app launched. Keep it awake and point the camera through a lens.')
        print('WARNING: bright flashes and loud impulses. Start at low PC/AVR volume.')
        print('The 5-second clip is experimental; Quest MKV/PCM compatibility is unverified.')
        print('\n*** PLAYBACK HAS NOT STARTED YET ***')
        print('Wait for the headset to prepare; readiness is not automatically verified.')
        print('Start your camera, then click this window and PRESS ENTER to start video and PC audio.')
        print('After playback, press Enter or R then Enter to replay. Type Q then Enter to quit cleanly.')
        print('Do not close this window: closing it can leave the headset port mapping behind.\n')
        while True:
            choice = input('> ').strip().lower()
            if choice == 'q':
                break
            if choice not in ('', 'r'):
                print('Use Enter, R, or Q.')
                continue
            play_once(server.server_port)
            print('Finished. Enter/R to repeat, Q to quit.')
    finally:
        server.shutdown()
        server.server_close()
        if override_changed:
            if previous is None:
                result = run_adb(serial, 'shell', 'rm', '-f', OVERRIDE, check=False)
            else:
                with tempfile.TemporaryDirectory() as directory:
                    local = Path(directory) / 'server.txt'
                    local.write_bytes(previous)
                    result = run_adb(serial, 'push', str(local), OVERRIDE, check=False)
            if result.returncode:
                print('WARNING: Could not restore Quest server.txt; reconnect and restore it manually.', file=sys.stderr)
        if reverse_created:
            result = run_adb(serial, 'reverse', '--remove', f'tcp:{PORT}', check=False)
            if result.returncode:
                print(f'WARNING: Could not remove adb reverse tcp:{PORT}.', file=sys.stderr)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ControlError, subprocess.CalledProcessError) as exc:
        print(f'Quest A/V test: {exc}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nInterrupted.')
        sys.exit(130)