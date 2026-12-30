import unittest

from quest_seek_exercise import exercise
from quest_silent_session_runner import TestError


class Client:
    def __init__(self):
        self.state = dict(audio_enabled=False, preload_required=True, preload_ready=True,
                          playing=False, revision=1, seek_barrier=None)
        self.requests = []

    def request(self, path, body=None):
        self.requests.append((path, body))
        if body is not None:
            if body['expected_revision'] != self.state['revision']:
                raise TestError('revision conflict')
            self.state.update({k: v for k, v in body.items() if k != 'expected_revision'})
            self.state['revision'] += 1
            if body.get('playing') is True and body.get('readiness_required') is True:
                result = dict(self.state, playing=False,
                              seek_barrier={'epoch': self.state['revision'],
                                            'target_seconds': self.state['position']})
                self.state['playing'] = True
                return result
        return dict(self.state)


class QuestSeekExerciseTests(unittest.TestCase):
    def test_repeated_seeks_return_paused_and_revision_fenced(self):
        client = Client()
        self.assertEqual(exercise(client, [10, 4, 90]), [10.0, 4.0, 90.0])
        self.assertFalse(client.state['playing'])
        bodies = [body for _, body in client.requests if body]
        self.assertTrue(all('expected_revision' in body for body in bodies))
        self.assertEqual([b['position'] for b in bodies if 'position' in b], [10.0, 4.0, 90.0])

    def test_refuses_audio_or_not_ready(self):
        for key, value in [('audio_enabled', True), ('preload_ready', False)]:
            client = Client()
            client.state[key] = value
            with self.assertRaises(TestError):
                exercise(client, [1])

    def test_does_not_start_if_position_update_did_not_apply(self):
        class WrongPosition(Client):
            def request(self, path, body=None):
                value = super().request(path, body)
                if body and 'position' in body:
                    value['position'] = 2.0
                return value
        client = WrongPosition()
        with self.assertRaisesRegex(TestError, 'position update'):
            exercise(client, [10])
        self.assertFalse(any(body and body.get('playing') is True for _, body in client.requests))

    def test_validates_positions(self):
        for positions in ([], [-1], [float('nan')], [True], list(range(9))):
            with self.assertRaises(ValueError):
                exercise(Client(), positions)

    def test_play_interval_is_bounded_and_used(self):
        delays = []
        self.assertEqual(exercise(Client(), [5], play_seconds=2, sleep=delays.append), [5.0])
        self.assertIn(2, delays)
        with self.assertRaises(ValueError):
            exercise(Client(), [5], play_seconds=6)

    def test_does_not_count_playing_without_a_seek_barrier(self):
        class NoBarrier(Client):
            def request(self, path, body=None):
                value = super().request(path, body)
                if body and body.get('playing') is True:
                    value['seek_barrier'] = None
                return value
        client = NoBarrier()
        with self.assertRaisesRegex(TestError, 'seek barrier'):
            exercise(client, [5])


if __name__ == '__main__':
    unittest.main()