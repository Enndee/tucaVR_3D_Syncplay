import unittest
import threading
import time

from audio_adapter import (
    AudioAcknowledgement,
    AudioAdapterError,
    AudioCommand,
    LatestAudioIntentDispatcher,
    RevisionFencedAudioSession,
    command_from_session_snapshot,
    plan_session_audio_transition,
)
from server import State
import tempfile
from pathlib import Path


class FakeAdapter:
    def __init__(self):
        self.commands = []
        self.closed = False
        self.fail = False
        self.ack_override = None
        self.process_running = False
        self.close_calls = 0
        self.close_error = None
        self.entered = None
        self.release = None
        self.cancelled = threading.Event()

    def apply(self, command):
        self.commands.append(command)
        if self.entered is not None:
            self.entered.set()
            if command.revision == 1 and command.cancel_event.wait(0):
                self.cancelled.set()
                self.process_running = False
                return AudioAcknowledgement(command.session_id, command.revision,
                                            command.route_lease, False, False,
                                            error_category='adapter_rejected')
            if command.revision == 1 and getattr(self, 'wait_for_cancel', False):
                command.cancel_event.wait(2)
                self.cancelled.set()
                self.process_running = False
                return AudioAcknowledgement(command.session_id, command.revision,
                                            command.route_lease, False, False,
                                            error_category='adapter_rejected')
            if command.revision == 1 and not self.release.wait(2):
                raise TimeoutError('fake test gate timeout')
        if self.fail:
            raise OSError('private device/path details')
        self.process_running = command.intent == 'play'
        if self.ack_override:
            return self.ack_override(command)
        return AudioAcknowledgement(command.session_id, command.revision,
                                    command.route_lease, True,
                                    self.process_running, clock_kind='diagnostic')

    def close(self):
        self.close_calls += 1
        self.closed = True
        self.process_running = False
        if self.close_error is not None:
            raise self.close_error


