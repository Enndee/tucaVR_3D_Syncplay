"""Short, silent, USB-reversed Windows-to-tucaVR smoke test."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import request
from server import create_server

ADB = Path(r'D:\Gaussian_Splatting\Tools\UnityAndroidToolchain\sdk\platform-tools\adb.exe')
SERIAL = '2G0YC5ZG4H09BQ'
MEDIA = Path(r'Y:\Filme\3D\4K\Ghost.in.the.Shell.3D.Chapter.1.mp4')
PORT = 18773


def adb(*args):
    return subprocess.run([str(ADB), '-s', SERIAL, *args], check=True, capture_output=True, text=True)


def main():
    if not ADB.is_file() or not MEDIA.is_file():
        raise RuntimeError('ADB or sample media is unavailable')
    if f'tcp:{PORT}' in adb('reverse', '--list').stdout:
        raise RuntimeError('Reverse port already in use')
    os.environ['SDL_AUDIODRIVER'] = 'dummy'
    os.environ['SYNCPLAYER_AUDIO_DELAY_MS'] = '0'
    server = create_server('127.0.0.1', PORT, MEDIA, independent_audio_reference=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    mapped = False
    try:
        adb('reverse', f'tcp:{PORT}', f'tcp:{PORT}')
        mapped = True
        adb('shell', 'am', 'force-stop', 'com.tucavr')
        marker = time.strftime('%m-%d %H:%M:%S.000')
        print(adb('shell', 'am', 'start', '-n', 'com.tucavr/.VRActivity',
                  '--es', 'sync_url', f'http://127.0.0.1:{PORT}',
                  '--ez', 'sync_autoplay', 'true', '--ez', 'sync_mute', 'true').stdout, flush=True)
        time.sleep(8)
        request(PORT, 'POST', '/control', {'position': 120, 'playing': True})
        print('SERVER PLAY requested; waiting for decoder and sync', flush=True)
        time.sleep(12)
        print('SERVER STATE', request(PORT, 'GET', '/state'), flush=True)
        request(PORT, 'POST', '/control', {'position': 0, 'playing': False})
        time.sleep(2)
        print('--- FRESH DEVICE LOG ---', flush=True)
        result = adb('logcat', '-d', '-T', marker, '-v', 'time')
        lines = [line for line in result.stdout.splitlines() if any(
            word.lower() in line.lower() for word in ('TucaSync', 'tucavr', 'demux', 'decode', 'playback', 'MediaCodec', 'FATAL EXCEPTION'))]
        print('\n'.join(lines[-100:]), flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        if mapped:
            adb('reverse', '--remove', f'tcp:{PORT}')


if __name__ == '__main__':
    main()