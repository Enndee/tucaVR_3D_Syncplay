import unittest
from unittest import mock
import tempfile
import threading
from pathlib import Path

from calibration import quest_av_launcher as launcher


class LauncherTests(unittest.TestCase):
    def test_connected_devices_excludes_unauthorized_and_offline(self):
        output = 'List of devices attached\nabc\tdevice\ndef\tunauthorized\nghi\toffline\n'
        self.assertEqual(launcher.connected_devices(output), ['abc'])

    def test_missing_device_fails_without_starting_server(self):
        with mock.patch.object(launcher.ADB.__class__, 'is_file', return_value=True), \
             mock.patch.object(launcher.shutil, 'which', return_value='ffplay'), \
             mock.patch.object(launcher.subprocess, 'run') as run, \
             mock.patch.object(launcher, 'create_server') as create, \
             mock.patch('sys.argv', ['launcher']):
            run.return_value.stdout = 'List of devices attached\n'
            with self.assertRaisesRegex(RuntimeError, 'Connect and authorize'):
                launcher.main()
            create.assert_not_called()

    def test_play_once_controls_real_http_server(self):
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / 'test.mkv'
            media.write_bytes(b'test')
            server = launcher.create_server('127.0.0.1', 0, media)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def check_playing(_duration):
                    state = launcher.request(server.server_port, 'GET', '/state')
                    self.assertTrue(state['playing'])

                with mock.patch.object(launcher.time, 'sleep', side_effect=check_playing):
                    launcher.play_once(server.server_port)
                state = launcher.request(server.server_port, 'GET', '/state')
                self.assertFalse(state['playing'])
                self.assertEqual(state['position'], 0.0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_play_once_stops_even_if_interrupted(self):
        with mock.patch.object(launcher, 'request') as request, \
             mock.patch.object(launcher.time, 'sleep', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                launcher.play_once(1234)
            self.assertEqual(request.call_args_list, [
                mock.call(1234, 'POST', '/control', {'position': 0.0, 'playing': True}),
                mock.call(1234, 'POST', '/control', {'position': 0.0, 'playing': False}),
            ])


if __name__ == '__main__':
    unittest.main()