import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
import wave
from unittest.mock import patch

from server import AudioUnavailable, State
from audio_adapter import plan_session_audio_transition


class FakeAudio:
    def __init__(self, changed, started, factory_error=None):
        self.intents = []
        self.calls = []
        self.running = False
        self.closed = False
        self.changed = changed
        self.started = started
        self.factory_error = factory_error

    def play(self, intent):
        if self.factory_error is not None:
            error, self.factory_error = self.factory_error, None
            raise error
        self.intents.append(intent)
        self.calls.append((intent.position, True))
        self.changed()
        self.started()
        self.running = True

    def report_exit(self, state, error='audio_process_stopped'):
        return state._report_audio_exit(self.intents[-1], error)

    def close(self):
        if self.running and self.intents:
            self.calls.append((self.intents[-1].position, False))
        self.running = False
        self.closed = True
        self.changed()


class AudioSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / 'sound.wav'
        with wave.open(str(self.path), 'wb') as wav:
            wav.setparams((1, 2, 16000, 16000 * 8, 'NONE', 'not compressed'))
            wav.writeframes(b'\0\0' * 16000 * 8)
        self.instances = []
        self.audio_changed = threading.Event()
        self.play_started = threading.Event()
        self.factory_error = None
        def factory():
            instance = FakeAudio(self.audio_changed.set, self.play_started.set,
                                 self.factory_error)
            self.factory_error = None
            self.instances.append(instance)
            return instance
        self.state = State([self.root], b'k' * 32, enable_audio=True, factory=factory,
                           _test_only_audio_backend=True)
        for instance in self.instances:
            instance._state = self.state
        root = self.state.library.browse()[0]['id']
        self.item = self.state.library.browse(root)[0]['id']

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def wait_for_audio(self, predicate, message='worker audio state did not arrive'):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if predicate():
                return
            self.audio_changed.wait(.01)
            self.audio_changed.clear()
        self.fail(message)

    def test_transition_planner_matches_state_update_readiness_and_preload(self):
        def plan(update):
            current = self.state.snapshot()
            now = time.monotonic()
            fresh = {token for token, expiry in self.state.readiness_clients.items()
                     if expiry > now and token in self.state.tokens}
            preload = set(self.state.preload_clients)
            return plan_session_audio_transition(
                'planner-parity', current, update,
                next_revision=current['revision'] + 1, route_lease=1,
                audio_enabled=self.state.audio_enabled,
                preload_ready=self.state._preload_ready(),
                fresh_seek_participants=fresh,
                preload_participants=preload)

        def assert_matches(update):
            before = self.state.snapshot()
            planned = plan(update)
            actual = self.state.update(update)
            self.assertEqual(actual['media_id'], planned.media_id)
            self.assertEqual(actual['position'], planned.position_seconds)
            self.assertEqual(actual['playing'], planned.playing)
            self.assertEqual(actual['revision'], planned.revision)
            self.assertEqual(planned.requested_playing,
                             update.get('playing', False if planned.media_id != before['media_id']
                                        else before['playing']))
            requested_playing = planned.requested_playing
            self.assertEqual(planned.blocked, bool(requested_playing and not actual['playing']
                                                   and actual['seek_barrier'] is None))
            self.assertEqual(planned.defer, actual['seek_barrier'] is not None)
            if planned.defer:
                self.assertEqual(set(self.state.seek_barrier['required']),
                                 set(planned.barrier_required))
            self.assertEqual(planned.command.intent,
                             'play' if planned.playing else
                             'stop' if planned.media_id is None else 'pause')
            return actual

        self.state.tokens.add('one')
        blocked = assert_matches({'readiness_required': True,
                                  'media_id': self.item, 'playing': True})
        self.assertEqual(blocked['seek_barrier_error'],
                         'seek_readiness_no_participants')

        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        deferred = assert_matches({'playing': True})
        self.assertIsNotNone(deferred['seek_barrier'])

        # Pause supersedes the barrier; enabling preload creates a fresh empty
        # preload generation and cannot start playback from the previous roster.
        assert_matches({'playing': False})
        preload_blocked = assert_matches({'preload_required': True,
                                          'playing': True})
        self.assertFalse(preload_blocked['playing'])
        self.assertEqual(preload_blocked['preload_error'], 'preload_not_ready')

        # Expired and disconnected readiness leases are excluded from the
        # fresh-seek roster and must continue to fail closed.
        self.state.readiness_clients['one'] = time.monotonic() - 1
        expired = assert_matches({'preload_required': False,
                                  'readiness_required': True, 'playing': True})
        self.assertFalse(expired['playing'])
        self.state.readiness_clients['one'] = time.monotonic() + 60
        self.state.tokens.remove('one')
        disconnected = assert_matches({'playing': True})
        self.assertFalse(disconnected['playing'])

        # With the readiness policy disabled, a paused seek preserves its
        # target and clear-media produces stop rather than pause/play.
        seeked = assert_matches({'readiness_required': False,
                                 'position': 4.25, 'playing': False})
        self.assertEqual(seeked['position'], 4.25)
        cleared = assert_matches({'media_id': None})
        self.assertIsNone(cleared['media_id'])
        self.assertEqual(plan_session_audio_transition(
            'planner-clear', dict(revision=cleared['revision'] - 1,
                                  media_id=self.item, position=4.25, playing=False,
                                  readiness_required=False, preload_required=False),
            {'media_id': None}, next_revision=cleared['revision'], route_lease=2
        ).command.intent, 'stop')

    def test_transition_planner_matches_preload_ready_and_expired_roster(self):
        self.state.tokens.update({'one', 'two'})
        selected = self.state.update({'media_id': self.item,
                                      'preload_required': True})
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item,
                     epoch=selected['preload_epoch'],
                     size=identity['size'], sha256=identity['sha256'])
        self.state.preload('one', ready)
        self.state.preload('two', ready)
        for token in ('one', 'two'):
            self.state.readiness(token, {'capability': 'seek_landing_v1'})

        def compare_play():
            current = self.state.snapshot()
            now = time.monotonic()
            fresh = {token for token, expiry in self.state.readiness_clients.items()
                     if expiry > now and token in self.state.tokens}
            planned = plan_session_audio_transition(
                'planner-preload', current, {'playing': True},
                next_revision=current['revision'] + 1, route_lease=1,
                audio_enabled=self.state.audio_enabled,
                preload_ready=self.state._preload_ready(),
                fresh_seek_participants=fresh,
                preload_participants=set(self.state.preload_clients))
            actual = self.state.update({'playing': True})
            self.assertEqual(actual['playing'], planned.playing)
            self.assertEqual(actual['revision'], planned.revision)
            self.assertEqual(actual['seek_barrier'] is not None, planned.defer)
            self.assertEqual(planned.blocked,
                             not actual['playing'] and actual['seek_barrier'] is None)
            if planned.defer:
                self.assertEqual(set(self.state.seek_barrier['required']),
                                 set(planned.barrier_required))
            return actual

        deferred = compare_play()
        self.assertIsNotNone(deferred['seek_barrier'])

        self.state.preload_clients['one']['expiry'] = time.monotonic() - 1
        expired = compare_play()
        self.assertFalse(expired['playing'])
        self.assertIsNone(expired['seek_barrier'])
        self.assertEqual(expired['preload_error'], 'preload_not_ready')

    def test_readiness_watchdog_pauses_active_opted_in_session(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state._sync_readiness_watchdog()
        self.assertTrue(self.state.snapshot()['playing'])
        self.assertIsNotNone(self.state.readiness_timer)
        with self.state.lock:
            self.state.readiness_clients['one'] = time.monotonic() - 1
        self.state._readiness_tick()
        paused = self.state.snapshot()
        self.assertFalse(paused['playing'])
        self.assertEqual(paused['seek_barrier_error'], 'seek_readiness_timeout')
        self.assertIsNone(self.state.readiness_timer)

    def test_late_readiness_renewal_cannot_revive_expired_playback_lease(self):
        self.state.tokens.add('one')
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state.readiness_clients['one'] = time.monotonic() - 1
            self.state._sync_readiness_watchdog()
        with self.assertRaisesRegex(RuntimeError, 'readiness_lease_expired'):
            self.state.readiness('one', {'capability': 'seek_landing_v1'})
        paused = self.state.snapshot()
        self.assertFalse(paused['playing'])
        self.assertEqual(paused['seek_barrier_error'], 'seek_readiness_timeout')
        self.assertLessEqual(self.state.readiness_clients['one'], time.monotonic())

    def test_superseded_readiness_timer_callback_cannot_affect_renewed_lease(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state._sync_readiness_watchdog()
            stale_generation = self.state._readiness_watchdog_generation
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        self.assertGreater(self.state._readiness_watchdog_generation, stale_generation)
        self.state._readiness_tick(stale_generation)
        self.assertTrue(self.state.snapshot()['playing'])
        self.assertIsNotNone(self.state.readiness_timer)

    def test_control_only_token_is_not_a_readiness_participant(self):
        self.state.tokens.add('participant')
        self.state.readiness('participant', {'capability': 'seek_landing_v1'})
        control = self.state.join_local_control()
        self.assertIsNotNone(control)
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state._sync_readiness_watchdog()
        self.state._readiness_tick(self.state._readiness_watchdog_generation)
        self.assertTrue(self.state.snapshot()['playing'])
        self.assertIsNotNone(self.state.readiness_timer)

    def test_disabling_readiness_cancels_watchdog_without_pausing_legacy_playback(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state._sync_readiness_watchdog()
            stale_generation = self.state._readiness_watchdog_generation
        updated = self.state.update({'readiness_required': False})
        self.assertTrue(updated['playing'])
        self.assertFalse(updated['readiness_required'])
        self.assertIsNone(self.state.readiness_timer)
        self.state.readiness_clients['one'] = time.monotonic() - 1
        self.state._readiness_tick(stale_generation)
        self.assertTrue(self.state.snapshot()['playing'])

    def test_pause_and_close_cancel_armed_readiness_watchdog(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        with self.state.lock:
            self.state.media_id = self.item
            self.state.readiness_required = True
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state.revision += 1
            self.state._sync_readiness_watchdog()
            pause_generation = self.state._readiness_watchdog_generation
        self.state.update({'playing': False})
        self.assertIsNone(self.state.readiness_timer)
        self.state._readiness_tick(pause_generation)
        self.assertFalse(self.state.snapshot()['playing'])

        with self.state.lock:
            # Model the post-acknowledgement active state; an ordinary Play
            # request would correctly be held at a new readiness barrier.
            self.state.playing = True
            self.state.anchor = time.monotonic()
            self.state._sync_readiness_watchdog()
            close_generation = self.state._readiness_watchdog_generation
        self.assertIsNotNone(self.state.readiness_timer)
        self.state.close()
        self.assertIsNone(self.state.readiness_timer)
        self.state._readiness_tick(close_generation)
        self.assertFalse(self.state.snapshot()['playing'])

    def test_explicit_owner_fails_closed(self):
        self.assertEqual(self.state.snapshot()['audio_owner'], 'pc')
        with self.assertRaisesRegex(ValueError, 'exclusive client route'):
            State([self.root], b'k' * 32, False, audio_owner='quest')
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            State([self.root], b'k' * 32, True, audio_owner='none')
        silent = State([self.root], b'k' * 32, False, audio_owner='none')
        try:
            root = silent.library.browse()[0]['id']
            item = silent.library.browse(root)[0]['id']
            silent.update({'media_id': item, 'playing': True})
            self.assertEqual(silent.snapshot()['audio_owner'], 'none')
            self.assertEqual(self.instances, [])
        finally:
            silent.close()

    def test_lifecycle_revision_and_failure(self):
        self.state.update({'media_id': self.item, 'playing': True})
        self.wait_for_audio(lambda: bool(self.instances) and bool(self.instances[-1].intents))
        audio = self.instances[-1]
        self.assertEqual(audio.intents[-1].media_id, self.item)
        self.assertEqual((audio.intents[-1].position, audio.intents[-1].playing), (0, True))
        previous = audio
        self.state.update({'position': 2})
        self.wait_for_audio(lambda: previous.closed)
        self.wait_for_audio(lambda: len(self.instances) >= 2 and bool(self.instances[-1].intents)
                            and self.instances[-1].intents[-1].position == 2)
        audio = self.instances[-1]
        self.assertEqual((audio.intents[-1].position, audio.intents[-1].playing), (2, True))
        self.state.update({'playing': False})
        self.wait_for_audio(lambda: audio.closed)
        self.assertFalse(audio.running)
        self.state.update({'playing': True})
        self.wait_for_audio(lambda: len(self.instances) >= 3 and bool(self.instances[-1].intents))
        audio = self.instances[-1]
        self.assertTrue(audio.report_exit(self.state))
        self.assertFalse(self.state.snapshot()['playing'])
        self.assertEqual(self.state.snapshot()['audio_error'], 'audio_process_stopped')
        with self.assertRaises(RuntimeError):
            self.state.update({'playing': True, 'expected_revision': 4})
        self.factory_error = OSError('launch failure')
        self.state.update({'playing': True, 'position': 3})
        self.wait_for_audio(lambda: self.state.snapshot()['audio_error'] == 'audio_unavailable')
        failed = self.state.snapshot()
        self.assertFalse(failed['playing'])
        self.assertEqual(failed['audio_error'], 'audio_unavailable')

    def test_concurrent_updates_and_close(self):
        self.state.update({'media_id': self.item, 'playing': True})
        errors = []
        def update():
            try:
                for _ in range(20):
                    self.state.update({'position': 1})
            except Exception as exc:
                errors.append(exc)
        workers = [threading.Thread(target=update) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
        self.assertFalse(any(worker.is_alive() for worker in workers), 'lock deadlock')
        self.assertFalse(errors)
        self.assertEqual(self.state.snapshot()['revision'], 81)
        self.state.close()
        self.assertTrue(self.state._audio_worker.join(1))
        self.assertTrue(all(audio.closed for audio in self.instances))
        with self.assertRaises(AudioUnavailable):
            self.state.update({'playing': True})

    def test_barrier_all_clients_stale_and_pause(self):
        self.state.tokens.update({'one', 'two'})
        for token in ('one', 'two'):
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        pending = self.state.update({'media_id': self.item, 'playing': True})
        self.assertFalse(pending['playing'])
        self.assertEqual(self.instances, [])
        barrier = pending['seek_barrier']
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0.01)
        self.state.readiness('one', ack)
        self.assertEqual(self.instances, [])
        with self.assertRaises(RuntimeError):
            self.state.readiness('two', dict(ack, epoch=barrier['epoch'] + 1))
        self.assertTrue(self.state.readiness('two', ack)['playing'])
        self.wait_for_audio(lambda: self.play_started.is_set())
        audio = self.instances[-1]
        self.assertEqual((audio.intents[-1].position, audio.intents[-1].playing), (0, True))
        pending = self.state.update({'position': 3})
        self.assertFalse(pending['playing'])
        self.wait_for_audio(lambda: audio.closed)
        self.state.update({'playing': False})
        with self.assertRaises(RuntimeError):
            self.state.readiness('two', dict(capability='seek_landing_v1', **pending['seek_barrier'], landed_pts_seconds=3))
        self.assertFalse(self.state.snapshot()['playing'])

    def test_expired_or_disconnected_client_fails_paused(self):
        for disconnected in (False, True):
            self.state.tokens.add('one')
            self.state.readiness('one', {'capability': 'seek_landing_v1'})
            pending = self.state.update({'media_id': self.item, 'playing': True})
            epoch = pending['seek_barrier']['epoch']
            if disconnected:
                self.state.tokens.remove('one')
            else:
                self.state.readiness_clients['one'] = time.monotonic() - 1
            self.state._barrier_tick(epoch)
            self.assertFalse(self.state.snapshot()['playing'])
            self.assertEqual(self.state.snapshot()['seek_barrier_error'], 'seek_readiness_timeout')
            self.assertEqual(self.instances, [])

    def test_barrier_deadline_and_replaced_epoch(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        first = self.state.update({'media_id': self.item, 'playing': True})['seek_barrier']
        second = self.state.update({'position': 2, 'playing': True})['seek_barrier']
        with self.assertRaises(RuntimeError):
            self.state.readiness('one', dict(capability='seek_landing_v1', **first, landed_pts_seconds=0))
        self.state.seek_barrier['deadline'] = time.monotonic() - 1
        self.state._barrier_tick(second['epoch'])
        self.assertIsNone(self.state.snapshot()['seek_barrier'])
        self.assertFalse(self.state.snapshot()['playing'])
        self.assertEqual(self.instances, [])

    def test_required_policy_initial_selection_and_retry(self):
        result = self.state.update({'readiness_required': True, 'media_id': self.item, 'playing': True})
        self.assertTrue(result['readiness_required'])
        self.assertFalse(result['playing'])
        self.assertEqual(result['media_id'], self.item)
        self.assertEqual(result['seek_barrier_error'], 'seek_readiness_no_participants')
        self.assertEqual(self.instances, [])
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        self.assertFalse(self.state.snapshot()['playing'])
        result = self.state.update({'playing': True})
        self.assertFalse(result['playing'])
        ack = dict(capability='seek_landing_v1', **result['seek_barrier'], landed_pts_seconds=0)
        self.assertTrue(self.state.readiness('one', ack)['playing'])

    def test_required_policy_expired_and_legacy_opt_out(self):
        self.state.tokens.add('one')
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        self.state.readiness_clients['one'] = time.monotonic() - 1
        result = self.state.update({'readiness_required': True, 'media_id': self.item, 'playing': True})
        self.assertFalse(result['playing'])
        self.assertEqual(result['seek_barrier_error'], 'seek_readiness_no_participants')
        result = self.state.update({'readiness_required': False, 'playing': True})
        self.assertTrue(result['playing'])
        self.wait_for_audio(lambda: self.play_started.is_set())
        self.assertEqual(self.instances[-1].intents[-1].position, 0)
        with self.assertRaises(ValueError):
            self.state.update({'readiness_required': 1})

    def test_enable_required_stops_current_legacy_audio(self):
        self.state.update({'media_id': self.item, 'playing': True})
        self.wait_for_audio(lambda: self.play_started.is_set())
        result = self.state.update({'readiness_required': True})
        self.assertFalse(result['playing'])
        self.assertEqual(result['seek_barrier_error'], 'seek_readiness_no_participants')
        self.wait_for_audio(lambda: bool(self.instances) and self.instances[-1].closed)
        self.assertFalse(any(audio.running for audio in self.instances))

    def test_preload_gate_two_tokens_expiry_and_epoch(self):
        self.state.tokens.update({'one', 'two'})
        state = self.state.update({'media_id': self.item, 'preload_required': True, 'playing': True})
        epoch = state['preload_epoch']
        self.assertFalse(state['playing'])
        self.assertEqual(self.instances, [])
        pending = dict(mode='pending', media_id=self.item, epoch=epoch)
        self.state.preload('one', pending)
        self.state.preload('two', pending)
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=epoch,
                     size=identity['size'], sha256=identity['sha256'])
        self.state.preload('one', ready)
        self.assertFalse(self.state.update({'playing': True})['playing'])
        wrong = dict(ready, sha256='0' * 64)
        with self.assertRaisesRegex(RuntimeError, 'stale_preload'):
            self.state.preload('two', wrong)
        self.assertTrue(self.state.preload('two', ready)['preload_ready'])
        self.assertFalse(self.state.snapshot()['playing'])  # never auto-start
        for token in ('one', 'two'):
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        state = self.state.update({'playing': True})
        ack = dict(capability='seek_landing_v1', **state['seek_barrier'], landed_pts_seconds=0)
        self.state.readiness('one', ack)
        self.assertTrue(self.state.readiness('two', ack)['playing'])
        self.wait_for_audio(lambda: self.play_started.is_set())
        self.state.preload_clients['two']['expiry'] = time.monotonic() - 1
        self.state._preload_tick(epoch)
        self.assertFalse(self.state.snapshot()['playing'])
        self.wait_for_audio(lambda: any(audio.closed for audio in self.instances))
        self.assertFalse(any(audio.running for audio in self.instances))
        self.assertFalse(self.state.update({'playing': True})['playing'])
        self.state.update({'preload_required': False})
        with self.assertRaisesRegex(RuntimeError, 'stale_preload'):
            self.state.preload('one', ready)
        self.state.readiness_clients.clear()
        self.assertTrue(self.state.update({'playing': True})['playing'])

    def test_paused_preload_expiry_revokes_stale_participant_and_requires_rejoin(self):
        self.state.tokens.update({'one', 'two'})
        state = self.state.update({'media_id': self.item, 'preload_required': True})
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=state['preload_epoch'],
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        self.assertTrue(self.state.snapshot()['preload_ready'])
        expired_at = time.monotonic() - 1
        self.state.preload_clients['two']['expiry'] = expired_at
        self.state.readiness_clients['two'] = expired_at
        before_revision = self.state.revision

        self.state._preload_tick(state['preload_epoch'])
        expired = self.state.snapshot()

        self.assertFalse(expired['playing'])
        self.assertFalse(expired['preload_ready'])
        self.assertEqual(expired['preload_participants_enrolled'], 1)
        self.assertNotIn('two', self.state.preload_clients)
        self.assertNotIn('two', self.state.readiness_clients)
        self.assertNotIn('two', self.state.tokens)
        self.assertGreater(expired['revision'], before_revision)
        with self.assertRaisesRegex(RuntimeError, 'stale_preload'):
            self.state.preload('two', ready)
        self.state.tokens.add('replacement')
        self.assertTrue(self.state.preload('replacement', ready)['preload_ready'])

    def test_expired_roster_explicit_reset_requires_reenrollment_and_seek(self):
        self.state.tokens.update({'one', 'two', 'replacement'})
        state = self.state.update({'media_id': self.item, 'preload_required': True})
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=state['preload_epoch'],
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        barrier = self.state.update({'playing': True})['seek_barrier']
        self.state.preload_clients['two']['expiry'] = time.monotonic() - 1
        self.state.preload('replacement', ready)
        self.assertFalse(self.state.snapshot()['preload_ready'])
        before = self.state.snapshot()
        reset = self.state.reset_preload_roster(dict(epoch=before['preload_epoch'], expected_revision=before['revision']))
        self.assertFalse(reset['playing'])
        self.assertFalse(reset['preload_ready'])
        self.assertIsNone(reset['seek_barrier'])
        with self.assertRaisesRegex(RuntimeError, 'stale_preload'):
            self.state.preload('two', ready)
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        with self.assertRaisesRegex(RuntimeError, 'stale_seek_readiness'):
            self.state.readiness('one', ack)
        self.assertNotIn('one', self.state.readiness_clients)
        ready['epoch'] = reset['preload_epoch']
        for token in ('one', 'replacement'):
            self.state.preload(token, ready)
        self.assertFalse(self.state.update({'playing': True})['playing'])
        for token in ('one', 'replacement'):
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        barrier = self.state.update({'playing': True})['seek_barrier']
        self.assertEqual(self.state.seek_barrier['required'], {'one', 'replacement'})
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        self.assertFalse(self.state.readiness('one', ack)['playing'])
        self.assertTrue(self.state.readiness('replacement', ack)['playing'])
        self.wait_for_audio(lambda: self.play_started.is_set())
        before = self.state.snapshot()
        reset = self.state.reset_preload_roster(dict(epoch=before['preload_epoch'], expected_revision=before['revision']))
        self.assertFalse(reset['playing'])
        self.wait_for_audio(lambda: any(audio.closed for audio in self.instances))
        self.assertFalse(any(audio.running for audio in self.instances))

    def test_preload_pending_cancels_seek_barrier(self):
        self.state.tokens.update({'one', 'two'})
        state = self.state.update({'media_id': self.item, 'preload_required': True})
        epoch = state['preload_epoch']
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=epoch,
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        state = self.state.update({'playing': True, 'readiness_required': True})
        self.assertIsNotNone(state['seek_barrier'])
        self.state.preload('one', dict(mode='pending', media_id=self.item, epoch=epoch))
        self.assertIsNone(self.state.snapshot()['seek_barrier'])
        self.assertEqual(self.instances, [])

    def test_preload_seek_same_roster_no_audio_heartbeats_and_late_join(self):
        self.state.close()
        self.state = State([self.root], b'k' * 32, False, lambda path: self.fail('audio must not start'))
        root = self.state.library.browse()[0]['id']
        self.item = self.state.library.browse(root)[0]['id']
        self.state.tokens.update({'one', 'two', 'third'})
        state = self.state.update({'media_id': self.item, 'preload_required': True, 'readiness_required': True})
        epoch = state['preload_epoch']
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=epoch,
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
        self.state.readiness('one', {'capability': 'seek_landing_v1'})
        self.state.readiness('third', {'capability': 'seek_landing_v1'})
        state = self.state.update({'playing': True})
        self.assertFalse(state['playing'])
        self.assertIsNone(state['seek_barrier'])  # third cannot substitute for two
        self.state.readiness('two', {'capability': 'seek_landing_v1'})
        state = self.state.update({'playing': True})
        barrier = state['seek_barrier']
        self.assertIsNotNone(barrier)
        self.assertEqual(self.state.seek_barrier['required'], {'one', 'two'})
        for token in ('one', 'two'):
            self.assertEqual(self.state.preload(token, ready)['seek_barrier'], barrier)
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        with self.assertRaisesRegex(RuntimeError, 'stale_seek_readiness'):
            self.state.readiness('third', ack)
        self.assertFalse(self.state.readiness('one', ack)['playing'])
        self.assertTrue(self.state.readiness('two', ack)['playing'])
        self.assertEqual(self.instances, [])
        # Late arrival stops the current generation; no invisible extra participant.
        state = self.state.preload('third', ready)
        self.assertFalse(state['playing'])
        self.assertTrue(state['preload_ready'])
        state = self.state.update({'playing': True})
        self.assertEqual(self.state.seek_barrier['required'], {'one', 'two', 'third'})
        self.assertFalse(state['playing'])

    def test_late_ready_during_seek_cancels_barrier(self):
        self.state.tokens.update({'one', 'two', 'third'})
        state = self.state.update({'media_id': self.item, 'preload_required': True, 'readiness_required': True})
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=state['preload_epoch'],
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        barrier = self.state.update({'playing': True})['seek_barrier']
        self.assertIsNotNone(barrier)
        self.assertIsNone(self.state.preload('third', ready)['seek_barrier'])
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        with self.assertRaisesRegex(RuntimeError, 'stale_seek_readiness'):
            self.state.readiness('one', ack)

    def test_shared_legacy_output_cannot_be_enabled(self):
        with self.assertRaisesRegex(ValueError, 'shared PC audio disabled'):
            State([self.root], b'k' * 32, enable_audio=True)
        with self.assertRaisesRegex(ValueError, 'custom backends are test-only'):
            State([self.root], b'k' * 32, enable_audio=True, factory=lambda path: None)
        with self.assertRaisesRegex(ValueError, 'test-only audio backend'):
            State([self.root], b'k' * 32, enable_audio=True, _test_only_audio_backend=True)
        with self.assertRaisesRegex(ValueError, 'invalid test-only audio backend opt-in'):
            State([self.root], b'k' * 32, enable_audio=True, factory=lambda path: None,
                  _test_only_audio_backend=1)


if __name__ == '__main__':
    unittest.main()
