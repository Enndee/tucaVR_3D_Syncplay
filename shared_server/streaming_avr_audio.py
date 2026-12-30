"""Local FFmpeg -> Windows default 5.1 WASAPI audio player for Streaming mode.

In Streaming mode (`preload_required == False`), the Windows server already owns the
movie file on disk and decodes ANY supported audio codec (AC-3, E-AC-3, DTS, TrueHD,
AAC) directly to the Windows default 5.1 WASAPI output (e.g. DENON-AVR) with zero
headset upload bandwidth.

Key seek/sync optimizations:
  - Caches the resolved 6-channel WASAPI endpoint (re-resolved lazily on error or
    after 30 s idle) so seeks skip the ~172 ms sounddevice enumeration probe.
  - Keeps `sd.RawOutputStream` open across seeks/pauses in Streaming mode to avoid
    HDMI receiver re-lock blips and reopen delay.
  - Aligns sample #0 directly against the authoritative `(anchor_monotonic,
    base_position, delay_ms)` timeline when FFmpeg delivers its first PCM block:
      * late start  -> drops exact leading PCM frames from FFmpeg's pipe
      * early start -> pads exact leading silence frames
    so seek-to-AVR sync lands within a few milliseconds on every 4K file.
  - Anchors expected playback position after alignment and uses frame counting with
    a 0.85 s hysteresis threshold so normal playback never triggers spurious restarts.

Preloaded mode (`preload_required == True`, including Sound Sync Test and Auto
Calibrate) keeps using the verified ticketed Quest-to-server live PCM route; this
player stops immediately whenever `preload_required` is True or playback pauses.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time

from tool_paths import find_tool
from wasapi_live_endpoints import resolve_default_six_channel_wasapi_endpoint

LOG = logging.getLogger(__name__)
SAMPLE_RATE = 48_000
CHANNELS = 6
SAMPLE_WIDTH = 4  # float32
BYTES_PER_FRAME = CHANNELS * SAMPLE_WIDTH
BLOCK_FRAMES = 1024
BLOCK_BYTES = BLOCK_FRAMES * BYTES_PER_FRAME
ENDPOINT_TTL_SEC = 30.0
RESTART_THRESHOLD_SEC = 0.85
MAX_DROP_SEC = 2.0
MAX_PAD_SEC = 0.5
ALIGN_DEADBAND_SEC = 0.010


class StreamingAvrAudioPlayer:
    """Thread-safe, restartable FFmpeg -> WASAPI 5.1 output controller."""

    def __init__(self, saved_endpoint_id: str = ''):
        self._saved_endpoint_id = saved_endpoint_id
        self._lock = threading.Lock()
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._stream = None
        self._stream_device_index: int | None = None
        self._cached_endpoint: dict | None = None
        self._cached_endpoint_at = 0.0
        self._active_key: tuple[str, int] | None = None
        self._aligned = False
        self._stream_pos_origin = 0.0
        self._stream_wall_origin = 0.0
        self._frames_written = 0
        self._target_base_pos = 0.0
        self._target_anchor = 0.0
        self._delay_sec = 0.0
        self._estimated_startup_sec = 0.12
        self._playing = False
        self._closed = False
        self._ffmpeg = find_tool('ffmpeg') or 'ffmpeg'

    def _live_pos_locked(self, now: float) -> float:
        return max(0.0, self._target_base_pos + max(0.0, now - self._target_anchor))

    def _resolve_endpoint_cached(self, *, force: bool = False) -> tuple[dict | None, str]:
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._cached_endpoint is not None
                and (now - self._cached_endpoint_at) < ENDPOINT_TTL_SEC
            ):
                return self._cached_endpoint, 'cached'
        ep, reason = resolve_default_six_channel_wasapi_endpoint(
            saved_endpoint_id=self._saved_endpoint_id
        )
        if ep is not None:
            with self._lock:
                self._cached_endpoint = ep
                self._cached_endpoint_at = time.monotonic()
        return ep, reason

    def _close_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        self._stream_device_index = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def _ensure_stream_locked(self, endpoint: dict):
        dev_idx = int(endpoint['device_index'])
        if self._stream is not None and self._stream_device_index == dev_idx:
            return self._stream
        self._close_stream_locked()
        import sounddevice as sd

        stream = sd.RawOutputStream(
            device=dev_idx,
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype='float32',
            blocksize=BLOCK_FRAMES,
        )
        stream.start()
        self._stream = stream
        self._stream_device_index = dev_idx
        return stream

    def sync(
        self,
        *,
        path: str | None,
        stream_index: int | None,
        position: float,
        playing: bool,
        streaming_mode: bool,
        anchor_monotonic: float | None = None,
        base_position: float | None = None,
        delay_ms: int = 0,
    ) -> None:
        """Align the Denon 5.1 output with the authoritative server session state."""
        should_play = (
            not self._closed
            and streaming_mode
            and playing
            and path is not None
            and stream_index is not None
            and stream_index >= 0
        )
        key = (path, int(stream_index)) if should_play else None
        now = time.monotonic()
        eff_base = float(base_position if base_position is not None else position)
        eff_anchor = float(anchor_monotonic if anchor_monotonic is not None else now)
        eff_delay_sec = max(-0.5, min(0.5, float(delay_ms) / 1000.0))

        with self._lock:
            if not streaming_mode or self._closed:
                self._stop_worker_locked()
                self._close_stream_locked()
                return
            if not should_play:
                if self._playing or self._proc is not None:
                    self._stop_worker_locked()
                return
            assert key is not None
            target_now = max(0.0, eff_base + max(0.0, now - eff_anchor))
            # Always update the live timeline anchor so an in-flight worker aligns cleanly.
            self._delay_sec = eff_delay_sec
            if self._playing and self._active_key == key:
                if not self._aligned:
                    # Worker is still spawning FFmpeg for a recent seek; avoid restart churn
                    # unless the target jumped significantly again.
                    if abs(target_now - self._live_pos_locked(now)) <= RESTART_THRESHOLD_SEC:
                        self._target_base_pos = eff_base
                        self._target_anchor = eff_anchor
                        return
                else:
                    written_pos = self._stream_pos_origin + (self._frames_written / SAMPLE_RATE)
                    if abs(target_now - written_pos) <= RESTART_THRESHOLD_SEC:
                        self._target_base_pos = eff_base
                        self._target_anchor = eff_anchor
                        return

            self._stop_worker_locked()
            self._generation += 1
            gen = self._generation
            self._active_key = key
            self._target_base_pos = eff_base
            self._target_anchor = eff_anchor
            self._aligned = False
            self._frames_written = 0
            self._playing = True
            seek_pos = max(0.0, target_now - eff_delay_sec + self._estimated_startup_sec)
            t = threading.Thread(
                target=self._run_worker,
                args=(gen, key[0], key[1], seek_pos, now),
                name=f'streaming-avr-{gen}',
                daemon=True,
            )
            self._thread = t
            t.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_worker_locked()
            self._close_stream_locked()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop_worker_locked()
            self._close_stream_locked()

    def _stop_worker_locked(self) -> None:
        self._generation += 1
        self._playing = False
        self._aligned = False
        self._active_key = None
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass

    @staticmethod
    def _read_exact_drop(stdout, bytes_to_drop: int, check_alive) -> tuple[int, bytes]:
        """Read and discard up to `bytes_to_drop` bytes; return (dropped_bytes, leftover)."""
        dropped = 0
        rem = bytes_to_drop
        while rem > 0 and check_alive():
            want = min(rem, BLOCK_BYTES * 4)
            chunk = stdout.read(want)
            if not chunk:
                break
            dropped += len(chunk)
            rem -= len(chunk)
        leftover = bytearray()
        if dropped > bytes_to_drop:
            # Should not happen since want <= rem, but guard anyway.
            pass
        return dropped, bytes(leftover)

    def _run_worker(
        self, gen: int, path: str, stream_index: int, seek_pos: float, spawn_time: float
    ) -> None:
        proc: subprocess.Popen | None = None
        try:
            endpoint, reason = self._resolve_endpoint_cached()
            if endpoint is None:
                LOG.warning('StreamingAVR: no 5.1 WASAPI endpoint available (%s)', reason)
                return

            cmd = [
                self._ffmpeg,
                '-hide_banner',
                '-loglevel', 'error',
                '-ss', f'{seek_pos:.3f}',
                '-i', path,
                '-map', f'0:{stream_index}',
                '-vn',
                '-af', 'aformat=sample_fmts=flt:sample_rates=48000:channel_layouts=5.1(side)',
                '-ac', str(CHANNELS),
                '-ar', str(SAMPLE_RATE),
                '-f', 'f32le',
                'pipe:1',
            ]
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                bufsize=BLOCK_BYTES * 8,
                creationflags=creationflags,
            )
            with self._lock:
                if gen != self._generation or self._closed:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return
                self._proc = proc
                try:
                    stream = self._ensure_stream_locked(endpoint)
                except Exception:
                    # Endpoint index may have shifted; invalidate cache and retry once.
                    self._cached_endpoint = None
                    stream = None
            if stream is None:
                endpoint, reason = self._resolve_endpoint_cached(force=True)
                if endpoint is None:
                    LOG.warning('StreamingAVR: endpoint retry failed (%s)', reason)
                    return
                with self._lock:
                    if gen != self._generation or self._closed:
                        return
                    stream = self._ensure_stream_locked(endpoint)

            stdout = proc.stdout
            assert stdout is not None
            first_chunk = stdout.read(BLOCK_BYTES)
            if not first_chunk:
                return
            t_first = time.monotonic()
            first_pcm_sec = max(0.0, t_first - spawn_time)

            def alive() -> bool:
                with self._lock:
                    return gen == self._generation and not self._closed

            with self._lock:
                if gen != self._generation or self._closed:
                    return
                # Adaptive startup EMA (kept tight so seeks stay snappy).
                self._estimated_startup_sec = max(
                    0.0, min(0.45, 0.7 * self._estimated_startup_sec + 0.3 * first_pcm_sec)
                )
                desired_now = max(0.0, self._live_pos_locked(t_first) - self._delay_sec)
                lag_sec = desired_now - seek_pos

            pending = bytearray(first_chunk)
            dropped_frames = 0
            padded_frames = 0
            if lag_sec > ALIGN_DEADBAND_SEC:
                drop_frames = min(int(lag_sec * SAMPLE_RATE), int(MAX_DROP_SEC * SAMPLE_RATE))
                drop_bytes = drop_frames * BYTES_PER_FRAME
                if len(pending) >= drop_bytes:
                    del pending[:drop_bytes]
                    dropped_frames = drop_frames
                else:
                    already = len(pending)
                    pending.clear()
                    more, _ = self._read_exact_drop(stdout, drop_bytes - already, alive)
                    total_dropped = already + more
                    dropped_frames = total_dropped // BYTES_PER_FRAME
                    # Keep frame alignment clean.
                    rem_b = total_dropped % BYTES_PER_FRAME
                    if rem_b:
                        pad = BYTES_PER_FRAME - rem_b
                        tail = stdout.read(pad)
                        if tail and len(tail) == pad:
                            dropped_frames += 1
            elif lag_sec < -ALIGN_DEADBAND_SEC:
                pad_frames = min(int((-lag_sec) * SAMPLE_RATE), int(MAX_PAD_SEC * SAMPLE_RATE))
                if pad_frames > 0:
                    silence = bytes(pad_frames * BYTES_PER_FRAME)
                    with self._lock:
                        if gen != self._generation or self._closed:
                            return
                    stream.write(silence)
                    padded_frames = pad_frames

            with self._lock:
                if gen != self._generation or self._closed:
                    return
                # Post-alignment anchor tracks exact emitted frames.
                self._stream_pos_origin = desired_now + self._delay_sec
                self._stream_wall_origin = time.monotonic()
                self._frames_written = 0
                self._aligned = True

            LOG.info(
                'StreamingAVR aligned: file=%s pos=%.2fs first_pcm=%.0fms lag=%.0fms '
                'dropped=%.0fms padded=%.0fms delay_ms=%d',
                os.path.basename(path),
                seek_pos,
                first_pcm_sec * 1000.0,
                lag_sec * 1000.0,
                dropped_frames * 1000.0 / SAMPLE_RATE,
                padded_frames * 1000.0 / SAMPLE_RATE,
                round(self._delay_sec * 1000.0),
            )

            while True:
                full = (len(pending) // BYTES_PER_FRAME) * BYTES_PER_FRAME
                if full > 0:
                    with self._lock:
                        if gen != self._generation or self._closed:
                            break
                        stream.write(bytes(pending[:full]))
                        self._frames_written += full // BYTES_PER_FRAME
                    del pending[:full]
                chunk = stdout.read(BLOCK_BYTES)
                if not chunk:
                    break
                pending.extend(chunk)
        except Exception as exc:
            LOG.warning('StreamingAVR error: %s', exc)
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=0.3)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                if gen == self._generation:
                    self._playing = False
                    self._aligned = False
                    self._active_key = None
