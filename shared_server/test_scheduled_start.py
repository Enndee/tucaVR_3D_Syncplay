import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from server import State
from audio_streams import AudioStream


class ScheduledStartTest(unittest.TestCase):
    def test_stale_release_does_not_touch_equal_replacement_after_source_check(self):
        with tempfile.TemporaryDirectory() as folder:
            state = State([Path(folder)], b'x' * 32)
            self.addCleanup(state.close)
            source = (Path(folder) / 'fixture.wav', ())
            roster = frozenset(('a', 'b'))
            ticket = (state.revision, 100, roster, 'fixture', 0, source)
            replacement = tuple(list(ticket))
            self.assertEqual(ticket, replacement)
            self.assertIsNot(ticket, replacement)
            state._scheduled_start = ticket
            old_cancel, old_release = threading.Event(), threading.Event()
            new_cancel, new_release = threading.Event(), threading.Event()
            state._silent_helper = (old_cancel, old_release)

            def replace_during_lookup(media, selected_source):
                with state.lock:
                    state._cancel_scheduled_start()
                    state._scheduled_start = replacement
                    state._scheduled_acks.update(roster)
                    state._silent_helper = (new_cancel, new_release)
                return True

            try:
                with (patch('server.time.monotonic', return_value=100),
                      patch.object(state, '_silent_source_matches', side_effect=replace_during_lookup) as lookup,
                      patch.object(state, '_queue_audio') as queue_audio):
                    state._release_scheduled_start(ticket)
                    lookup.assert_called_once_with('fixture', source)
                    queue_audio.assert_not_called()
                self.assertIs(state._scheduled_start, replacement)
                self.assertEqual(state._scheduled_acks, roster)
                self.assertEqual(state.revision, ticket[0])
                self.assertFalse(state.playing)
                self.assertTrue(old_cancel.is_set())
                self.assertFalse(old_release.is_set())
                self.assertFalse(new_cancel.is_set())
                self.assertFalse(new_release.is_set())
            finally:
                state._silent_helper = None

    def test_failed_start_cancels_primed_helper_without_fallback(self):
        for source_error in (False, True):
            with self.subTest(source_error=source_error):
                self._assert_failed_start_cancels_helper(source_error)

    def _assert_failed_start_cancels_helper(self, source_error):
        with tempfile.TemporaryDirectory() as folder:
            state = State([Path(folder)], b'x' * 32)
            self.addCleanup(state.close)
            state.media_id = 'fixture'
            state.selected_audio_stream = 0
            source = (Path(folder) / 'fixture.wav', ())
            state._selected_audio_source = source
            roster = frozenset(('a', 'b'))
            state.tokens.update(roster)
            state.readiness_clients.update(dict.fromkeys(roster, 105))
            state.preload_clients.update({token: dict(mode='ready', expiry=105, sha256='fixture', size=1)
                                          for token in roster})
            ticket = (state.revision, 100, roster, 'fixture', 0, source)
            state._scheduled_start = ticket
            state._scheduled_acks.update(roster if source_error else ('a',))
            cancel, release = threading.Event(), threading.Event()
            state._silent_helper = (cancel, release)
            try:
                with (patch('server.time.monotonic', return_value=100),
                      patch.object(state, '_silent_source_matches', return_value=True,
                                   side_effect=RuntimeError('resolver unavailable') if source_error else None),
                      patch.object(state, '_queue_audio') as queue_audio):
                    state._release_scheduled_start(ticket)
                    queue_audio.assert_not_called()
                self.assertFalse(state.playing)
                self.assertEqual(state.barrier_error, 'scheduled_start_invalidated')
                self.assertIsNone(state._scheduled_start)
                self.assertTrue(cancel.is_set())
                self.assertFalse(release.is_set())
            finally:
                state._silent_helper = None

    def test_early_timer_callback_rearms_same_reservation_without_releasing(self):
        with tempfile.TemporaryDirectory() as folder:
            state = State([Path(folder)], b'x' * 32)
            self.addCleanup(state.close)
            state.position = 3
            state.media_id = 'fixture'
            state.selected_audio_stream = 0
            source = (Path(folder) / 'fixture.wav', ())
            state._selected_audio_source = source
            roster = frozenset(('a', 'b'))
            state.tokens.update(roster)
            state.readiness_clients.update(dict.fromkeys(roster, 105))
            state.preload_clients.update({token: dict(mode='ready', expiry=105, sha256='fixture', size=1)
                                          for token in roster})
            ticket = (state.revision, 100, roster, 'fixture', 0, source)
            state._scheduled_start = ticket
            state._scheduled_acks.update(roster)
            timers = []

            class FakeTimer:
                def __init__(self, interval, callback, args=()):
                    self.interval = interval
                    self.callback = callback
                    self.args = args
                    self.daemon = False
                    self.started = False
                    self.cancelled = False
                    timers.append(self)

                def start(self):
                    self.started = True

                def cancel(self):
                    self.cancelled = True

            with (patch('server.threading.Timer', FakeTimer),
                  patch('server.time.monotonic', return_value=99.5),
                  patch.object(state, '_silent_source_matches', return_value=True),
                  patch.object(state, '_queue_audio') as queue_audio):
                state._release_scheduled_start(ticket)
                self.assertEqual(len(timers), 1)
                self.assertEqual(timers[0].interval, 0.5)
                self.assertTrue(timers[0].started)
                self.assertIs(state._scheduled_start, ticket)
                self.assertFalse(timers[0].cancelled)
                self.assertEqual(state.revision, ticket[0])
                self.assertFalse(state.playing)
                self.assertEqual(state.position, 3)
                queue_audio.assert_not_called()

    def test_late_release_preserves_deadline_and_decoder_position(self):
        with tempfile.TemporaryDirectory() as folder:
            state = State([Path(folder)], b'x' * 32)
            self.addCleanup(state.close)
            state.position = 3
            state.media_id = 'fixture'
            state.selected_audio_stream = 0
            source = (Path(folder) / 'fixture.wav', ())
            state._selected_audio_source = source
            roster = frozenset(('a', 'b'))
            state.tokens.update(roster)
            state.readiness_clients.update(dict.fromkeys(roster, 105))
            state.preload_clients.update({token: dict(mode='ready', expiry=105, sha256='fixture', size=1)
                                          for token in roster})
            for now, acks, expected in ((100.125, roster, 3.125), (100.375, roster, None),
                                        (100, ('a',), None)):
                with self.subTest(now=now, acks=acks):
                    state.playing = False
                    state.position = 3
                    ticket = (state.revision, 100, roster, 'fixture', 0, source)
                    state._scheduled_start = ticket
                    state._scheduled_acks.update(acks)
                    positions = []
                    with (patch('server.time.monotonic', return_value=now),
                          patch.object(state, '_silent_source_matches', return_value=True),
                          patch.object(state, '_queue_audio', side_effect=lambda: positions.append(
                              state.position if state.playing else None))):
                        state._release_scheduled_start(ticket)
                        self.assertEqual(positions, [] if expected is None else [expected])
                        snapshot = state.snapshot()
                        self.assertEqual(snapshot['playing'], expected is not None)
                        self.assertEqual(snapshot['position'], 3 if expected is None else expected)

    def exercise(self, intervention):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'movie.wav'
            movie.write_bytes(b'fixture')
            started = threading.Event()
            stopped = threading.Event()
            helper_cancellations = []
            submitted_pcm = []
            fixture_pcm = b'\x01' * (24 * 16)
            preparing, resume_prepare, prepared = (threading.Event() for _ in range(3))

            class Sink:
                def play(self, intent):
                    started.set()

                def close(self):
                    stopped.set()

            def supervised(path, stream, position, cancel, *, silent_release, on_prepared, on_progress):
                self.assertEqual((path, stream, position), (movie, 0, 3))
                helper_cancellations.append(cancel)
                preparing.set()
                if not resume_prepare.wait(2) or intervention == 'prepare_failed':
                    raise RuntimeError('test decode failure')
                if intervention == 'resolver_failed_after_priming':
                    with patch.object(state.library, 'resolve', side_effect=RuntimeError('resolver unavailable')):
                        on_prepared()
                    self.assertTrue(cancel.is_set())
                    self.assertFalse(silent_release.is_set())
                else:
                    on_prepared()
                prepared.set()
                while not cancel.wait(.01):
                    if silent_release.is_set():
                        submitted_pcm.append(fixture_pcm)
                        on_progress()
                        started.set()
                        cancel.wait(3)
                        break
                stopped.set()

            with (patch('audio_process.isolated_worker_sink', return_value=Sink()),
                  patch('server.probe_audio_streams', return_value=[AudioStream(0, None, None, None, None, None, None)]),
                  patch('audio_process.play_isolated', side_effect=supervised) as supervisor):
                state = State([root], b'x' * 32)
                self.addCleanup(state.close)
                original = state._prepare_silent_start

                def prepare(*args):
                    try:
                        original(*args)
                    finally:
                        prepared.set()

                state._prepare_silent_start = prepare
                state._install_silent_pcm_probe(start_delay=.5)
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media, 'preload_required': True})
                self.assertIs(selected['silent_pcm_probe'], True)
                def join_extra():
                    state.tokens.add('c')
                    return state.preload('c', dict(mode='ready', media_id=media, epoch=selected['preload_epoch'],
                                                   size=7, sha256=hashlib.sha256(b'fixture').hexdigest()))

                state.audio_tracks(dict(media_id=media, media_generation=selected['media_generation'],
                                        expected_revision=selected['revision'], stream_index=0))
                state.tokens.update(('a', 'b'))
                for token in ('a', 'b'):
                    state.preload(token, dict(mode='ready', media_id=media, epoch=selected['preload_epoch'],
                                              size=7, sha256=hashlib.sha256(b'fixture').hexdigest()))
                    state.readiness(token, {'capability': 'seek_landing_v1'})
                pending = state.update({'playing': True, 'position': 3})
                ack = dict(capability='seek_landing_v1', **pending['seek_barrier'], landed_pts_seconds=3)
                self.assertIsNone(state.readiness('a', ack)['scheduled_start_in'])
                self.assertIsNone(state.readiness('b', ack)['scheduled_start_in'])
                self.assertTrue(preparing.wait(1))
                self.assertTrue(state.snapshot()['silent_start_preparing'])
                self.assertFalse(state.snapshot()['playing'])
                self.assertFalse(started.is_set())
                self.assertEqual(submitted_pcm, [])
                if intervention == 'pause_preparing':
                    self.assertFalse(state.update({'playing': False})['silent_start_preparing'])
                if intervention == 'replace_file':
                    movie.write_bytes(b'different fixture')
                if intervention == 'join_preparing':
                    self.assertFalse(join_extra()['silent_start_preparing'])
                    self.assertTrue(helper_cancellations[0].is_set())
                if intervention == 'expire_preparing':
                    with state.lock:
                        state.readiness_clients['b'] = 0
                        self.assertTrue(state._preload_ready())
                        state.preload_timer.cancel()
                        state._preload_tick(state.preload_epoch)
                        self.assertTrue(helper_cancellations[0].is_set())
                        self.assertFalse(state.snapshot()['silent_start_preparing'])
                        self.assertEqual(state.snapshot()['seek_barrier_error'], 'silent_readiness_lost')
                        state.readiness('b', {'capability': 'seek_landing_v1'})
                resume_prepare.set()
                self.assertTrue(prepared.wait(2))
                self.assertFalse(state.snapshot()['silent_start_preparing'])
                if intervention in ('pause_preparing', 'prepare_failed', 'replace_file', 'join_preparing',
                                     'resolver_failed_after_priming',
                                     'expire_preparing'):
                    result = state.snapshot()
                    self.assertIsNone(result['scheduled_start_in'])
                    self.assertFalse(result['playing'])
                    self.assertFalse(started.is_set())
                    self.assertEqual(submitted_pcm, [])
                    if intervention in ('prepare_failed', 'replace_file', 'resolver_failed_after_priming'):
                        self.assertEqual(result['seek_barrier_error'], 'silent_audio_prepare_failed')
                    self.assertTrue(state.close())
                    return
                with state.lock:
                    scheduled = state.snapshot()
                    timer = state._start_timer
                    self.assertGreater(scheduled['scheduled_start_in'], 0)
                    self.assertAlmostEqual(scheduled['scheduled_start_monotonic_seconds'] -
                                           scheduled['server_monotonic_seconds'], scheduled['scheduled_start_in'])
                    self.assertEqual(state.snapshot()['scheduled_start_monotonic_seconds'],
                                     scheduled['scheduled_start_monotonic_seconds'])
                    self.assertFalse(scheduled['playing'])
                    self.assertFalse(started.is_set())
                    armed = dict(capability='silent_start_v1', revision=scheduled['revision'], muted=True)
                    with self.assertRaisesRegex(RuntimeError, 'stale_silent_start'):
                        state.readiness('b', dict(armed, revision=scheduled['revision'] - 1))
                    with self.assertRaises(ValueError):
                        state.readiness('b', dict(armed, muted=False))
                    state.tokens.add('observer')
                    with self.assertRaisesRegex(RuntimeError, 'stale_silent_start'):
                        state.readiness('observer', armed)
                    state.readiness('a', armed)
                    state.readiness('a', armed)
                    if intervention not in ('missing_ack', 'ack_after_peer_expiry'):
                        state.readiness('b', armed)
                    self.assertFalse(started.is_set())
                    if intervention == 'pause':
                        state.update({'playing': False})
                    elif intervention == 'seek':
                        state.update({'position': 7})
                    elif intervention == 'lost':
                        state.readiness_clients['b'] = 0
                    elif intervention == 'replace_after_prepare':
                        movie.write_bytes(b'replaced after both acknowledgements')
                    elif intervention == 'join_reserved':
                        self.assertIsNone(join_extra()['scheduled_start_in'])
                        self.assertTrue(helper_cancellations[0].is_set())
                    elif intervention == 'expire_reserved':
                        state.readiness_clients['b'] = 0
                        self.assertTrue(state._preload_ready())
                        state.preload_timer.cancel()
                        state._preload_tick(state.preload_epoch)
                        self.assertTrue(helper_cancellations[0].is_set())
                        self.assertIsNone(state.snapshot()['scheduled_start_in'])
                        self.assertEqual(state.snapshot()['seek_barrier_error'], 'silent_readiness_lost')
                        state.readiness('b', {'capability': 'seek_landing_v1'})
                    elif intervention == 'ack_after_peer_expiry':
                        state.readiness_clients['a'] = 0
                        with self.assertRaisesRegex(RuntimeError, 'stale_silent_start'):
                            state.readiness('b', armed)
                        self.assertTrue(helper_cancellations[0].is_set())
                        self.assertIsNone(state.snapshot()['scheduled_start_in'])
                        self.assertEqual(state.snapshot()['seek_barrier_error'], 'silent_readiness_lost')
                    elif intervention in ('renew_expired_readiness', 'renew_expired_preload'):
                        if intervention == 'renew_expired_readiness':
                            state.readiness_clients['b'] = 0
                            renewed = state.readiness('b', {'capability': 'seek_landing_v1'})
                        else:
                            state.preload_clients['b']['expiry'] = 0
                            renewed = state.preload('b', dict(mode='ready', media_id=media,
                                epoch=selected['preload_epoch'], size=7, sha256=hashlib.sha256(b'fixture').hexdigest()))
                        self.assertTrue(renewed['preload_ready'])
                        self.assertIsNone(renewed['scheduled_start_in'])
                        self.assertTrue(helper_cancellations[0].is_set())
                    elif intervention == 'pause_during_release':
                        checking, finish = threading.Event(), threading.Event()
                        original_match = state._silent_source_matches

                        def gated_match(*args):
                            checking.set()
                            return finish.wait(2) and original_match(*args)

                        state._silent_source_matches = gated_match
                if intervention == 'pause_during_release':
                    try:
                        self.assertTrue(checking.wait(2))
                        self.assertTrue(state.lock.acquire(timeout=.5), 'release held the session lock during I/O')
                        try:
                            paused = state.update({'playing': False})
                        finally:
                            state.lock.release()
                    finally:
                        finish.set()
                timer.join(2)
                self.assertFalse(timer.is_alive())
                result = state.snapshot()
                self.assertIsNone(result['scheduled_start_in'])
                self.assertIsNone(result['scheduled_start_monotonic_seconds'])
                with self.assertRaisesRegex(RuntimeError, 'stale_silent_start'):
                    state.readiness('b', armed)
                if intervention in (None, 'lost_after_start'):
                    self.assertTrue(started.wait(1))
                    self.assertEqual(submitted_pcm, [fixture_pcm])
                    self.assertTrue(result['playing'])
                    self.assertEqual(supervisor.call_count, 1)
                    release = supervisor.call_args.kwargs['silent_release']
                    self.assertIn(release.skip_frames, range(12001))
                    self.assertAlmostEqual(state.position, 3 + release.skip_frames / 48000)
                    if intervention == 'lost_after_start':
                        with state.lock:
                            state.readiness_clients['b'] = 0
                            self.assertTrue(state._preload_ready())
                            state.preload_timer.cancel()
                            state._preload_tick(state.preload_epoch)
                            self.assertTrue(helper_cancellations[0].is_set())
                            self.assertFalse(state.snapshot()['playing'])
                            self.assertEqual(state.snapshot()['seek_barrier_error'], 'silent_readiness_lost')
                            self.assertFalse(state.readiness('b', {'capability': 'seek_landing_v1'})['playing'])
                        self.assertTrue(stopped.wait(1))
                else:
                    self.assertFalse(started.is_set())
                    self.assertEqual(submitted_pcm, [])
                    self.assertFalse(result['playing'])
                    if intervention == 'seek':
                        self.assertEqual(result['position'], 7)
                    elif intervention == 'pause_during_release':
                        self.assertEqual(result['revision'], paused['revision'])
                    elif intervention == 'lost':
                        # Release and the watchdog can observe the expired lease
                        # in either order. Both must invalidate the reservation.
                        self.assertIn(result['seek_barrier_error'],
                                      ('scheduled_start_invalidated', 'silent_readiness_lost'))
                    elif intervention in ('missing_ack', 'replace_after_prepare'):
                        self.assertEqual(result['seek_barrier_error'], 'scheduled_start_invalidated')
                self.assertTrue(state.close())

    def test_silent_start_and_invalidation(self):
        for intervention in (None, 'pause', 'seek', 'lost', 'missing_ack',
                             'pause_preparing', 'prepare_failed', 'resolver_failed_after_priming',
                             'replace_file', 'replace_after_prepare',
                             'pause_during_release', 'lost_after_start', 'join_preparing', 'join_reserved',
                             'expire_preparing', 'expire_reserved', 'renew_expired_readiness', 'renew_expired_preload',
                             'ack_after_peer_expiry'):
            with self.subTest(intervention=intervention):
                self.exercise(intervention)