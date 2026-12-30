"""Experimental USB-reversed tucaVR and Windows audio launcher."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import ControlError, request
from server import create_server

ADB = Path(r'D:\Gaussian_Splatting\Tools\UnityAndroidToolchain\sdk\platform-tools\adb.exe')
DEFAULT_MEDIA = Path(r'E:\Ghost.in.the.Shell.3D.Chapter.1.mp4')
PORT = 18773


def adb(serial, *args):
    return subprocess.run([str(ADB), '-s', serial, *args], check=True, capture_output=True, text=True)


def parse_seek(value):
    parts = value.strip().split(':')
    if not 1 <= len(parts) <= 3 or any(not p.isdigit() for p in parts):
        raise ValueError('Use seconds, MM:SS, or HH:MM:SS')
    numbers = [int(p) for p in parts]
    if any(n >= 60 for n in numbers[1:]):
        raise ValueError('Minutes and seconds after a colon must be below 60')
    result = 0
    for number in numbers:
        result = result * 60 + number
    if result >= 1e9:
        raise ValueError('Seek position is too large')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('media', nargs='?', type=Path, default=DEFAULT_MEDIA)
    parser.add_argument('--serial')
    parser.add_argument('--layout', choices=['SBS', 'HOU'], default='SBS',
                        help='Server metadata and manual headset layout reminder (default: SBS)')
    args = parser.parse_args()
    if not ADB.is_file() or not args.media.is_file() or not shutil.which('ffplay'):
        raise RuntimeError('ADB, the media file, or ffplay is unavailable')
    output = subprocess.run([str(ADB), 'devices'], check=True, capture_output=True, text=True).stdout
    devices = [line.split()[0] for line in output.splitlines()[1:]
               if len(line.split()) >= 2 and line.split()[1] == 'device']
    serial = args.serial or (devices[0] if len(devices) == 1 else None)
    if serial not in devices:
        raise RuntimeError(f'Connect one authorized Quest or pass --serial. Devices: {devices}')
    if f'tcp:{PORT}' in adb(serial, 'reverse', '--list').stdout:
        raise RuntimeError(f'Quest reverse tcp:{PORT} already exists; not replacing it')
    os.environ.pop('SDL_AUDIODRIVER', None)
    os.environ.setdefault('SYNCPLAYER_AUDIO_VOLUME', '20')
    os.environ.setdefault('SYNCPLAYER_AUDIO_DELAY_MS', '0')
    server = create_server('127.0.0.1', PORT, args.media, layout=args.layout, independent_audio_reference=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    mapped = False
    try:
        adb(serial, 'reverse', f'tcp:{PORT}', f'tcp:{PORT}')
        mapped = True
        adb(serial, 'shell', 'am', 'force-stop', 'com.tucavr')
        adb(serial, 'shell', 'am', 'start', '-n', 'com.tucavr/.VRActivity',
            '--es', 'sync_url', f'http://127.0.0.1:{PORT}',
            '--ez', 'sync_autoplay', 'true', '--ez', 'sync_mute', 'true')
        print('tucaVR launched. Keep Quest awake and wait for video loading.')
        print(f'Media: {args.media}')
        print(f'Choose {args.layout} manually in tucaVR: server layout does not set the headset display mode.')
        if args.layout == 'HOU':
            print('For half-over-under select OU Half (HOU) in tucaVR.')
        print('PC audio uses the Windows default output. Begin at a low, safe volume.')
        print('IMPORTANT: use THIS WINDOW to control playback; Quest play/pause is overridden by the server.')
        print('Enter=play from start; R=resume; P=pause; S 01:30=seek; Q=quit.')
        while True:
            choice = input('> ').strip().lower()
            if choice == 'q':
                break
            if choice.startswith('s '):
                try:
                    position = parse_seek(choice[2:])
                except ValueError as exc:
                    print(f'Invalid seek: {exc}')
                    continue
                state = request(PORT, 'GET', '/state')
                request(PORT, 'POST', '/control', {'position': position, 'playing': state['requested_playing']})
                print(f'Seek requested to {position} seconds; PC audio restarts.')
                continue
            if choice == 'p':
                state = request(PORT, 'GET', '/state')
                request(PORT, 'POST', '/control', {'position': state['position'], 'playing': False})
                print('Pause requested.')
            elif choice in ('', 'r'):
                state = request(PORT, 'GET', '/state') if choice == 'r' else None
                position = state['position'] if state is not None else 0
                request(PORT, 'POST', '/control', {'position': position, 'playing': True})
                print('Play requested; actual audio and headset output require confirmation.')
            else:
                print('Use Enter, R, P, S 01:30, or Q.')
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        if mapped:
            try:
                adb(serial, 'reverse', '--remove', f'tcp:{PORT}')
            except subprocess.CalledProcessError:
                print(f'WARNING: remove stale adb reverse tcp:{PORT} after reconnecting.', file=sys.stderr)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ControlError, subprocess.CalledProcessError) as exc:
        print(f'tucaVR launcher: {exc}', file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print('\nStopped.')