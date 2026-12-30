import tempfile
import unittest
from pathlib import Path

from server import State


class PreloadCountTest(unittest.TestCase):
    def test_validation(self):
        with tempfile.TemporaryDirectory() as root:
            for invalid in (0, 3, True, '1', None):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    State([root], b'k' * 32, preload_participants=invalid)

    def test_one_and_two_participant_gates_and_barrier(self):
        for count in (1, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as root:
                path = Path(root) / 'movie.mp4'
                path.write_bytes(b'movie')
                state = State([root], b'k' * 32, preload_participants=count)
                try:
                    item = state.library.browse(state.library.browse()[0]['id'])[0]['id']
                    state.tokens.update(('one', 'two'))
                    selected = state.update({'media_id': item, 'preload_required': True})
                    identity = state.library.identity(item)
                    ready = dict(mode='ready', media_id=item, epoch=selected['preload_epoch'],
                                 size=identity['size'], sha256=identity['sha256'])
                    state.preload('one', ready)
                    state.readiness('one', {'capability': 'seek_landing_v1'})
                    snapshot = state.snapshot()
                    self.assertEqual(snapshot['preload_participants_required'], count)
                    self.assertEqual(snapshot['preload_participants_enrolled'], 1)
                    self.assertEqual(snapshot['preload_ready'], count == 1)
                    if count == 2:
                        self.assertFalse(state.update({'playing': True})['playing'])
                        state.preload('two', ready)
                        state.readiness('two', {'capability': 'seek_landing_v1'})
                    barrier = state.update({'playing': True})['seek_barrier']
                    self.assertFalse(state.snapshot()['playing'])
                    ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
                    state.readiness('one', ack)
                    if count == 2:
                        self.assertFalse(state.snapshot()['playing'])
                        state.readiness('two', ack)
                    self.assertTrue(state.snapshot()['playing'])
                finally:
                    state.close()