class AudioCommandTests(unittest.TestCase):
    def test_pure_transition_plans_play_pause_seek_and_media_replacement(self):
        current = dict(revision=4, media_id='movie-a', position=8.0, playing=True)

        seek = plan_session_audio_transition('session', current, {'position': 21.5},
                                             next_revision=5, route_lease=9,
                                             audio_stream_index=2)
        self.assertEqual((seek.revision, seek.media_id, seek.position_seconds, seek.playing),
                         (5, 'movie-a', 21.5, True))
        self.assertEqual((seek.command.intent, seek.command.audio_stream_index,
                          seek.command.position_seconds), ('play', 2, 21.5))

        pause = plan_session_audio_transition('session', current, {'playing': False},
                                             next_revision=5, route_lease=9)
        self.assertEqual((pause.command.intent, pause.command.media_id,
                          pause.command.position_seconds), ('pause', 'movie-a', 8.0))

        replace = plan_session_audio_transition(
            'session', current, {'media_id': 'movie-b'}, next_revision=5,
            route_lease=9)
        self.assertEqual((replace.media_id, replace.position_seconds, replace.playing,
                          replace.command.intent), ('movie-b', 0.0, False, 'pause'))

        start_replacement = plan_session_audio_transition(
            'session', current, {'media_id': 'movie-b', 'playing': True},
            next_revision=5, route_lease=9, audio_stream_index=1)
        self.assertEqual((start_replacement.command.intent,
                          start_replacement.command.audio_stream_index), ('play', 1))

    def test_pure_transition_stops_when_media_is_cleared(self):
        transition = plan_session_audio_transition(
            'session', dict(revision=2, media_id='movie', position=3.0, playing=True),
            {'media_id': None}, next_revision=3, route_lease=4)
        self.assertEqual((transition.media_id, transition.position_seconds,
                          transition.playing, transition.command.intent),
                         (None, 0.0, False, 'stop'))

    def test_pure_transition_models_readiness_and_preload_gates(self):
        empty = dict(revision=0, media_id=None, position=0.0, playing=False,
                     readiness_required=True, preload_required=False)
        no_participants = plan_session_audio_transition(
            'session', empty, {'media_id': 'movie', 'playing': True},
            next_revision=1, route_lease=2, audio_stream_index=0,
            readiness_required=True, fresh_seek_participants=set())
        self.assertTrue(no_participants.requested_playing)
        self.assertTrue(no_participants.blocked)
        self.assertFalse(no_participants.defer)
        self.assertFalse(no_participants.playing)
        self.assertEqual(no_participants.command.intent, 'pause')

        ready = plan_session_audio_transition(
            'session', empty, {'media_id': 'movie', 'playing': True},
            next_revision=1, route_lease=2, audio_stream_index=0,
            readiness_required=True, fresh_seek_participants={'quest-a'})
        self.assertFalse(ready.blocked)
        self.assertTrue(ready.defer)
        self.assertFalse(ready.playing)
        self.assertEqual(ready.barrier_required, frozenset({'quest-a'}))
        self.assertEqual(ready.command.intent, 'pause')

        preload_current = dict(revision=4, media_id='movie', position=12.0,
                               playing=False, readiness_required=False,
                               preload_required=True)
        not_preloaded = plan_session_audio_transition(
            'session', preload_current, {'playing': True}, next_revision=5,
            route_lease=6, audio_stream_index=1, preload_ready=False,
            preload_participants={'one', 'two'},
            fresh_seek_participants={'one', 'two'})
        self.assertTrue(not_preloaded.blocked)
        self.assertFalse(not_preloaded.defer)
        self.assertEqual(not_preloaded.command.intent, 'pause')

        preloaded = plan_session_audio_transition(
            'session', preload_current, {'playing': True}, next_revision=5,
            route_lease=6, audio_stream_index=1, preload_ready=True,
            preload_participants={'one', 'two'},
            fresh_seek_participants={'one', 'two'})
        self.assertFalse(preloaded.blocked)
        self.assertTrue(preloaded.defer)
        self.assertEqual(preloaded.barrier_required, frozenset({'one', 'two'}))

    def test_pure_transition_invalidates_preload_generation_on_media_change(self):
        current = dict(revision=4, media_id='movie-a', position=12.0,
                       playing=False, readiness_required=False,
                       preload_required=True)
        transition = plan_session_audio_transition(
            'session', current, {'media_id': 'movie-b', 'playing': True},
            next_revision=5, route_lease=6, audio_stream_index=1,
            preload_ready=True, preload_participants={'one', 'two'},
            fresh_seek_participants={'one', 'two'})
        self.assertTrue(transition.blocked)
        self.assertFalse(transition.playing)
        self.assertEqual(transition.barrier_required, frozenset())
        self.assertEqual(transition.command.intent, 'pause')

    def test_pure_transition_rejects_stale_revision_invalid_values_and_missing_stream(self):
        current = dict(revision=4, media_id='movie', position=8.0, playing=True)
        with self.assertRaisesRegex(AudioAdapterError, 'revision_conflict'):
            plan_session_audio_transition('session', current,
                                          {'playing': False, 'expected_revision': 3},
                                          next_revision=5, route_lease=9)
        with self.assertRaisesRegex(ValueError, 'invalid playback state'):
            plan_session_audio_transition('session', current, {'position': float('nan')},
                                          next_revision=5, route_lease=9)
        with self.assertRaisesRegex(ValueError, 'explicit media and audio stream'):
            plan_session_audio_transition('session', current, {}, next_revision=5,
                                          route_lease=9)

    def test_dispatcher_submit_is_nonblocking_and_latest_pending_pause_wins(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('dispatcher-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        try:
            queued = dispatcher.submit(revision=1, media_id='movie',
                                       audio_stream_index=0, intent='play')
            self.assertTrue(queued['queued'])
            self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')

            started = time.monotonic()
            pause = dispatcher.submit(revision=2, media_id='movie',
                                      position_seconds=0, intent='pause')
            elapsed = time.monotonic() - started
            self.assertTrue(pause['queued'])
            self.assertLess(elapsed, 0.25, 'submit waited for in-flight backend work')
            self.assertEqual(dispatcher.snapshot()['pending_revision'], 2)
            reserved = session.snapshot()
            self.assertEqual(reserved['revision'], 2)
            self.assertFalse(reserved['playing'])
            self.assertIsNone(dispatcher.wait_for_revision(1, 0))

            adapter.release.set()
            result = dispatcher.wait_for_revision(2, 2)
            self.assertIsNotNone(result)
            self.assertTrue(result['accepted'])
            self.assertEqual([command.intent for command in adapter.commands], ['play', 'pause'])
            self.assertEqual(session.snapshot()['revision'], 2)
            self.assertFalse(session.snapshot()['playing'])
        finally:
            adapter.release.set()
            self.assertTrue(dispatcher.close(timeout=2))
            session.close()

    def test_newer_reservation_cooperatively_cancels_inflight_apply(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        adapter.wait_for_cancel = True
        session = RevisionFencedAudioSession('dispatcher-cancel-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        try:
            dispatcher.submit(revision=1, media_id='movie',
                              audio_stream_index=0, intent='play')
            self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')

            pause = dispatcher.submit(revision=2, media_id='movie', intent='pause')
            self.assertTrue(pause['queued'])
            self.assertTrue(adapter.cancelled.wait(1), 'newer revision did not signal cancellation')
            result = dispatcher.wait_for_revision(2, 2)
            self.assertIsNotNone(result)
            self.assertTrue(result['accepted'])
            self.assertEqual([command.revision for command in adapter.commands], [1, 2])
            self.assertTrue(adapter.commands[0].cancel_event.is_set())
            self.assertFalse(session.snapshot()['playing'])
        finally:
            adapter.release.set()
            self.assertTrue(dispatcher.close(timeout=2))
            session.close()

    def test_session_close_cooperatively_cancels_inflight_apply(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        adapter.wait_for_cancel = True
        session = RevisionFencedAudioSession('session-close-cancel-test', lambda: adapter)
        results = []
        command_thread = threading.Thread(target=lambda: results.append(session.command(
            revision=1, media_id='movie', audio_stream_index=0, intent='play')))
        command_thread.start()
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')

        closed = threading.Event()
        close_thread = threading.Thread(target=lambda: (session.close(), closed.set()))
        close_thread.start()
        command_thread.join(1)
        close_thread.join(1)

        self.assertFalse(command_thread.is_alive(), 'apply did not observe close cancellation')
        self.assertFalse(close_thread.is_alive(), 'close did not finish after apply returned')
        self.assertTrue(closed.is_set())
        self.assertTrue(adapter.cancelled.is_set())
        self.assertTrue(adapter.closed)
        self.assertFalse(session.snapshot()['playing'])
        self.assertTrue(results)

    def test_dispatcher_close_timeout_quarantines_worker_without_replacement(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('dispatcher-close-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        dispatcher.submit(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')
        self.assertFalse(dispatcher.close(timeout=0))
        self.assertTrue(dispatcher.snapshot()['worker_alive'])
        self.assertTrue(dispatcher.snapshot()['closed'])
        adapter.release.set()
        self.assertTrue(dispatcher.close(timeout=2))
        self.assertEqual(len(adapter.commands), 1)
        session.close()

    def test_dispatcher_close_cancels_inflight_and_discards_pending_intent(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        adapter.wait_for_cancel = True
        session = RevisionFencedAudioSession('dispatcher-close-cancel-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        dispatcher.submit(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')
        dispatcher.submit(revision=2, media_id='movie', intent='pause')

        started = time.monotonic()
        self.assertTrue(dispatcher.close(timeout=1), 'cooperative apply was not cancelled')
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1, 'dispatcher close waited for the full backend timeout')
        self.assertTrue(adapter.cancelled.is_set())
        self.assertTrue(adapter.commands[0].cancel_event.is_set())
        self.assertEqual([command.revision for command in adapter.commands], [1])
        self.assertTrue(session.snapshot()['closed'])
        self.assertFalse(session.snapshot()['playing'])

    def test_dispatcher_replaces_intermediate_pending_intents(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('dispatcher-overload-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        try:
            dispatcher.submit(revision=1, media_id='movie',
                              audio_stream_index=0, intent='play')
            self.assertTrue(adapter.entered.wait(1), 'initial play did not reach fake adapter')

            dispatcher.submit(revision=2, media_id='movie', intent='pause')
            dispatcher.submit(revision=3, media_id='movie', audio_stream_index=1,
                              position_seconds=12.5, intent='play')
            snapshot = dispatcher.snapshot()
            self.assertEqual(snapshot['pending_revision'], 3)
            self.assertEqual(session.snapshot()['revision'], 3)

            adapter.release.set()
            result = dispatcher.wait_for_revision(3, 2)
            self.assertIsNotNone(result)
            self.assertTrue(result['accepted'])
            self.assertEqual([command.revision for command in adapter.commands], [1, 3])
            self.assertEqual([command.intent for command in adapter.commands], ['play', 'play'])
            self.assertTrue(session.snapshot()['playing'])
        finally:
            adapter.release.set()
            self.assertTrue(dispatcher.close(timeout=2))
            session.close()

    def test_cancel_active_revokes_lease_even_if_backend_returns_playing_ack(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('cancel-fence-test', lambda: adapter)
        result_holder = []
        errors = []

        def apply_play():
            try:
                result_holder.append(session.command(
                    revision=1, media_id='movie', audio_stream_index=0,
                    intent='play'))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=apply_play)
        worker.start()
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')
        before_cancel = session.snapshot()
        self.assertTrue(before_cancel['playing'] is False)
        session.cancel_active()
        canceled = session.snapshot()
        self.assertTrue(adapter.commands[0].cancel_event.is_set())
        self.assertGreater(canceled['route_lease'], adapter.commands[0].route_lease)
        self.assertTrue(canceled['poisoned'])
        self.assertFalse(canceled['playing'])
        adapter.release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(result_holder[0]['stale'])
        self.assertFalse(session.snapshot()['playing'])
        with self.assertRaisesRegex(AudioAdapterError, '^session_unavailable$'):
            session.command(revision=2, intent='pause')
        session.close()

    def test_play_requires_explicit_media_and_stream_and_valid_values(self):
        invalid = (
            dict(session_id='s', revision=1, media_id=None, audio_stream_index=0,
                 position_seconds=0, intent='play', route_lease=1),
            dict(session_id='s', revision=1, media_id='m', audio_stream_index=None,
                 position_seconds=0, intent='play', route_lease=1),
            dict(session_id='s', revision=True, media_id='m', audio_stream_index=0,
                 position_seconds=0, intent='play', route_lease=1),
            dict(session_id='s', revision=1, media_id='m', audio_stream_index=0,
                 position_seconds=float('nan'), intent='play', route_lease=1),
        )
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ValueError):
                AudioCommand(**values)

    def test_pause_without_backend_never_constructs_adapter(self):
        factories = []
        def factory():
            factories.append(1)
            return FakeAdapter()
        session = RevisionFencedAudioSession('session', factory)
        result = session.command(revision=0, intent='pause')
        self.assertTrue(result['accepted'])
        self.assertFalse(session.snapshot()['adapter_created'])
        self.assertEqual(factories, [])

    def test_play_seek_pause_stop_are_revision_and_lease_bound(self):
        adapters = []
        def factory():
            adapter = FakeAdapter()
            adapters.append(adapter)
            return adapter
        session = RevisionFencedAudioSession('s', factory)
        play = session.command(revision=1, media_id='movie', audio_stream_index=3,
                               position_seconds=0, intent='play')
        self.assertTrue(play['accepted'])
        self.assertTrue(session.snapshot()['playing'])
        seek = session.command(revision=2, media_id='movie', audio_stream_index=3,
                               position_seconds=42.5, intent='play')
        self.assertGreater(seek['route_lease'], play['route_lease'])
        self.assertEqual(adapters[0].commands[-1].position_seconds, 42.5)
        pause = session.command(revision=3, media_id='movie', audio_stream_index=3,
                                position_seconds=42.5, intent='pause')
        self.assertFalse(pause['process_running'])
        self.assertFalse(session.snapshot()['playing'])
        stop = session.command(revision=4, intent='stop')
        self.assertTrue(stop['accepted'])
        self.assertTrue(adapters[0].closed)
        self.assertFalse(session.snapshot()['adapter_created'])
        self.assertEqual([c.revision for c in adapters[0].commands], [1, 2, 3, 4])

    def test_stale_revision_rejected_before_any_side_effect(self):
        adapters = []
        session = RevisionFencedAudioSession('s', lambda: adapters.append(FakeAdapter()) or adapters[-1])
        session.command(revision=7, media_id='movie', audio_stream_index=0, intent='play')
        with self.assertRaisesRegex(AudioAdapterError, 'stale_revision'):
            session.command(revision=7, media_id='movie', audio_stream_index=0, intent='play')
        self.assertEqual(len(adapters[0].commands), 1)

    def test_wrong_revision_ack_poisoned_and_closed(self):
        adapter = FakeAdapter()
        adapter.ack_override = lambda command: AudioAcknowledgement(
            command.session_id, command.revision - 1, command.route_lease,
            True, True)
        session = RevisionFencedAudioSession('s', lambda: adapter)
        with self.assertRaisesRegex(AudioAdapterError, 'stale_acknowledgement'):
            session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertTrue(session.snapshot()['poisoned'])
        with self.assertRaisesRegex(AudioAdapterError, 'unavailable'):
            session.command(revision=2, media_id='movie', audio_stream_index=0, intent='play')

    def test_invalid_ack_teardown_does_not_hold_session_state_lock(self):
        close_entered = threading.Event()
        release_close = threading.Event()
        adapter = FakeAdapter()
        adapter.ack_override = lambda command: AudioAcknowledgement(
            command.session_id, command.revision - 1, command.route_lease,
            True, True)
        def blocked_close():
            adapter.close_calls += 1
            adapter.closed = True
            close_entered.set()
            release_close.wait(2)
            adapter.process_running = False
        adapter.close = blocked_close
        session = RevisionFencedAudioSession('blocked-invalid-ack-close-test', lambda: adapter)
        errors = []

        def issue_command():
            try:
                session.command(revision=1, media_id='movie',
                                audio_stream_index=0, intent='play')
            except AudioAdapterError as exc:
                errors.append(str(exc))

        command_thread = threading.Thread(target=issue_command)
        command_thread.start()
        self.assertTrue(close_entered.wait(1), 'invalid acknowledgement did not trigger teardown')
        try:
            snapshot_done = threading.Event()
            snapshots = []
            snapshot_thread = threading.Thread(
                target=lambda: (snapshots.append(session.snapshot()), snapshot_done.set()))
            snapshot_thread.start()
            self.assertTrue(snapshot_done.wait(.5), 'snapshot blocked behind adapter teardown')
            snapshot_thread.join(1)
            self.assertTrue(snapshots[0]['poisoned'])
            self.assertFalse(snapshots[0]['playing'])
        finally:
            release_close.set()
            command_thread.join(2)
        self.assertFalse(command_thread.is_alive())
        self.assertEqual(errors, ['stale_acknowledgement'])
        self.assertEqual(adapter.close_calls, 1)

    def test_backend_failure_has_bounded_error_and_poison(self):
        adapter = FakeAdapter()
        adapter.fail = True
        session = RevisionFencedAudioSession('s', lambda: adapter)
        with self.assertRaisesRegex(AudioAdapterError, '^adapter_failed$'):
            session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        state = session.snapshot()
        self.assertEqual(state['error'], 'adapter_failed')
        self.assertFalse(state['playing'])
        self.assertTrue(state['poisoned'])
        self.assertTrue(adapter.closed)

    def test_false_negative_play_ack_closes_and_poison_owner(self):
        adapter = FakeAdapter()
        adapter.ack_override = lambda command: AudioAcknowledgement(
            command.session_id, command.revision, command.route_lease,
            True, False)
        session = RevisionFencedAudioSession('s', lambda: adapter)
        result = session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertFalse(result['accepted'] is False)
        self.assertEqual(result['error'], 'adapter_failed')
        self.assertTrue(adapter.closed)
        self.assertTrue(session.snapshot()['poisoned'])

    def test_rejected_command_cannot_leave_process_running(self):
        adapter = FakeAdapter()
        adapter.ack_override = lambda command: AudioAcknowledgement(
            command.session_id, command.revision, command.route_lease,
            False, True, error_category='adapter_rejected')
        session = RevisionFencedAudioSession('s', lambda: adapter)
        result = session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertFalse(result['accepted'])
        self.assertTrue(adapter.closed)
        self.assertTrue(session.snapshot()['poisoned'])

    def test_clock_provenance_is_not_promoted_to_presentation_time(self):
        with self.assertRaisesRegex(ValueError, 'presentation timestamp'):
            AudioAcknowledgement('s', 1, 1, True, True,
                                 clock_kind='diagnostic', presentation_timestamp=True)
        adapter = FakeAdapter()
        session = RevisionFencedAudioSession('s', lambda: adapter)
        result = session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        self.assertEqual(result['clock_kind'], 'diagnostic')
        self.assertFalse(result['presentation_timestamp'])

    def test_close_invalidates_and_closes_backend_idempotently(self):
        adapter = FakeAdapter()
        session = RevisionFencedAudioSession('s', lambda: adapter)
        session.command(revision=1, media_id='movie', audio_stream_index=0, intent='play')
        session.close()
        session.close()
        self.assertTrue(adapter.closed)
        self.assertFalse(session.snapshot()['playing'])
        with self.assertRaisesRegex(AudioAdapterError, 'unavailable'):
            session.command(revision=2, intent='pause')

    def test_failed_stop_closes_adapter_and_poison_fences_new_commands(self):
        adapter = FakeAdapter()
        session = RevisionFencedAudioSession('stop-failure-test', lambda: adapter)
        result = session.command(revision=1, media_id='movie',
                                 audio_stream_index=0, intent='play')
        self.assertTrue(result['accepted'])
        adapter.fail = True
        with self.assertRaisesRegex(AudioAdapterError, '^adapter_failed$'):
            session.command(revision=2, media_id='movie', intent='stop')
        state = session.snapshot()
        self.assertTrue(adapter.closed)
        self.assertTrue(state['poisoned'])
        self.assertFalse(state['playing'])
        self.assertEqual(state['error'], 'adapter_failed')
        with self.assertRaisesRegex(AudioAdapterError, '^session_unavailable$'):
            session.command(revision=3, intent='pause')

    def test_stop_close_failure_is_not_retried_and_owner_remains_quarantined(self):
        adapter = FakeAdapter()
        session = RevisionFencedAudioSession('stop-close-failure-test', lambda: adapter)
        self.assertTrue(session.command(revision=1, media_id='movie',
                                        audio_stream_index=0, intent='play')['accepted'])
        adapter.close_error = OSError('fake close failure')

        with self.assertRaisesRegex(AudioAdapterError, '^adapter_failed$'):
            session.command(revision=2, media_id='movie', intent='stop')

        state = session.snapshot()
        self.assertEqual(adapter.close_calls, 1)
        self.assertFalse(state['adapter_created'])
        self.assertTrue(state['poisoned'])
        self.assertFalse(state['playing'])
        self.assertEqual(state['error'], 'adapter_failed')
        with self.assertRaisesRegex(AudioAdapterError, '^session_unavailable$'):
            session.command(revision=3, intent='pause')

    def test_stop_rejects_stale_or_still_running_ack_after_close(self):
        for kind in ('stale_revision', 'stale_lease', 'running', 'rejected'):
            with self.subTest(kind=kind):
                adapter = FakeAdapter()
                session = RevisionFencedAudioSession('stop-ack-test-' + kind, lambda: adapter)
                session.command(revision=1, media_id='movie',
                                audio_stream_index=0, intent='play')

                def stop_ack(command):
                    revision = command.revision - 1 if kind == 'stale_revision' else command.revision
                    lease = command.route_lease - 1 if kind == 'stale_lease' else command.route_lease
                    running = kind == 'running'
                    accepted = kind != 'rejected'
                    return AudioAcknowledgement(command.session_id, revision, lease,
                                                accepted, running,
                                                error_category=None if accepted else 'adapter_failed')

                adapter.ack_override = stop_ack
                with self.assertRaisesRegex(AudioAdapterError, '^invalid_stop_acknowledgement$'):
                    session.command(revision=2, media_id='movie', intent='stop')
                snapshot = session.snapshot()
                self.assertTrue(adapter.closed)
                self.assertTrue(snapshot['poisoned'])
                self.assertFalse(snapshot['playing'])
                self.assertEqual(snapshot['error'], 'adapter_failed')
                with self.assertRaisesRegex(AudioAdapterError, '^session_unavailable$'):
                    session.command(revision=3, intent='pause')

    def test_stop_requires_current_quiescent_ack_and_close(self):
        adapter = FakeAdapter()
        session = RevisionFencedAudioSession('stop-ack-success-test', lambda: adapter)
        session.command(revision=1, media_id='movie',
                        audio_stream_index=0, intent='play')
        result = session.command(revision=2, media_id='movie', intent='stop')
        self.assertTrue(result['accepted'])
        self.assertFalse(result['process_running'])
        self.assertTrue(adapter.closed)
        self.assertFalse(session.snapshot()['adapter_created'])

    def test_delayed_play_is_fenced_then_newer_pause_wins(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('s', lambda: adapter)
        results = {}
        errors = []

        def play():
            try:
                results['play'] = session.command(
                    revision=1, media_id='movie', audio_stream_index=2, intent='play')
            except Exception as exc:
                errors.append(exc)

        def pause():
            try:
                results['pause'] = session.command(
                    revision=2, media_id='movie', intent='pause')
            except Exception as exc:
                errors.append(exc)

        play_thread = threading.Thread(target=play)
        play_thread.start()
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')
        pause_thread = threading.Thread(target=pause)
        pause_thread.start()
        # Ensure revision 2 is reserved while revision 1 is still inside apply().
        deadline = threading.Event()
        for _ in range(100):
            if session.snapshot()['revision'] == 2:
                break
            deadline.wait(0.005)
        self.assertEqual(session.snapshot()['revision'], 2)
        adapter.release.set()
        play_thread.join(2)
        pause_thread.join(2)
        self.assertFalse(play_thread.is_alive())
        self.assertFalse(pause_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(results['play']['stale'])
        self.assertTrue(results['pause']['accepted'])
        self.assertFalse(adapter.process_running)
        self.assertFalse(session.snapshot()['playing'])
        self.assertEqual([item.intent for item in adapter.commands], ['play', 'pause'])

    def test_superseded_backend_failure_quarantines_reserved_newer_command(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        def fail_after_release(command):
            adapter.commands.append(command)
            adapter.entered.set()
            self.assertTrue(adapter.release.wait(2), 'fake backend was not released')
            raise OSError('private backend detail')
        adapter.apply = fail_after_release

        session = RevisionFencedAudioSession('superseded-failure-test', lambda: adapter)
        dispatcher = LatestAudioIntentDispatcher(session)
        try:
            first = dispatcher.submit(revision=1, media_id='movie',
                                      audio_stream_index=0, intent='play')
            self.assertTrue(first['queued'])
            self.assertTrue(adapter.entered.wait(1), 'first command did not reach fake backend')

            second = dispatcher.submit(revision=2, media_id='movie', intent='pause')
            self.assertTrue(second['queued'])
            adapter.release.set()
            result = dispatcher.wait_for_revision(2, 2)
            self.assertIsNotNone(result)
            self.assertFalse(result['accepted'])
            self.assertEqual(result['error'], 'session_unavailable')
            self.assertEqual([command.revision for command in adapter.commands], [1])
            state = session.snapshot()
            self.assertTrue(state['poisoned'])
            self.assertFalse(state['playing'])
            self.assertEqual(state['error'], 'adapter_failed')
        finally:
            adapter.release.set()
            self.assertTrue(dispatcher.close(timeout=2))

    def test_close_during_delayed_play_closes_adapter_and_blocks_late_acceptance(self):
        adapter = FakeAdapter()
        adapter.entered = threading.Event()
        adapter.release = threading.Event()
        session = RevisionFencedAudioSession('s', lambda: adapter)
        results = []
        thread = threading.Thread(target=lambda: results.append(session.command(
            revision=1, media_id='movie', audio_stream_index=1, intent='play')))
        thread.start()
        self.assertTrue(adapter.entered.wait(1), 'play did not reach fake adapter')
        closed = threading.Event()
        closer = threading.Thread(target=lambda: (session.close(), closed.set()))
        closer.start()
        adapter.release.set()
        thread.join(2)
        closer.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(closed.is_set())
        self.assertTrue(adapter.closed)
        self.assertFalse(session.snapshot()['playing'])
        self.assertEqual(session.snapshot()['revision'], 1)

    def test_session_snapshot_bridge_requires_explicit_stream_and_preserves_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            media = Path(temp) / 'movie.mkv'
            media.write_bytes(b'fake media; no probe or output')
            state = State([temp], b'k' * 32, False)
            try:
                root = state.library.browse()[0]['id']
                media_id = state.library.browse(root)[0]['id']
                paused = state.update({'media_id': media_id})
                paused_command = command_from_session_snapshot('s', paused, 1)
                self.assertEqual((paused_command.revision, paused_command.intent),
                                 (paused['revision'], 'pause'))
                playing = state.update({'playing': True, 'expected_revision': paused['revision']})
                with self.assertRaisesRegex(ValueError, 'explicit media and audio stream'):
                    command_from_session_snapshot('s', playing, 2)
                command = command_from_session_snapshot('s', playing, 2, audio_stream_index=4)
                self.assertEqual((command.revision, command.media_id, command.audio_stream_index,
                                  command.position_seconds, command.intent),
                                 (playing['revision'], media_id, 4, playing['position'], 'play'))
                adapter = FakeAdapter()
                session = RevisionFencedAudioSession('s', lambda: adapter)
                result = session.command(revision=command.revision, media_id=command.media_id,
                                         audio_stream_index=command.audio_stream_index,
                                         position_seconds=command.position_seconds,
                                         intent=command.intent, expected_revision=-1)
                self.assertTrue(result['accepted'])
                with self.assertRaisesRegex(AudioAdapterError, 'revision_conflict'):
                    session.command(revision=command.revision + 1, media_id=media_id,
                                    audio_stream_index=4, intent='play',
                                    expected_revision=command.revision - 1)
                stopped = state.update({'media_id': None, 'playing': False,
                                        'expected_revision': playing['revision']})
                stop_command = command_from_session_snapshot('s', stopped, 3)
                self.assertEqual(stop_command.intent, 'stop')
            finally:
                state.close()


if __name__ == '__main__':
    unittest.main()