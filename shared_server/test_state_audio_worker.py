import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from server import State
from state_audio_worker import PlaybackIntent, SinkStartResult, StateAudioWorker


class WorkerTest(unittest.TestCase):
    def test_readiness_expiry_pauses_and_fences_active_worker_intent(self):
        started = threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                started.set()
                intent.cancel.wait(2)

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                with state.lock:
                    state.tokens.add('participant')
                    state.readiness_clients['participant'] = time.monotonic() + 60
                    state.media_id = media
                    state.media_name = movie.name
                    state.media_generation = 1
                    state.readiness_required = True
                    state.playing = True
                    state.revision += 1
                    state.anchor = time.monotonic()
                    state._queue_audio()
                self.assertTrue(started.wait(1), 'fake worker did not start the active intent')
                stale = intents[0]
                with state.lock:
                    state.readiness_clients['participant'] = time.monotonic() - 1
                state._readiness_tick(state._readiness_watchdog_generation)
                snapshot = state.snapshot()
                self.assertFalse(snapshot['playing'])
                self.assertEqual(snapshot['seek_barrier_error'], 'seek_readiness_timeout')
                self.assertGreater(snapshot['revision'], stale.revision)
                self.assertTrue(stale.cancel.is_set())
            finally:
                self.assertTrue(state.close())

    def test_start_acceptance_is_distinct_from_progress_and_stale_ack_is_fenced(self):
        started, release, intents = threading.Event(), threading.Event(), []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                started.set()
                return SinkStartResult(True)

            def close(self):
                release.set()

        with TemporaryDirectory() as directory:
            root = Path(directory)
            first_path, second_path = root / 'one.mkv', root / 'two.mkv'
            first_path.touch()
            second_path.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                first_id = state.library.entry(root, first_path)['id']
                second_id = state.library.entry(root, second_path)['id']
                state.update({'media_id': first_id, 'playing': True})
                self.assertTrue(started.wait(1))
                first = intents[-1]
                self.assertTrue(state.snapshot()['audio_command_accepted'])
                self.assertFalse(state.snapshot()['audio_process_running'])
                state.update({'media_id': second_id, 'playing': True})
                self.assertFalse(state._publish_audio_ack(first, False))
                current = state.snapshot()
                self.assertTrue(current['playing'])
                self.assertFalse(current['audio_process_running'])
                self.assertEqual(current['media_id'], second_id)
            finally:
                release.set()
                self.assertTrue(state.close())

    def test_start_ack_publication_serializes_a_newer_intent(self):
        lock = threading.RLock()
        ack_entered, release_ack, replacement_submitted = (
            threading.Event(), threading.Event(), threading.Event())
        ack_revisions = []

        class Sink:
            def play(self, intent):
                return SinkStartResult(True)

            def close(self):
                pass

        def publish_ack(intent, accepted):
            self.assertTrue(accepted)
            ack_revisions.append(intent.revision)
            ack_entered.set()
            release_ack.wait(2)

        worker = StateAudioWorker(lock, Sink, lambda *args: None, publish_ack)
        first = PlaybackIntent(1, 1, 'movie', 0, 0, True)
        latest = PlaybackIntent(2, 1, 'movie', 0, 1, False)
        try:
            worker.submit(first)
            self.assertTrue(ack_entered.wait(1), 'worker did not publish start acceptance')

            def supersede():
                worker.submit(latest)
                replacement_submitted.set()

            request = threading.Thread(target=supersede)
            request.start()
            try:
                self.assertFalse(replacement_submitted.wait(.1),
                                 'new intent raced a State acknowledgement in progress')
            finally:
                release_ack.set()
                request.join(1)
                self.assertFalse(request.is_alive())

            self.assertEqual(ack_revisions, [first.revision])
            self.assertTrue(first.cancel.is_set())
        finally:
            release_ack.set()
            worker.request_close()
            self.assertTrue(worker.join(2))

    def test_rejected_start_fails_closed_with_bounded_error(self):
        started = threading.Event()

        class Sink:
            def play(self, intent):
                started.set()
                return SinkStartResult(False, 'audio_unavailable')

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(started.wait(1))
                deadline = time.monotonic() + 1
                while state.snapshot()['playing'] and time.monotonic() < deadline:
                    time.sleep(.005)
                snapshot = state.snapshot()
                self.assertFalse(snapshot['playing'])
                self.assertFalse(snapshot['audio_command_accepted'])
                self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            finally:
                self.assertTrue(state.close())

    def test_state_update_supersedes_pending_play_during_blocked_sink_close(self):
        first_played = threading.Event()
        close_entered = threading.Event()
        release_close = threading.Event()
        latest_played = threading.Event()
        played = []

        class Sink:
            def __init__(self, index):
                self.index = index

            def play(self, intent):
                played.append((intent.revision, intent.position))
                if self.index == 1:
                    first_played.set()
                    intent.cancel.wait(2)
                else:
                    latest_played.set()
                    intent.cancel.wait(2)

            def close(self):
                if self.index == 1:
                    close_entered.set()
                    release_close.wait(2)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(lambda: Sink(len(played) + 1))
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(first_played.wait(1), 'initial fake play did not start')

                stale = state.update({'position': 2})
                self.assertTrue(close_entered.wait(1), 'worker did not begin closing old sink')
                self.assertAlmostEqual(stale['position'], 2, places=3)

                completed = threading.Event()
                result = []

                def issue_latest_update():
                    result.append(state.update({'position': 4}))
                    completed.set()

                request = threading.Thread(target=issue_latest_update)
                request.start()
                try:
                    self.assertTrue(completed.wait(.5), 'State.update waited for sink teardown')
                    self.assertAlmostEqual(result[0]['position'], 4, places=3)
                    self.assertEqual(result[0]['revision'], stale['revision'] + 1)
                    self.assertEqual(played, [(stale['revision'] - 1, 0)])
                finally:
                    release_close.set()
                    request.join(1)
                    self.assertFalse(request.is_alive())

                self.assertTrue(latest_played.wait(1), 'latest State intent was not dispatched')
                self.assertEqual(played, [(stale['revision'] - 1, 0), (result[0]['revision'], 4)])
            finally:
                release_close.set()
                self.assertTrue(state.close())

    def test_state_close_reports_unresolved_blocked_sink_teardown(self):
        play_returned = threading.Event()
        close_entered = threading.Event()
        release_close = threading.Event()

        class Sink:
            def play(self, intent):
                play_returned.set()

            def close(self):
                close_entered.set()
                release_close.wait(2)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(play_returned.wait(1), 'fake sink did not complete play startup')
                self.assertFalse(state.close(), 'close claimed success while sink teardown was blocked')
                self.assertTrue(close_entered.is_set(), 'worker did not enter sink teardown')
                snapshot = state.snapshot()
                self.assertTrue(state.closed)
                self.assertEqual(snapshot['audio_error'], 'audio_teardown_unresolved')
            finally:
                release_close.set()
                if not state.closed:
                    state.close()
                self.assertTrue(state._audio_worker.join(2), 'fake worker did not exit after teardown release')

    def test_state_close_is_idempotent_after_clean_worker_shutdown(self):
        close_calls = []

        class Sink:
            def play(self, intent):
                pass

            def close(self):
                close_calls.append(True)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                deadline = time.monotonic() + 1
                while not state.snapshot()['audio_command_accepted'] and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertTrue(state.snapshot()['audio_command_accepted'])
                self.assertTrue(state.close())
                self.assertTrue(state.close())
                self.assertEqual(len(close_calls), 1)
            finally:
                if not state.closed:
                    state.close()

    def test_latest_intent_during_sink_close_replaces_stale_pending_play(self):
        first_started = threading.Event()
        close_entered = threading.Event()
        release_close = threading.Event()
        latest_started = threading.Event()
        played, factories, published = [], [], []

        class Sink:
            def __init__(self, index):
                self.index = index

            def play(self, intent):
                played.append(intent.revision)
                if self.index == 1:
                    first_started.set()
                    intent.cancel.wait(2)
                elif self.index == 2:
                    latest_started.set()
                    intent.cancel.wait(2)

            def close(self):
                if self.index == 1:
                    close_entered.set()
                    if not release_close.wait(2):
                        raise TimeoutError('close gate')

        def factory():
            factories.append(len(factories) + 1)
            return Sink(factories[-1])

        worker = StateAudioWorker(threading.RLock(), factory,
                                  lambda intent, running, error: published.append(intent.revision))
        first = PlaybackIntent(1, 1, 'movie', 0, 0, True)
        stale = PlaybackIntent(2, 1, 'movie', 0, 1, True)
        middle = PlaybackIntent(3, 1, 'movie', 0, 2, True)
        latest = PlaybackIntent(4, 1, 'movie', 0, 3, True)
        try:
            worker.submit(first)
            self.assertTrue(first_started.wait(1), 'first sink did not start')
            worker.submit(stale)
            self.assertTrue(close_entered.wait(1), 'old sink did not enter close')

            worker.submit(middle)
            worker.submit(latest)
            self.assertTrue(stale.cancel.is_set())
            self.assertTrue(middle.cancel.is_set())
            self.assertFalse(latest.cancel.is_set())

            release_close.set()
            self.assertTrue(latest_started.wait(1), 'latest pending play was not dispatched')
            self.assertEqual(played, [1, 4])
            self.assertEqual(factories, [1, 2])
        finally:
            release_close.set()
            worker.request_close()
            self.assertTrue(worker.join(2))
        self.assertEqual(published, [])

    def test_snapshot_uses_cached_worker_health_without_blocking_sink_probe(self):
        entered, probe_entered = threading.Event(), threading.Event()

        class Sink:
            def play(self, intent):
                entered.set()
                intent.cancel.wait(2)

            def snapshot(self):
                probe_entered.set()
                threading.Event().wait(2)
                return dict(position=0, audio_process_running=True, reference_clock_valid=True)

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(entered.wait(1), 'fake sink did not enter play')

                completed = threading.Event()
                result = []

                def take_snapshot():
                    result.append(state.snapshot())
                    completed.set()

                request = threading.Thread(target=take_snapshot)
                request.start()
                try:
                    self.assertTrue(completed.wait(.5), 'snapshot waited on sink/backend status')
                    self.assertFalse(probe_entered.is_set(), 'snapshot called the sink status probe')
                    self.assertEqual(result[0]['revision'], state.revision)
                    self.assertFalse(result[0]['audio_process_running'])
                    self.assertFalse(result[0]['reference_clock_valid'])
                finally:
                    state.update({'playing': False})
                    request.join(1)
                    self.assertFalse(request.is_alive())
            finally:
                self.assertTrue(state.close())

    def test_preload_recovery_requires_fresh_play_and_reuses_valid_selection(self):
        started, restarted = threading.Event(), threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                started.set()
                if len(intents) == 2:
                    restarted.set()
                intent.cancel.wait(2)

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.write_bytes(b'fake media identity fixture')
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                state.tokens.update(('first', 'second'))
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media, 'preload_required': True})
                state.selected_audio_stream = 0
                state._selected_audio_source = (movie, state.library.file_signature(movie.stat()))
                identity = state.library.identity(media)
                ready = dict(mode='ready', media_id=media, epoch=selected['preload_epoch'],
                             size=identity['size'], sha256=identity['sha256'])

                for token in ('first', 'second'):
                    state.preload(token, ready)
                    state.readiness(token, {'capability': 'seek_landing_v1'})

                pending = state.update({'playing': True})
                self.assertTrue(pending['seek_barrier'])
                barrier = state.seek_barrier.copy()
                ack = dict(capability='seek_landing_v1', token=barrier['token'], epoch=barrier['epoch'],
                           target_seconds=barrier['target_seconds'], landed_pts_seconds=0)
                state.readiness('first', ack)
                active = state.readiness('second', ack)
                self.assertTrue(active['playing'])
                self.assertTrue(started.wait(1), 'initial play did not reach fake worker')
                first_intent = intents[0]
                self.assertEqual((first_intent.stream_index, first_intent.media_id), (0, media))

                state.preload('first', dict(mode='pending', media_id=media, epoch=selected['preload_epoch']))
                held = state.snapshot()
                self.assertFalse(held['playing'])
                self.assertTrue(first_intent.cancel.is_set())
                held_revision = held['revision']

                state.preload('first', ready)
                recovered = state.preload('second', ready)
                self.assertTrue(recovered['preload_ready'])
                self.assertFalse(recovered['playing'])
                self.assertEqual(recovered['revision'], held_revision)
                self.assertEqual(len(intents), 1, 'preload readiness implicitly restarted playback')

                state.readiness('first', {'capability': 'seek_landing_v1'})
                state.readiness('second', {'capability': 'seek_landing_v1'})
                fresh_play = state.update({'playing': True, 'expected_revision': held_revision})
                self.assertFalse(fresh_play['playing'])
                barrier = state.seek_barrier.copy()
                self.assertGreater(barrier['epoch'], ack['epoch'])
                ack = dict(capability='seek_landing_v1', token=barrier['token'], epoch=barrier['epoch'],
                           target_seconds=barrier['target_seconds'], landed_pts_seconds=barrier['target_seconds'])
                state.readiness('first', ack)
                released = state.readiness('second', ack)
                self.assertTrue(released['playing'])
                self.assertTrue(restarted.wait(1), 'fresh play did not reach fake worker')
                self.assertEqual(len(intents), 2)
                self.assertGreater(intents[1].revision, first_intent.revision)
                self.assertEqual((intents[1].stream_index, intents[1].media_id), (0, media))
            finally:
                self.assertTrue(state.close())

    def test_preload_hold_cancels_inflight_worker_play_and_stays_paused(self):
        entered = threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                entered.set()
                intent.cancel.wait(2)

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(entered.wait(1), 'fake worker did not enter play')
                state._preload_hold()
                self.assertTrue(intents[0].cancel.is_set())
                self.assertFalse(state.playing)
                self.assertGreater(state.revision, intents[0].revision)
                self.assertFalse(state.snapshot()['audio_process_running'])
            finally:
                self.assertTrue(state.close())

    def test_seek_barrier_release_dispatches_only_committed_worker_revision(self):
        entered = threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                entered.set()

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                state.tokens.update(('first', 'second'))
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media, 'readiness_required': True})
                for token in ('first', 'second'):
                    state.readiness(token, {'capability': 'seek_landing_v1'})
                with state.lock:
                    state.audio_error = 'audio_process_stopped'
                pending = state.update({'position': 4.5, 'playing': True})
                self.assertFalse(pending['playing'])
                self.assertEqual(pending['audio_error'], 'audio_process_stopped',
                                 'blocked Play must retain the prior error')
                self.assertIsNotNone(state.seek_barrier)
                barrier = state.seek_barrier.copy()
                ack = dict(capability='seek_landing_v1', token=barrier['token'], epoch=barrier['epoch'],
                           target_seconds=barrier['target_seconds'], landed_pts_seconds=4.5)
                state.readiness('first', ack)
                released = state.readiness('second', ack)
                self.assertTrue(released['playing'])
                self.assertIsNone(released['audio_error'],
                                  'effective barrier release must clear the prior error')
                self.assertEqual(released['revision'], pending['revision'] + 1)
                self.assertTrue(entered.wait(1), 'barrier release was not dispatched to worker')
                self.assertEqual(len(intents), 1)
                self.assertEqual((intents[0].revision, intents[0].media_generation,
                                  intents[0].media_id, intents[0].position, intents[0].playing),
                                 (released['revision'], selected['media_generation'], media, 4.5, True))
            finally:
                self.assertTrue(state.close())

    def exercise(self, blocked_stage):
        entered, release, published = (threading.Event() for _ in range(3))
        factories, played, results = [], [], []

        def gate():
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test gate')

        class Sink:
            def play(self, intent):
                played.append(intent.revision)
                if blocked_stage == 'error_close':
                    raise OSError('fake failure')

            def close(self):
                if blocked_stage == 'error_close':
                    gate()
                    raise OSError('fake teardown failure')

        def factory():
            factories.append(1)
            if blocked_stage == 'factory':
                gate()
            return Sink()

        def publish(intent, running, error):
            results.append((intent.revision, running, error))
            published.set()

        worker = StateAudioWorker(threading.RLock(), factory, publish)
        first = PlaybackIntent(1, 1, 'movie', 2, 0, True)
        try:
            worker.submit(first)
            self.assertTrue(entered.wait(1), 'backend did not reach test gate')
            worker.submit(PlaybackIntent(2, 1, 'movie', 2, 10, True))
            worker.submit(PlaybackIntent(3, 1, 'movie', 2, 10, False))
            self.assertTrue(first.cancel.is_set())
            self.assertFalse(published.is_set())
            release.set()
            self.assertTrue(published.wait(1))
            self.assertEqual(factories, [1])
            self.assertEqual(played, [] if blocked_stage == 'factory' else [1])
            self.assertEqual(results, [(3, False, None if blocked_stage == 'factory'
                                        else 'audio_teardown_unresolved')])
        finally:
            release.set()
            worker.request_close()
            self.assertEqual(worker.join(2), blocked_stage == 'factory')

    def test_blocked_factory_does_not_hold_reservation_lock(self):
        self.exercise('factory')

    def test_blocked_error_teardown_quarantines_without_replacement(self):
        self.exercise('error_close')

    def test_only_current_exit_pauses_and_reports_error(self):
        class Sink:
            def play(self, intent):
                started.append(intent)
                ready.set()

            def close(self):
                pass

        started, ready = [], threading.Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(ready.wait(1))
                first = started[-1]
                ready.clear()
                latest = state.update({'position': 5})
                self.assertTrue(ready.wait(1))
                self.assertFalse(state._report_audio_exit(first, None))
                self.assertTrue(state.snapshot()['playing'])
                self.assertTrue(state._report_audio_exit(started[-1]))
                self.assertFalse(state._report_audio_exit(started[-1]))
                snapshot = state.snapshot()
                self.assertFalse(snapshot['playing'])
                self.assertFalse(snapshot['audio_process_running'])
                self.assertEqual(snapshot['audio_error'], 'audio_process_stopped')
                self.assertEqual(snapshot['revision'], latest['revision'] + 1)
            finally:
                self.assertTrue(state.close())

    def test_clean_eof_pauses_without_error_and_unknown_error_is_sanitized(self):
        started = []
        ready = threading.Event()

        class Sink:
            def play(self, intent):
                started.append(intent)
                ready.set()

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media, 'playing': True})
                self.assertTrue(ready.wait(1), 'fake sink did not receive play intent')
                first = started[-1]
                before = state.snapshot()['revision']
                self.assertTrue(state._report_audio_exit(first, None))
                eof = state.snapshot()
                self.assertFalse(eof['playing'])
                self.assertIsNone(eof['audio_error'])
                self.assertEqual(eof['revision'], before + 1)

                ready.clear()
                state.update({'playing': True})
                self.assertTrue(ready.wait(1), 'replacement play intent did not arrive')
                self.assertTrue(state._report_audio_exit(started[-1], 'private exception detail'))
                failed = state.snapshot()
                self.assertFalse(failed['playing'])
                self.assertEqual(failed['audio_error'], 'audio_unavailable')
            finally:
                self.assertTrue(state.close())

    def test_progress_and_exit_are_fenced_after_media_replacement(self):
        started = threading.Event()
        intents = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                started.set()

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            first_path, second_path = root / 'one.mkv', root / 'two.mkv'
            first_path.touch()
            second_path.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                first_id = state.library.entry(root, first_path)['id']
                second_id = state.library.entry(root, second_path)['id']
                state.update({'media_id': first_id, 'playing': True})
                self.assertTrue(started.wait(1), 'initial intent did not reach fake sink')
                old = intents[-1]
                self.assertTrue(state._report_audio_progress(old))
                self.assertTrue(state.snapshot()['audio_process_running'])

                state.update({'media_id': second_id, 'playing': True})
                self.assertFalse(state._report_audio_progress(old))
                self.assertFalse(state._report_audio_exit(old))
                snapshot = state.snapshot()
                self.assertEqual(snapshot['media_id'], second_id)
                self.assertTrue(snapshot['playing'])
                self.assertFalse(snapshot['audio_process_running'])
                self.assertEqual(snapshot['revision'], old.revision + 1)
            finally:
                self.assertTrue(state.close())

    def test_selected_stream_index_is_captured_in_worker_intent(self):
        started = threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                started.set()

            def close(self):
                pass

        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'movie.mkv'
            movie.touch()
            state = State([root], b'x' * 32)
            state._install_test_audio_worker(Sink)
            try:
                media = state.library.entry(root, movie)['id']
                state.update({'media_id': media})
                with state.lock:
                    state.selected_audio_stream = 7
                    state._selected_audio_source = (
                        movie, state.library.file_signature(movie.stat()))
                state.update({'playing': True})
                self.assertTrue(started.wait(1), 'selected-stream intent did not reach fake sink')
                self.assertEqual(intents[-1].stream_index, 7)
                self.assertEqual(intents[-1].media_id, media)
            finally:
                self.assertTrue(state.close())
