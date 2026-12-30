"""Bounded FFmpeg-to-consumer PCM transport. Does not open an audio device."""
import math
import queue
import shutil
import subprocess
import threading
import time

from pcm_preview import FRAME_BYTES, RATE


class PCMStreamError(RuntimeError):
    pass


class PCMTeardownError(PCMStreamError):
    """The decoder or its pipe reader could not be confirmed stopped."""


def stream_pcm(path, stream_index, position, cancel, consume, *, idle_timeout=5.0,
               release=None, prepared=None, release_timeout=6.0, release_skip=None):
    """Deliver stereo s16le blocks; return frames delivered (also on cancellation).

    The consumer must return promptly and respect cancel itself. This function
    owns and reaps its decoder; delivered frames are not presentation timestamps.
    With a release event, retain the first block and signal prepared without
    delivering PCM. The existing bounded queue backpressures the decoder.
    """
    if type(stream_index) is not int or stream_index < 0:
        raise ValueError('explicit audio stream index required')
    if type(position) not in (int, float) or not math.isfinite(position) or position < 0:
        raise ValueError('invalid position')
    if not 0 < idle_timeout <= 60:
        raise ValueError('invalid idle timeout')
    if not 0 < release_timeout <= 60 or (prepared is not None and release is None):
        raise ValueError('invalid PCM release gate')
    if cancel.is_set():
        return 0
    executable = shutil.which('ffmpeg')
    if not executable:
        raise PCMStreamError('decoder unavailable')
    command = [executable, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
               '-ss', f'{position:.6f}', '-i', str(path), '-map', f'0:{stream_index}',
               '-vn', '-sn', '-dn', '-ac', '2', '-ar', str(RATE), '-c:a', 'pcm_s16le',
               '-f', 's16le', 'pipe:1']
    blocks = queue.Queue(maxsize=4)
    stopping = threading.Event()
    failed = object()

    def read():
        while not stopping.is_set():
            try:
                value = process.stdout.read(4096)
            except OSError:
                value = failed
            while not stopping.is_set():
                try:
                    blocks.put(value, timeout=.05)
                    break
                except queue.Full:
                    pass
            if not value or value is failed:
                return

    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise PCMStreamError('decoder launch failed') from exc
    reader = threading.Thread(target=read, name='movie-pcm-reader', daemon=True)
    total = 0
    waiting_release = release is not None
    skip_frames = 0
    try:
        reader.start()
        deadline = time.monotonic() + idle_timeout
        while not cancel.is_set():
            try:
                block = blocks.get(timeout=.05)
            except queue.Empty:
                if time.monotonic() >= deadline:
                    raise PCMStreamError('decoder stalled')
                continue
            if cancel.is_set():
                break
            if block is failed or len(block) % FRAME_BYTES:
                raise PCMStreamError('invalid PCM output')
            if not block:
                try:
                    if process.wait(timeout=1) or not total:
                        raise PCMStreamError('decoder failed or returned no audio')
                except subprocess.TimeoutExpired as exc:
                    raise PCMStreamError('decoder exit timed out') from exc
                break
            if waiting_release:
                release_deadline = time.monotonic() + release_timeout
                if prepared is not None:
                    prepared.set()
                while not cancel.is_set() and not release.is_set():
                    remaining = release_deadline - time.monotonic()
                    if remaining <= 0:
                        raise PCMStreamError('PCM release timed out')
                    release.wait(min(.025, remaining))
                if cancel.is_set():
                    break
                waiting_release = False
                skip_frames = release_skip() if release_skip is not None else 0
                if type(skip_frames) is not int or not 0 <= skip_frames <= RATE // 4:
                    raise PCMStreamError('invalid PCM release offset')
            if skip_frames:
                dropped = min(skip_frames, len(block) // FRAME_BYTES)
                skip_frames -= dropped
                block = block[dropped * FRAME_BYTES:]
                if not block:
                    deadline = time.monotonic() + idle_timeout
                    continue
            consume(block)
            total += len(block) // FRAME_BYTES
            deadline = time.monotonic() + idle_timeout
        return total
    finally:
        stopping.set()
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PCMTeardownError('decoder teardown unresolved') from exc
        if reader.ident is not None:
            reader.join(1)
        if reader.is_alive():
            raise PCMTeardownError('decoder pipe teardown unresolved')
        process.stdout.close()