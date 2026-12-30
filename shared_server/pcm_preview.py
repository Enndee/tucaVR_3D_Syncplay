"""Offline qualification of an explicit movie soundtrack; never opens audio."""
import math
import shutil
import subprocess


RATE = 48000
FRAME_BYTES = 4  # stereo signed 16-bit PCM


def decode_preview(path, stream_index, *, position=0.0, frames=RATE):
    """Decode at most one second for waveform tests, not a presentation clock."""
    if type(stream_index) is not int or stream_index < 0:
        raise ValueError('explicit audio stream index required')
    if type(position) not in (int, float) or not math.isfinite(position) or position < 0:
        raise ValueError('invalid position')
    if type(frames) is not int or not 1 <= frames <= RATE:
        raise ValueError('invalid preview length')
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        raise RuntimeError('decoder unavailable')
    seconds = f'{position:.6f}'
    # Map the absolute container index. Disable all non-audio outputs and
    # limit decoded samples after resampling. There is no device output.
    command = [ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
               '-ss', seconds, '-i', str(path), '-map', f'0:{stream_index}', '-vn', '-sn', '-dn',
               '-af', f'aresample={RATE},atrim=end_sample={frames}', '-ac', '2', '-ar', str(RATE),
               '-c:a', 'pcm_s16le', '-f', 's16le', 'pipe:1']
    try:
        data = subprocess.check_output(command, stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('preview decode failed') from exc
    if not data or len(data) % FRAME_BYTES or len(data) > frames * FRAME_BYTES:
        raise RuntimeError('invalid PCM preview')
    return data