import json
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import quest_audio_receiver as wire
from server import State
from session_audio_lab import SessionAudioLab, run_shared_lab
from test_quest_audio_receiver import CFG, frame, pack


class SessionAudioLabTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'movie.mp4').write_bytes(b'test')
        self.route = SessionAudioLab('headset', 'session', enabled=True)
        self.state = State([root], b'x' * 32, test_audio_route=self.route,
                           test_only_audio_route=True)
        root_id = self.state.library.browse()[0]['id']
        self.media = self.state.library.browse(root_id)[0]['id']
        self.state.update({'media_id': self.media, 'playing': True})

    def tearDown(self):
        self.state.close()
        self.route.close()
        self.tmp.cleanup()

    def test_opt_in_and_binding(self):
        with self.assertRaises(ValueError):
            SessionAudioLab('headset', 'session')
        with self.assertRaises(RuntimeError):
            self.route.start()
        with self.assertRaises(RuntimeError):
            self.route.bind(self.state, 'wrong')
        self.route.bind(self.state, self.media)
        self.state.update({'position': 2})
        with self.assertRaises(RuntimeError):
            self.route.start()

    def test_loopback_capture_then_seek_revokes_and_fences(self):
        self.route.bind(self.state, self.media)
        epoch, token, port = self.route.start()
        with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
            client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(wire.record(client), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.route.lab.receiver.wait_ready(epoch, 2))
            self.assertEqual(self.route.capture.summary()['packets'], 0)
            self.route.acknowledge_muted(epoch, 'headset', 'session')  # simulated ACK
            self.route.commit()
            client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            self.assertTrue(self.route.capture.written.wait(2))
            self.state.update({'position': 4})
            self.assertTrue(self.route.capture.summary()['closed'])
            self.assertEqual(self.route.control.snapshot()['owner'], 'none')
            with self.assertRaises(RuntimeError):
                self.route.commit(timeout=0)

    def test_runner_bound_to_selected_session(self):
        client = Mock(source='wrong', session='session')
        with self.assertRaises(ValueError):
            run_shared_lab(self.route, self.state, self.media, adb='adb', serial='device', client=client)
        client.source = 'headset'
        with patch('session_audio_lab.run_lab', return_value={'packets': 1}) as run:
            result = run_shared_lab(self.route, self.state, self.media, adb='adb', serial='device', client=client)
        self.assertEqual(result['packets'], 1)
        self.assertIs(run.call_args.kwargs['lab_factory']('headset', 'session'), self.route)
        with self.assertRaises(ValueError):
            run.call_args.kwargs['lab_factory']('other', 'session')


if __name__ == '__main__':
    unittest.main()