import shutil
import hashlib
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import output_51_test as output


def format_blob(mask=0x60f):
    return (struct.pack('<IIHHIIHHHHI', 65, 1, 0xfffe, 6, 48000, 1152000, 24, 32, 22, 24, mask)
            + output.PCM_GUID)


class FakeSD:
    def __init__(self):
        self.started = False
        self.device = dict(name='Denon (NVIDIA)', hostapi=0, max_output_channels=6)

    def query_devices(self, index=None):
        return self.device if index is not None else [self.device]

    def query_hostapis(self, index):
        return {'name': 'Windows WASAPI'}

    def check_output_settings(self, **kwargs):
        pass

    def RawOutputStream(self, **kwargs):
        self.started = True
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def write(self, data):
        self.data = data


class OutputTests(unittest.TestCase):
    def test_long_tones_are_bounded_and_separated(self):
        data = output.make_test_pcm(long_tones=True)
        self.assertEqual(len(data), 9 * output.RATE * 24)
        samples = struct.iter_unpack('<6f', data)
        peak = max(abs(value) for frame in samples for value in frame)
        self.assertLessEqual(peak, 0.050001)
        gap_start = output.RATE * 24
        self.assertEqual(data[gap_start:gap_start + (output.RATE // 2) * 24], bytes((output.RATE // 2) * 24))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg missing')
    def test_long_tones_roundtrip_without_opening_output(self):
        pcm = output.make_test_pcm(long_tones=True)
        decoded = output.ac3_roundtrip(pcm, shutil.which('ffmpeg'))
        self.assertLessEqual(len(decoded), len(pcm) + 1536 * 24)
        self.assertGreaterEqual(len(decoded), len(pcm))

    def test_format_gate(self):
        self.assertEqual(output.parse_device_format(format_blob())['mask'], 0x60f)
        for blob in (b'', format_blob(0x3f), format_blob()[:-1]):
            with self.assertRaises(ValueError):
                output.parse_device_format(blob)

    def test_no_output_without_confirmation_or_matching_endpoint(self):
        sd = FakeSD()
        for confirm, name in ((False, 'Denon (NVIDIA)'), (True, 'Other')):
            with self.assertRaises(ValueError):
                output.play('id', 0, confirm, sd, 'ffmpeg', lookup=lambda _: (name, {}))
            self.assertFalse(sd.started)

    def test_ambiguous_name_rejected(self):
        sd = FakeSD()
        sd.query_devices = lambda index=None: sd.device if index is not None else [sd.device, sd.device]
        with self.assertRaises(ValueError):
            output.play('id', 0, True, sd, 'ffmpeg', lookup=lambda _: ('Denon (NVIDIA)', {}))
        self.assertFalse(sd.started)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg missing')
    def test_explicit_test_runs_into_mock_only(self):
        sd = FakeSD()
        result = output.play('id', 0, True, sd, shutil.which('ffmpeg'), lookup=lambda _: ('Denon (NVIDIA)', {'mask': 0x60f}))
        self.assertTrue(sd.started)
        self.assertEqual(result['mask'], 0x60f)
        self.assertGreater(len(sd.data), 0)
        self.assertLessEqual(len(sd.data), 2 * output.RATE * 24)

    def test_cli_without_confirmation_never_plays(self):
        with patch('sys.argv', ['output_51_test.py', '--endpoint', 'x', '--device-index', '0']):
            with self.assertRaises(SystemExit):
                output.main()

    def test_capture_failures_never_open_stream(self):
        sd = FakeSD()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'capture.ac3'
            source.write_bytes(b'not ac3')
            for sha in ('0' * 64, hashlib.sha256(b'not ac3').hexdigest(), 'invalid'):
                with self.assertRaises(ValueError):
                    output.play('id', 0, True, sd, 'ffmpeg', lookup=lambda _: ('Denon (NVIDIA)', {}),
                                capture=source, capture_sha256=sha)
                self.assertFalse(sd.started)
        with self.assertRaises(ValueError):
            output.play('id', -1, True, sd, 'ffmpeg')
        self.assertFalse(sd.started)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg missing')
    def test_saved_capture_decodes_to_mock_only(self):
        ffmpeg = shutil.which('ffmpeg')
        encoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000',
                                  '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3',
                                  '-f', 'ac3', 'pipe:1'], input=output.make_test_pcm(),
                                 capture_output=True, check=True, timeout=15).stdout
        sd = FakeSD()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'capture.ac3'
            source.write_bytes(encoded)
            output.play('id', 0, True, sd, ffmpeg, lookup=lambda _: ('Denon (NVIDIA)', {}),
                        capture=source, capture_sha256=hashlib.sha256(encoded).hexdigest())
        self.assertTrue(sd.started)
        self.assertTrue(sd.data)
        self.assertLessEqual(max(abs(x[0]) for x in struct.iter_unpack('<f', sd.data)), 0.100001)


if __name__ == '__main__':
    unittest.main()