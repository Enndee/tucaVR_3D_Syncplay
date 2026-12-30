from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from audio_process import play_isolated
from default_pcm_output import _default_device
from windows_endpoint import default_render_endpoint_id, portaudio_endpoint_id


def _check_helper_binding(path, index, position, cancel, progress):
    import sounddevice

    expected = default_render_endpoint_id()
    device, _ = _default_device(sounddevice)
    if not expected or portaudio_endpoint_id(sounddevice, device) != expected:
        raise RuntimeError('helper default endpoint mismatch')
    Path(path).touch()


@unittest.skipUnless(sys.platform == 'win32', 'Windows Core Audio required')
class WindowsEndpointTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('sounddevice'), 'sounddevice not installed')
    def test_supervised_helper_verifies_binding_without_opening_stream(self):
        if default_render_endpoint_id() is None:
            self.skipTest('Windows has no default playback endpoint')
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'verified'
            play_isolated(marker, 0, 0, threading.Event(), _run=_check_helper_binding)
            self.assertTrue(marker.is_file())

    @unittest.skipUnless(importlib.util.find_spec('sounddevice'), 'sounddevice not installed')
    def test_portaudio_default_index_matches_windows_without_opening_stream(self):
        import sounddevice

        expected = default_render_endpoint_id()
        if expected is None:
            self.skipTest('Windows has no default playback endpoint')
        index, _ = _default_device(sounddevice)
        self.assertTrue(portaudio_endpoint_id(sounddevice, index) == expected,
                        'PortAudio and Windows default endpoint IDs differ')

    def test_read_only_lookup_on_caller_and_worker_threads(self):
        identity = default_render_endpoint_id()
        with ThreadPoolExecutor(max_workers=2) as executor:
            queried = list(executor.map(lambda _: default_render_endpoint_id(), range(4)))
        if identity is None:
            self.skipTest('Windows has no default playback endpoint')
        self.assertIsInstance(identity, str)
        self.assertTrue(identity)
        self.assertEqual(queried, [identity] * 4)