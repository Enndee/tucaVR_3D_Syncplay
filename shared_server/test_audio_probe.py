import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import wave
import shutil

from audio_probe import AudioProbeError, probe_audio_streams


class FakeProcess:
    def __init__(self, stdout, stderr=b'', code=0, timeout=False):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.code = code
        self.timeout = timeout
        self.killed = False
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired('fake-ffprobe', timeout)
        return self.code

    def kill(self):
        self.killed = True


class AudioProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.media = Path(self.temp.name) / 'movie.mkv'
        self.media.write_bytes(b'not opened by the fake probe')
        self.process = None
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def factory(self, stdout, stderr=b'', code=0, timeout=False):
        def create(command, **kwargs):
            self.calls.append((command, kwargs))
            self.process = FakeProcess(stdout, stderr, code, timeout)
            return self.process
        return create

    @staticmethod
    def payload():
        return json.dumps({'streams': [
            {'index': 0, 'codec_type': 'video'},
            {'index': 2, 'codec_type': 'audio', 'codec_name': 'ac3', 'channels': 6,
             'channel_layout': '5.1(side)', 'sample_rate': '48000',
             'tags': {'language': 'eng', 'title': 'Main'}}
        ]}).encode('utf-8')

    def test_builds_shell_free_restricted_command_and_returns_validated_stream(self):
        streams = probe_audio_streams(
            self.media, executable='ffprobe-test', which=lambda name: 'C:/tools/ffprobe.exe',
            process_factory=self.factory(self.payload()))
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].index, 2)
        command, kwargs = self.calls[0]
        self.assertEqual(command[0], 'C:/tools/ffprobe.exe')
        self.assertEqual(command[-1], str(self.media.resolve()))
        self.assertFalse(kwargs['shell'])
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.assertIn('stream=index,codec_type,codec_name,channels,channel_layout,sample_rate:stream_tags=language,title', command)

    def test_timeout_kills_child_and_returns_bounded_error(self):
        with self.assertRaisesRegex(AudioProbeError, 'timed out'):
            probe_audio_streams(self.media, which=lambda _: 'ffprobe',
                                process_factory=self.factory(self.payload(), timeout=True))
        self.assertTrue(self.process.killed)
        self.assertEqual(self.process.wait_calls, 2)

    def test_nonzero_exit_and_malformed_json_fail_closed(self):
        with self.assertRaisesRegex(AudioProbeError, 'rejected'):
            probe_audio_streams(self.media, which=lambda _: 'ffprobe',
                                process_factory=self.factory(b'{}', code=1))
        with self.assertRaisesRegex(AudioProbeError, 'invalid probe response'):
            probe_audio_streams(self.media, which=lambda _: 'ffprobe',
                                process_factory=self.factory(b'{bad json'))

    def test_output_limit_bounds_capture_and_drains_pipe(self):
        too_large = b' ' * 2048
        with self.assertRaisesRegex(AudioProbeError, 'output limit'):
            probe_audio_streams(self.media, max_output_bytes=1024, which=lambda _: 'ffprobe',
                                process_factory=self.factory(too_large))
        with self.assertRaisesRegex(AudioProbeError, 'output limit'):
            probe_audio_streams(self.media, max_output_bytes=1024, which=lambda _: 'ffprobe',
                                process_factory=self.factory(self.payload(), stderr=b'x' * 16385))

    def test_invalid_arguments_missing_media_or_executable_do_not_spawn(self):
        cases = (
            lambda: probe_audio_streams(self.media, timeout=0),
            lambda: probe_audio_streams(self.media, max_output_bytes=1),
            lambda: probe_audio_streams(self.media.with_name('missing.mkv')),
            lambda: probe_audio_streams(self.media, which=lambda _: None),
        )
        for invoke in cases:
            with self.subTest(invoke=invoke):
                with self.assertRaises(AudioProbeError):
                    invoke()
        self.assertEqual(self.calls, [])

    @unittest.skipUnless(shutil.which('ffprobe'), 'ffprobe is not installed')
    def test_real_ffprobe_reads_only_synthetic_wav_metadata(self):
        sample = Path(self.temp.name) / 'synthetic.wav'
        with wave.open(str(sample), 'wb') as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(8000)
            wav_file.writeframes(b'\0\0' * 800)
        streams = probe_audio_streams(sample)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].index, 0)
        self.assertEqual(streams[0].codec_name, 'pcm_s16le')
        self.assertEqual(streams[0].channels, 1)
        self.assertEqual(streams[0].sample_rate, 8000)


if __name__ == '__main__':
    unittest.main()