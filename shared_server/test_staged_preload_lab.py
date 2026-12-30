import json
import socket
import struct
import tempfile
import unittest
from pathlib import Path

import quest_audio_receiver as wire
from server import State
from staged_preload_lab import StagedPreloadLab
from test_quest_audio_receiver import CFG, frame, pack


class StagedPreloadLabTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'movie.mp4').write_bytes(b'movie')
        self.route = StagedPreloadLab(enabled=True)
        self.state = State([root], b'x' * 32, preload_participants=1,
                           test_audio_route=self.route, test_only_audio_route=True)
        self.route.bind(self.state)
        self.state.tokens.add('source')
        item = self.state.library.browse(self.state.library.browse()[0]['id'])[0]['id']
        selected = self.state.update({'media_id': item, 'preload_required': True})
        identity = self.state.library.identity(item)
        self.state.preload('source', dict(mode='ready', media_id=item,
                           epoch=selected['preload_epoch'], size=identity['size'],
                           sha256=identity['sha256']))
        self.state.readiness('source', {'capability': 'seek_landing_v1'})
        self.media = item

    def tearDown(self):
        self.state.close()
        self.route.close()
        self.tmp.cleanup()

    def arm(self):
        return self.route.arm('source', self.media, self.state.revision, self.state.preload_epoch)

    def test_paused_arm_barrier_preserves_epoch_then_silent_capture(self):
        lease = self.arm()
        self.assertFalse(self.state.playing)
        start = self.route.authorize_start('source', lease['start_nonce'])
        self.assertEqual(self.route.lab.epoch, lease['epoch'])
        barrier = start['seek_barrier']
        self.assertTrue(barrier)
        self.state.readiness('source', dict(capability='seek_landing_v1', **barrier,
                                            landed_pts_seconds=0))
        self.assertTrue(self.state.playing)
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=2) as sock:
            sock.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(wire.record(sock)[0], 5)
            self.assertTrue(self.route.lab.receiver.wait_ready(lease['epoch'], 2))
            self.route.muted('source', lease['epoch'], lease['session'])
            self.route.commit('source', lease['epoch'], lease['session'])
            sock.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            self.assertTrue(self.route.lab.capture.written.wait(2))
            self.state.update({'position': 3})
            self.route.lab.control.wait_teardown(2)
            self.assertTrue(self.route.lab.capture.closed)
            with self.assertRaises(RuntimeError):
                self.route.commit('source', lease['epoch'], lease['session'])

    def test_unauthorized_and_session_change_revoke(self):
        lease = self.arm()
        with self.assertRaises(RuntimeError):
            self.route.authorize_start('source', 'wrong')
        with self.assertRaises(RuntimeError):
            self.route.authorize_start('source', lease['start_nonce'])
        self.assertFalse(self.state.playing)

    def test_join_revokes_armed_lease(self):
        self.state.allow_no_code = True
        lease = self.arm()
        self.assertIsNotNone(self.state.join())
        with self.assertRaises(RuntimeError):
            self.route.authorize_start('source', lease['start_nonce'])
        self.assertFalse(self.state.playing)


if __name__ == '__main__':
    unittest.main()