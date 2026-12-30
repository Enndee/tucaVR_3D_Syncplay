"""Bounded, shell-free ffprobe invocation for audio stream metadata only."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import threading

from audio_streams import parse_audio_streams
from tool_paths import find_tool


class AudioProbeError(RuntimeError):
    """Probe could not safely produce a complete, validated stream list."""


class _BoundedReader:
    def __init__(self, pipe, limit):
        self.pipe = pipe
        self.limit = limit
        self.data = bytearray()
        self.overflow = False

    def read_all(self):
        while True:
            chunk = self.pipe.read(4096)
            if not chunk:
                return
            remaining = self.limit - len(self.data)
            if remaining > 0:
                self.data.extend(chunk[:remaining])
            if len(chunk) > remaining:
                self.overflow = True


def probe_audio_streams(media_path, *, executable='ffprobe', timeout=10.0,
                        max_output_bytes=1_048_576, process_factory=subprocess.Popen,
                        which=find_tool):
    """Probe one existing file without a shell, endpoint, or unbounded pipe capture.

    Readers continue draining after the cap is reached, preventing child pipe
    deadlock while retaining at most the configured bytes per output stream.
    Process creation and clock/output behavior can be faked in host tests.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
        raise AudioProbeError('invalid probe timeout')
    if type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 8_388_608:
        raise AudioProbeError('invalid probe output limit')
    if not isinstance(executable, str) or not executable or '\0' in executable:
        raise AudioProbeError('invalid probe executable')
    try:
        media = Path(media_path).resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        raise AudioProbeError('media unavailable') from exc
    if not media.is_file():
        raise AudioProbeError('media unavailable')
    binary = which(executable)
    if not binary:
        raise AudioProbeError('probe executable unavailable')
    command = [binary, '-v', 'error', '-show_entries',
               'stream=index,codec_type,codec_name,channels,channel_layout,sample_rate:stream_tags=language,title',
               '-of', 'json', str(media)]
    try:
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, shell=False)
        if os.name == 'nt' and process_factory is subprocess.Popen:
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        process = process_factory(command, **kwargs)
    except OSError as exc:
        raise AudioProbeError('probe launch failed') from exc

    stdout = _BoundedReader(process.stdout, max_output_bytes)
    stderr = _BoundedReader(process.stderr, min(max_output_bytes, 16_384))
    readers = [threading.Thread(target=reader.read_all, daemon=True)
               for reader in (stdout, stderr)]
    for reader in readers:
        reader.start()
    try:
        code = process.wait(timeout=float(timeout))
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join()
        process.stdout.close()
        process.stderr.close()
        raise AudioProbeError('probe timed out') from exc
    except Exception as exc:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join()
        process.stdout.close()
        process.stderr.close()
        raise AudioProbeError('probe process failed') from exc
    for reader in readers:
        reader.join()
    process.stdout.close()
    process.stderr.close()
    if stdout.overflow or stderr.overflow:
        raise AudioProbeError('probe output limit exceeded')
    if code != 0:
        raise AudioProbeError('probe rejected media')
    try:
        payload = json.loads(stdout.data.decode('utf-8'))
        return parse_audio_streams(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise AudioProbeError('invalid probe response') from exc