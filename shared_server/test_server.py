import http.client
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import socket
import shutil
import sys
import wave

from server import create_server
from audio_clock_sync import (
    estimate_clock_exchange,
    select_roster_clock_estimates_server_time,
)
from pcm_stream import PCMStreamError
from pcm_worker_sink import PCMWorkerSink
from audio_process import isolated_worker_sink


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'source'
        self.root.mkdir()
        (self.root / 'movie.mp4').write_bytes(b'0123456789')
        (self.root / 'folder').mkdir()
        self.other = Path(self.temp.name) / 'other'
        self.other.mkdir()
        (self.other / 'second.txt').write_bytes(b'other')
        self.server = create_server('127.0.0.1', 0, [self.root, self.other], b'k' * 32)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.token = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        headers = dict(headers or {})
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if body is not None:
            body = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def pair(self):
        code = self.server.state.new_code()
        status, _, payload = self.request('POST', '/api/v1/pair', {'code': code, 'client_name': 'test'})
        self.assertEqual(status, 200)
        self.token = json.loads(payload)['token']
        return code

    def test_paused_seek_survives_unrelated_revision_but_not_new_target(self):
        self.pair()
        media = self.movie_id()
        state = self.server.state
        selected = state.update({'media_id': media})
        seek = state.control_update(self.token, {'position': 1.1, 'command_id': 'short-seek',
                                                'expected_revision': selected['revision'],
                                                'expected_media_generation': selected['media_generation']})
        same_target = state.update({'playing': False})
        self.assertGreater(same_target['revision'], seek['revision'])
        self.assertEqual(same_target['paused_seek_revision'], seek['revision'])
        self.assertEqual(same_target['position'], 1.1)
        self.assertIsNone(state.update({'position': 2})['paused_seek_revision'])

    def test_two_paired_clients_share_selection_and_seek_in_both_directions(self):
        self.pair()
        first = self.token
        movie = self.movie_id()
        second_movie = self.server.state.library.entry(self.other, self.other / 'second.txt')['id']
        self.pair()
        second = self.token
        self.assertNotEqual(first, second)
        revision = 0
        for writer, reader, media, target in ((first, second, movie, 12),
                                                (second, first, second_movie, 4)):
            self.token = writer
            for update in ({'media_id': media, 'position': 0, 'playing': False}, {'position': target}):
                self.token = writer
                command = dict(update, expected_revision=revision, command_id=f'gesture-{revision % 2}')
                if 'media_id' not in update:
                    command['expected_media_generation'] = observed['media_generation']
                status, _, payload = self.request('POST', '/api/v1/session', command)
                self.assertEqual(status, 200)
                committed = json.loads(payload)
                revision += 1
                self.assertFalse(committed['command_replayed'])
                self.assertEqual(committed['paused_seek_revision'], revision if 'media_id' not in update else None)
                status, _, payload = self.request('POST', '/api/v1/session', command)
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(payload)['command_replayed'])
                self.assertEqual(json.loads(payload)['revision'], revision)
                self.assertEqual(self.request('POST', '/api/v1/session',
                                              dict(command, playing=True))[0], 409)
                self.token = reader
                self.assertEqual(self.request('POST', '/api/v1/session',
                                              {'position': 99, 'expected_revision': revision - 1})[0], 409)
                status, _, payload = self.request('GET', '/api/v1/session')
                self.assertEqual(status, 200)
                observed = json.loads(payload)
                for field in ('revision', 'media_generation', 'media_id', 'position', 'playing'):
                    self.assertEqual(observed[field], committed[field])
                self.assertEqual(observed['revision'], revision)
            self.assertEqual(observed['media_id'], media)
            self.assertEqual(observed['position'], target)
            self.assertFalse(observed['playing'])
        self.token = first
        status, _, payload = self.request('POST', '/api/v1/session',
                                          {'position': 99, 'expected_revision': revision,
                                           'expected_media_generation': observed['media_generation'] - 1,
                                           'command_id': 'old-movie-seek'})
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(payload)['error'], 'stale_media')
        status, _, payload = self.request('POST', '/api/v1/session',
                                          {'media_id': movie, 'position': 0, 'playing': False,
                                           'expected_revision': 0, 'command_id': 'gesture-0'})
        self.assertEqual(status, 200)
        replay = json.loads(payload)
        self.assertEqual((replay['command_revision'], replay['revision'], replay['media_id']),
                         (1, revision, second_movie))

    def test_simultaneous_two_client_selections_and_seeks_have_one_winner(self):
        self.pair()
        first = self.token
        first_media = self.movie_id()
        second_media = self.server.state.library.entry(
            self.other, self.other / 'second.txt')['id']
        self.pair()
        second = self.token

        def send(token, body):
            conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            try:
                conn.request('POST', '/api/v1/session', json.dumps(body), {
                    'Authorization': 'Bearer ' + token,
                    'Content-Type': 'application/json',
                })
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        def race(requests):
            gate = threading.Barrier(len(requests))
            results = {}

            def submit(name, token, body):
                gate.wait(timeout=2)
                results[name] = send(token, body)

            workers = [threading.Thread(target=submit, args=(name, token, body))
                       for name, token, body in requests]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(3)
                self.assertFalse(worker.is_alive(), 'competing client request did not finish')
            return results

        selections = race((
            ('first', first, {'media_id': first_media, 'position': 0, 'playing': False,
                              'expected_revision': 0, 'command_id': 'select-first'}),
            ('second', second, {'media_id': second_media, 'position': 0, 'playing': False,
                                'expected_revision': 0, 'command_id': 'select-second'}),
        ))
        self.assertEqual(sorted(status for status, _ in selections.values()), [200, 409])
        selection_name = next(name for name, (status, _) in selections.items() if status == 200)
        selected = selections[selection_name][1]
        winner_media = first_media if selection_name == 'first' else second_media
        self.assertEqual(selected['media_id'], winner_media)
        self.assertEqual(selected['revision'], 1)

        seeks = race((
            ('first', first, {'position': 11, 'expected_revision': selected['revision'],
                              'expected_media_generation': selected['media_generation'],
                              'command_id': 'seek-first'}),
            ('second', second, {'position': 23, 'expected_revision': selected['revision'],
                                'expected_media_generation': selected['media_generation'],
                                'command_id': 'seek-second'}),
        ))
        self.assertEqual(sorted(status for status, _ in seeks.values()), [200, 409])
        seek_name = next(name for name, (status, _) in seeks.items() if status == 200)
        sought = seeks[seek_name][1]
        expected_position = 11 if seek_name == 'first' else 23
        self.assertEqual(sought['position'], expected_position)
        self.assertEqual(sought['revision'], 2)

        status, _, payload = self.request('GET', '/api/v1/session')
        self.assertEqual(status, 200)
        committed = json.loads(payload)
        self.assertEqual((committed['revision'], committed['media_id'], committed['position']),
                         (2, winner_media, expected_position))

    def test_participant_leave_pauses_held_worker_and_rejects_late_callbacks(self):
        play_entered, release_play, callbacks_done = (
            threading.Event(), threading.Event(), threading.Event())
        callback_results = []
        intents = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                play_entered.set()
                if not release_play.wait(2):
                    raise TimeoutError('test play gate timed out')
                callback_results.extend((server.state._report_audio_progress(intent),
                                         server.state._report_audio_exit(
                                             intent, 'private late participant-leave failure')))
                callbacks_done.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            participant = self.token
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            started = json.loads(payload)
            self.assertTrue(play_entered.wait(1), 'fake worker did not enter held play')

            before = time.monotonic()
            status, _, payload = self.request('POST', '/api/v1/participant/leave', {})
            self.assertEqual(status, 200, payload)
            left = json.loads(payload)
            self.assertLess(time.monotonic() - before, 1)
            self.assertTrue(left['left'])
            self.assertFalse(left['playing'])
            self.assertGreater(left['revision'], started['revision'])
            self.assertFalse(server.state.authorized(participant))
            self.assertTrue(intents[0].cancel.is_set())
            paused_revision = left['revision']
            paused = server.state.snapshot()
            self.assertFalse(paused['playing'])
            self.assertFalse(paused['audio_process_running'])
            self.assertFalse(paused['audio_command_accepted'])

            release_play.set()
            self.assertTrue(callbacks_done.wait(1), 'late callbacks did not complete')
            final = server.state.snapshot()
            self.assertEqual(callback_results, [False, False])
            self.assertEqual(final['revision'], paused_revision)
            self.assertFalse(final['playing'])
            self.assertFalse(final['audio_process_running'])
            self.assertFalse(final['audio_command_accepted'])
            self.assertIsNone(final['audio_error'])
            self.assertNotIn('private late participant-leave failure', json.dumps(final))
        finally:
            release_play.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_two_controllers_racing_same_revision_have_one_winner_and_safe_retry(self):
        self.pair()
        first = self.token
        media = self.movie_id()
        selected = self.server.state.update({'media_id': media})
        self.pair()
        second = self.token
        start = threading.Barrier(3)
        results = {}

        def submit(name, token, position):
            connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            command = {'position': position, 'playing': False,
                       'expected_revision': selected['revision'], 'expected_media_generation': selected['media_generation'],
                       'command_id': name}
            try:
                start.wait(2)
                connection.request('POST', '/api/v1/session', json.dumps(command),
                                   {'Authorization': 'Bearer ' + token,
                                    'Content-Type': 'application/json'})
                response = connection.getresponse()
                results[name] = (response.status, json.loads(response.read()))
            except Exception as exc:
                results[name] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=submit, args=('left', first, 3.0)),
                   threading.Thread(target=submit, args=('right', second, 7.0))]
        for thread in threads:
            thread.start()
        start.wait(2)
        for thread in threads:
            thread.join(3)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertTrue(all(not isinstance(result, Exception) for result in results.values()), results)
        winners = [(name, result) for name, result in results.items() if result[0] == 200]
        losers = [(name, result) for name, result in results.items() if result[0] == 409]
        self.assertEqual((len(winners), len(losers)), (1, 1), results)
        winner_name, (status, committed) = winners[0]
        loser_name, _ = losers[0]
        self.assertEqual(committed['position'], 3.0 if winner_name == 'left' else 7.0)
        self.assertEqual(committed['revision'], selected['revision'] + 1)
        current = self.server.state.snapshot()
        self.assertEqual(current['revision'], committed['revision'])
        self.assertEqual(current['position'], committed['position'])

        winner_token = first if winner_name == 'left' else second
        loser_token = first if loser_name == 'left' else second
        self.token = winner_token
        retry = {'position': committed['position'], 'playing': False,
                 'expected_revision': selected['revision'],
                 'expected_media_generation': selected['media_generation'],
                 'command_id': winner_name}
        status, _, payload = self.request('POST', '/api/v1/session', retry,
                                          {'Authorization': 'Bearer ' + winner_token})
        self.assertEqual(status, 200)
        replay = json.loads(payload)
        self.assertTrue(replay['command_replayed'])
        self.assertEqual((replay['command_revision'], replay['revision']),
                         (committed['revision'], committed['revision']))

        followup = {'position': 11.0, 'playing': False,
                    'expected_revision': committed['revision'],
                    'expected_media_generation': selected['media_generation'],
                    'command_id': loser_name + '-followup'}
        self.token = loser_token
        status, _, payload = self.request('POST', '/api/v1/session', followup)
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload)['position'], 11.0)

    def test_audio_tracks_requires_local_control_and_current_revision(self):
        from audio_streams import parse_audio_streams

        self.pair()
        endpoint = '/api/v1/session/audio-tracks'
        status, _, payload = self.request('POST', '/api/v1/session', {'media_id': self.movie_id()})
        self.assertEqual(status, 200)
        current = json.loads(payload)
        self.assertEqual(self.request('GET', endpoint)[0], 403)
        self.token = self.server.state.join_local_control()
        self.assertIsNotNone(self.token)
        tracks = parse_audio_streams({'streams': [{'index': 4, 'codec_type': 'audio'}]})
        with patch('server.probe_audio_streams', return_value=tracks) as probe:
            self.assertEqual(self.request('GET', endpoint, headers={'Origin': 'http://localhost'})[0], 403)
            probe.assert_not_called()
            status, _, payload = self.request('GET', endpoint)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload)['streams'][0]['index'], 4)
            selection = dict(media_id=current['media_id'], media_generation=current['media_generation'],
                             expected_revision=current['revision'], stream_index=4)
            status, _, payload = self.request('POST', endpoint, selection)
            self.assertEqual(status, 200)
            result = json.loads(payload)
            self.assertEqual(result['selected_audio_stream'], 4)
            self.assertFalse(result['audio_enabled'])
            self.assertEqual(self.request('POST', endpoint, selection)[0], 409)

    def test_http_selected_source_index_reaches_fake_playback_intent(self):
        from audio_streams import parse_audio_streams

        started = threading.Event()
        intents = []

        class Sink:
            def play(self, intent):
                intents.append(intent)
                started.set()

            def close(self):
                pass

        state = self.server.state
        state._install_test_audio_worker(Sink)
        self.pair()
        media = self.movie_id()
        status, _, payload = self.request('POST', '/api/v1/session', {'media_id': media})
        self.assertEqual(status, 200, payload)
        session = json.loads(payload)
        self.token = state.join_local_control()
        self.assertIsNotNone(self.token)
        streams = parse_audio_streams({'streams': [
            {'index': 1, 'codec_type': 'video'},
            {'index': 2, 'codec_type': 'audio', 'codec_name': 'ac3'},
            {'index': 5, 'codec_type': 'audio', 'codec_name': 'aac'},
        ]})

        with patch('server.probe_audio_streams', return_value=streams) as probe:
            status, _, payload = self.request('GET', '/api/v1/session/audio-tracks')
            self.assertEqual(status, 200, payload)
            tracks = json.loads(payload)
            self.assertEqual([item['index'] for item in tracks['streams']], [2, 5])
            selection = dict(media_id=media, media_generation=session['media_generation'],
                             expected_revision=tracks['revision'], stream_index=5)
            status, _, payload = self.request('POST', '/api/v1/session/audio-tracks', selection)
            self.assertEqual(status, 200, payload)
            self.assertEqual(json.loads(payload)['selected_audio_stream'], 5)
            self.assertEqual(probe.call_count, 2)  # list and explicit-selection requests each probe

        status, _, payload = self.request('POST', '/api/v1/session', {'playing': True})
        self.assertEqual(status, 200, payload)
        self.assertTrue(started.wait(1), 'HTTP playback command did not reach fake sink')
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].media_id, media)
        self.assertEqual(intents[0].stream_index, 5)
        self.assertTrue(intents[0].playing)
        snapshot = state.snapshot()
        self.assertTrue(snapshot['playing'])
        self.assertFalse(snapshot['audio_enabled'])

    def test_readiness_lease_expiry_pauses_through_loopback(self):
        self.pair()
        token = self.token
        media = self.movie_id()
        state = self.server.state
        with state.lock:
            state.media_id = media
            state.media_name = 'movie.mp4'
            state.readiness_required = True
            state.playing = True
            state.anchor = time.monotonic()
            state.revision += 1
            state.tokens.add(token)
            state.readiness_clients[token] = time.monotonic() + 60
            state._sync_readiness_watchdog()
            state.readiness_clients[token] = time.monotonic() - 1
        state._readiness_tick(state._readiness_watchdog_generation)
        status, _, payload = self.request('GET', '/api/v1/session')
        self.assertEqual(status, 200)
        snapshot = json.loads(payload)
        self.assertFalse(snapshot['playing'])
        self.assertEqual(snapshot['seek_barrier_error'], 'seek_readiness_timeout')

    def test_late_readiness_heartbeat_is_rejected_through_loopback(self):
        self.pair()
        token = self.token
        state = self.server.state
        media = self.movie_id()
        with state.lock:
            state.media_id = media
            state.media_name = 'movie.mp4'
            state.readiness_required = True
            state.playing = True
            state.anchor = time.monotonic()
            state.revision += 1
            state.readiness_clients[token] = time.monotonic() - 1
            state._sync_readiness_watchdog()
        status, _, payload = self.request('POST', '/api/v1/readiness',
                                          {'capability': 'seek_landing_v1'})
        self.assertEqual(status, 409, payload)
        self.assertEqual(json.loads(payload), {'error': 'readiness_lease_expired'})
        self.assertFalse(state.snapshot()['playing'])
        self.assertLessEqual(state.readiness_clients[token], time.monotonic())

    def test_pairing_during_readiness_session_pauses_before_roster_change(self):
        self.pair()
        state = self.server.state
        with state.lock:
            state.readiness_required = True
            state.playing = True
            state.anchor = time.monotonic()
            state.revision += 1
            state._sync_readiness_watchdog()
        code = state.new_code()
        status, _, payload = self.request('POST', '/api/v1/pair',
                                          {'code': code, 'client_name': 'joining'})
        self.assertEqual(status, 200, payload)
        self.assertFalse(json.loads(payload)['token'] in (None, ''))
        self.assertFalse(state.snapshot()['playing'])
        self.assertIsNone(state.readiness_timer)

        with state.lock:
            state.playing = True
            state.seek_barrier = dict(epoch=1, token='pending', target_seconds=0.0,
                                      required={self.token}, ready=set(), deadline=time.monotonic() + 10)
            state._sync_readiness_watchdog()
        code = state.new_code()
        status, _, payload = self.request('POST', '/api/v1/pair',
                                          {'code': code, 'client_name': 'joining-again'})
        self.assertEqual(status, 200, payload)
        self.assertFalse(state.snapshot()['playing'])
        self.assertIsNone(state.seek_barrier)

    def test_pairing_does_not_change_legacy_readiness_disabled_playback(self):
        state = self.server.state
        with state.lock:
            state.playing = True
            state.revision += 1
            state._sync_readiness_watchdog()
        code = state.new_code()
        status, _, payload = self.request('POST', '/api/v1/pair',
                                          {'code': code, 'client_name': 'legacy'})
        self.assertEqual(status, 200, payload)
        self.assertTrue(state.snapshot()['playing'])

    def test_no_code_join_during_readiness_playback_pauses_before_roster_change(self):
        state = self.server.state
        state.allow_no_code = True
        self.pair()
        with state.lock:
            state.readiness_required = True
            state.playing = True
            state.anchor = time.monotonic()
            state.revision += 1
            state._sync_readiness_watchdog()
        status, _, payload = self.request('POST', '/api/v1/join', {'client_name': 'joining'})
        self.assertEqual(status, 200, payload)
        self.assertTrue(json.loads(payload)['token'])
        self.assertFalse(state.snapshot()['playing'])
        self.assertIsNone(state.readiness_timer)

    def test_audio_track_probe_failure_is_bounded_over_http(self):
        from audio_probe import AudioProbeError

        play_entered = threading.Event()

        class Sink:
            def play(self, intent):
                play_entered.set()

            def close(self):
                pass

        state = self.server.state
        state._install_test_audio_worker(Sink)
        self.pair()
        media = self.movie_id()
        status, _, payload = self.request(
            'POST', '/api/v1/session', {'media_id': media, 'playing': True})
        self.assertEqual(status, 200)
        session = json.loads(payload)
        self.assertTrue(play_entered.wait(1), 'fake playback did not start')
        before_probe = state.snapshot()
        self.assertTrue(before_probe['playing'])
        self.token = self.server.state.join_local_control()
        private_detail = 'C:\\private\\movie.mkv private-ffprobe-token stderr-driver-detail'
        probe_entered = threading.Event()

        def fail_probe(path):
            probe_entered.set()
            raise AudioProbeError(private_detail)

        with patch('server.probe_audio_streams', side_effect=fail_probe) as probe:
            selection = dict(media_id=media, media_generation=session['media_generation'],
                             expected_revision=session['revision'], stream_index=0)
            status, _, payload = self.request('POST', '/api/v1/session/audio-tracks', selection)

        self.assertTrue(probe_entered.is_set())
        probe.assert_called_once()
        self.assertEqual(status, 503)
        snapshot = json.loads(payload)
        self.assertEqual(snapshot, {'error': 'audio_probe_unavailable'})
        encoded = json.dumps(snapshot)
        self.assertNotIn(private_detail, encoded)
        self.assertNotIn('private-ffprobe-token', encoded)
        current = self.server.state.snapshot()
        self.assertEqual(current['media_id'], media)
        self.assertEqual(current['media_generation'], session['media_generation'])
        self.assertEqual(current['revision'], before_probe['revision'])
        self.assertTrue(current['playing'])
        self.assertIsNone(current['selected_audio_stream'])

    def test_concurrent_audio_track_probe_is_bounded_busy_over_http(self):
        from audio_streams import parse_audio_streams

        self.pair()
        media = self.movie_id()
        status, _, payload = self.request('POST', '/api/v1/session', {'media_id': media})
        self.assertEqual(status, 200)
        self.token = self.server.state.join_local_control()
        self.assertIsNotNone(self.token)
        entered, release = threading.Event(), threading.Event()
        first_results = []

        def delayed_probe(path):
            entered.set()
            if not release.wait(3):
                raise AssertionError('HTTP probe gate timed out')
            return parse_audio_streams({'streams': [{'index': 0, 'codec_type': 'audio'}]})

        def first_request():
            connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            try:
                connection.request('GET', '/api/v1/session/audio-tracks',
                                   headers={'Authorization': 'Bearer ' + self.token})
                response = connection.getresponse()
                first_results.append((response.status, response.read()))
            except Exception as exc:
                first_results.append(exc)
            finally:
                connection.close()

        with patch('server.probe_audio_streams', side_effect=delayed_probe) as probe:
            first = threading.Thread(target=first_request, daemon=True)
            first.start()
            try:
                self.assertTrue(entered.wait(1))
                status, _, payload = self.request('GET', '/api/v1/session/audio-tracks')
                self.assertEqual(status, 503)
                self.assertEqual(json.loads(payload), {'error': 'audio_probe_busy'})
            finally:
                release.set()
                first.join(3)

        self.assertFalse(first.is_alive())
        self.assertEqual(len(first_results), 1)
        self.assertNotIsInstance(first_results[0], Exception)
        first_status, first_payload = first_results[0]
        self.assertEqual(first_status, 200)
        self.assertEqual(json.loads(first_payload)['streams'][0]['index'], 0)
        probe.assert_called_once()

    def test_audio_track_http_selection_rejects_replaced_source(self):
        from audio_streams import parse_audio_streams

        self.pair()
        media = self.movie_id()
        status, _, payload = self.request('POST', '/api/v1/session', {'media_id': media})
        self.assertEqual(status, 200)
        session = json.loads(payload)
        control_token = self.server.state.join_local_control()
        self.assertIsNotNone(control_token)
        selection = dict(media_id=media, media_generation=session['media_generation'],
                         expected_revision=session['revision'], stream_index=0)
        probe_entered, release_probe = threading.Event(), threading.Event()
        results = []
        movie = self.root / 'movie.mp4'

        def delayed_probe(path):
            probe_entered.set()
            if not release_probe.wait(3):
                raise AssertionError('HTTP probe gate timed out')
            return parse_audio_streams({'streams': [{'index': 0, 'codec_type': 'audio'}]})

        def select_over_http():
            connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            try:
                connection.request('POST', '/api/v1/session/audio-tracks', json.dumps(selection),
                                   {'Authorization': 'Bearer ' + control_token,
                                    'Content-Type': 'application/json'})
                response = connection.getresponse()
                results.append((response.status, response.read()))
            except Exception as exc:
                results.append(exc)
            finally:
                connection.close()

        with patch('server.probe_audio_streams', side_effect=delayed_probe):
            worker = threading.Thread(target=select_over_http, daemon=True)
            worker.start()
            try:
                self.assertTrue(probe_entered.wait(1))
                before = movie.stat()
                movie.write_bytes(b'replaced while HTTP probe was blocked')
                self.assertNotEqual(self.server.state.library.file_signature(before),
                                    self.server.state.library.file_signature(movie.stat()))
            finally:
                release_probe.set()
                worker.join(3)

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1)
        self.assertNotIsInstance(results[0], Exception)
        status, body = results[0]
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body), {'error': 'stale_media'})
        snapshot = self.server.state.snapshot()
        self.assertEqual(snapshot['media_id'], media)
        self.assertEqual(snapshot['media_generation'], session['media_generation'])
        self.assertIsNone(snapshot['selected_audio_stream'])

    def test_http_control_stays_responsive_during_blocked_sink_factory(self):
        entered, release, factory_exited = threading.Event(), threading.Event(), threading.Event()
        play_called, sink_closed = threading.Event(), threading.Event()

        class Sink:
            def play(self, intent):
                play_called.set()

            def close(self):
                sink_closed.set()

        def factory():
            entered.set()
            if not release.wait(3):
                raise TimeoutError('fake factory gate timed out')
            factory_exited.set()
            return Sink()

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(factory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            self.assertTrue(entered.wait(1), 'worker did not enter the blocked factory')

            with server.state.lock:
                first_intent = server.state._audio_worker._current
            before = time.monotonic()
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'playing': False})
            self.assertEqual(status, 200, payload)
            paused = json.loads(payload)
            self.assertLess(time.monotonic() - before, .5,
                            'GET and Pause waited for the blocked sink factory')
            self.assertFalse(paused['playing'])
            self.assertTrue(first_intent.cancel.is_set())
            self.assertFalse(play_called.is_set())

            release.set()
            self.assertTrue(factory_exited.wait(1), 'blocked factory did not return')
            self.assertTrue(sink_closed.wait(1), 'cancelled sink was not closed')
            snapshot = server.state.snapshot()
            self.assertEqual(snapshot['revision'], paused['revision'])
            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(play_called.is_set(), 'cancelled intent reached sink playback')
        finally:
            release.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_worker_keeps_requests_responsive_and_fences_late_play(self):
        for action in ('pause', 'seek', 'replace', 'close', 'disconnect', 'overload'):
            with self.subTest(action=action):
                server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
                entered, release, stopped, latest_started = (
                    threading.Event(), threading.Event(), threading.Event(), threading.Event())
                intents = []
                callback_results, callbacks_done = [], threading.Event()

                class Sink:
                    reports_progress = action in ('close', 'disconnect')

                    def play(self, intent):
                        intents.append(intent)
                        if len(intents) > 1:
                            latest_started.set()
                        entered.set()
                        if not release.wait(5):
                            raise TimeoutError('fake sink timed out')
                        if action in ('close', 'disconnect'):
                            category = ('post-close' if action == 'close' else 'post-disconnect')
                            callback_results.extend((server.state._report_audio_progress(intent),
                                                     server.state._report_audio_exit(
                                                         intent, f'private {category} worker failure')))
                            callbacks_done.set()

                    def close(self):
                        stopped.set()

                server.state._install_test_audio_worker(Sink)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                original, self.server = self.server, server
                try:
                    self.pair()
                    media = self.movie_id()
                    other = server.state.library.entry(self.other, self.other / 'second.txt')['id']
                    self.assertEqual(self.request('POST', '/api/v1/session', {'media_id': media, 'playing': True})[0], 200)
                    self.assertTrue(entered.wait(1))
                    before = time.monotonic()
                    if action == 'close':
                        self.assertFalse(server.state.close())
                    else:
                        if action == 'replace':
                            update = {'media_id': other}
                        elif action == 'seek':
                            update = {'position': 5.0}
                        elif action == 'overload':
                            update = None
                        else:
                            update = {'playing': False}
                        if action == 'overload':
                            for position in (2.0, 3.0, 4.0):
                                self.assertEqual(self.request(
                                    'POST', '/api/v1/session', {'position': position})[0], 200)
                        elif action == 'disconnect':
                            connection = http.client.HTTPConnection(
                                '127.0.0.1', server.server_port, timeout=3)
                            connection.request('POST', '/api/v1/session', json.dumps(update),
                                               {'Authorization': 'Bearer ' + self.token,
                                                'Content-Type': 'application/json'})
                            connection.close()
                            self.assertTrue(intents[0].cancel.wait(1),
                                            'disconnected request did not commit its pause')
                        else:
                            self.assertEqual(self.request('POST', '/api/v1/session', update)[0], 200)
                    status, _, payload = self.request('GET', '/api/v1/session')
                    self.assertEqual(status, 200)
                    self.assertLess(time.monotonic() - before, 1)
                    committed = json.loads(payload)
                    self.assertEqual(committed['playing'], action in ('seek', 'overload'))
                    self.assertFalse(committed['audio_process_running'])
                    self.assertEqual(committed['media_id'], other if action == 'replace' else media)
                    if action == 'seek':
                        self.assertGreaterEqual(committed['position'], 5.0)
                    if action == 'overload':
                        self.assertGreaterEqual(committed['position'], 4.0)
                    self.assertTrue(intents[0].cancel.is_set())
                    release.set()
                    self.assertTrue(stopped.wait(1))
                    if action in ('close', 'disconnect'):
                        category = 'post-close' if action == 'close' else 'post-disconnect'
                        self.assertTrue(callbacks_done.wait(1), f'{category} callbacks did not complete')
                        snapshot = server.state.snapshot()
                        self.assertEqual(callback_results, [False, False])
                        self.assertEqual(snapshot['revision'], committed['revision'])
                        self.assertFalse(snapshot['playing'])
                        self.assertFalse(snapshot['audio_process_running'])
                        self.assertEqual(snapshot['audio_error'],
                                         'audio_teardown_unresolved' if action == 'close' else None)
                        self.assertNotIn(f'private {category} worker failure', json.dumps(snapshot))
                    if action in ('seek', 'overload'):
                        self.assertTrue(latest_started.wait(1))
                        self.assertEqual(intents[-1].revision, committed['revision'])
                        self.assertEqual(len(intents), 2, 'intermediate pending play was not coalesced')
                        deadline = time.monotonic() + 1
                        while (not server.state.snapshot()['audio_process_running']
                               and time.monotonic() < deadline):
                            time.sleep(.005)
                    self.assertEqual(server.state.snapshot()['revision'], committed['revision'])
                    self.assertEqual(server.state.snapshot()['audio_process_running'],
                                     action in ('seek', 'overload'))
                finally:
                    release.set()
                    self.server = original
                    server.shutdown()
                    server.server_close()
                    thread.join(2)

    def test_pause_during_failed_sink_teardown_is_bounded_over_http(self):
        close_entered, release_close = threading.Event(), threading.Event()
        private_detail = 'C:\\private\\endpoint-token driver drain detail'
        close_calls = []

        class Sink:
            def play(self, intent):
                return None

            def close(self):
                close_calls.append(True)
                close_entered.set()
                if not release_close.wait(2):
                    raise TimeoutError('test teardown gate timed out')
                raise RuntimeError(private_detail)

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            self.assertTrue(server.state.snapshot()['audio_command_accepted'])

            before = time.monotonic()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'playing': False})
            self.assertEqual(status, 200, payload)
            paused = json.loads(payload)
            self.assertLess(time.monotonic() - before, 1)
            self.assertFalse(paused['playing'])
            self.assertTrue(close_entered.wait(1), 'worker did not enter old-sink teardown')
            self.assertFalse(paused['audio_process_running'])
            self.assertFalse(paused['audio_command_accepted'])

            release_close.set()
            deadline = time.monotonic() + 1
            snapshot = None
            while time.monotonic() < deadline:
                status, _, payload = self.request('GET', '/api/v1/session')
                self.assertEqual(status, 200, payload)
                snapshot = json.loads(payload)
                if snapshot['audio_error'] is not None:
                    break
                time.sleep(.005)

            self.assertEqual(snapshot['revision'], paused['revision'])
            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_teardown_unresolved')
            self.assertNotIn(private_detail, json.dumps(snapshot))
            self.assertEqual(len(close_calls), 1, 'worker retried unresolved sink teardown')
        finally:
            release_close.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_late_worker_progress_and_exit_after_http_pause_are_ignored(self):
        play_entered, release_play, callbacks_done = (
            threading.Event(), threading.Event(), threading.Event())
        callback_results = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                play_entered.set()
                if not release_play.wait(2):
                    raise TimeoutError('test play gate timed out')
                callback_results.extend((server.state._report_audio_progress(intent),
                                         server.state._report_audio_exit(
                                             intent, 'private late worker failure')))
                callbacks_done.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            self.assertTrue(play_entered.wait(1), 'fake worker did not enter held play')

            before = time.monotonic()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'playing': False})
            self.assertEqual(status, 200, payload)
            paused = json.loads(payload)
            self.assertLess(time.monotonic() - before, 1)
            self.assertFalse(paused['playing'])
            self.assertFalse(paused['audio_process_running'])
            self.assertFalse(paused['audio_command_accepted'])

            release_play.set()
            self.assertTrue(callbacks_done.wait(1), 'late fake callbacks did not complete')
            snapshot = server.state.snapshot()
            self.assertEqual(callback_results, [False, False])
            self.assertEqual(snapshot['revision'], paused['revision'])
            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertIsNone(snapshot['audio_error'])
            self.assertNotIn('private late worker failure', json.dumps(snapshot))
        finally:
            release_play.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_late_worker_progress_and_exit_after_http_media_replacement_are_ignored(self):
        play_entered, release_play, callbacks_done = (
            threading.Event(), threading.Event(), threading.Event())
        callback_results = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                play_entered.set()
                if not release_play.wait(2):
                    raise TimeoutError('test play gate timed out')
                callback_results.extend((server.state._report_audio_progress(intent),
                                         server.state._report_audio_exit(
                                             intent, 'private stale-media worker failure')))
                callbacks_done.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            replacement = server.state.library.entry(self.other, self.other / 'second.txt')['id']
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            self.assertTrue(play_entered.wait(1), 'fake worker did not enter held play')

            before = time.monotonic()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': replacement})
            self.assertEqual(status, 200, payload)
            replaced = json.loads(payload)
            self.assertLess(time.monotonic() - before, 1)
            self.assertEqual(replaced['media_id'], replacement)
            self.assertFalse(replaced['playing'])
            self.assertFalse(replaced['audio_process_running'])
            self.assertFalse(replaced['audio_command_accepted'])

            release_play.set()
            self.assertTrue(callbacks_done.wait(1), 'stale-media callbacks did not complete')
            snapshot = server.state.snapshot()
            self.assertEqual(callback_results, [False, False])
            self.assertEqual(snapshot['revision'], replaced['revision'])
            self.assertEqual(snapshot['media_id'], replacement)
            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertIsNone(snapshot['audio_error'])
            self.assertNotIn('private stale-media worker failure', json.dumps(snapshot))
        finally:
            release_play.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_late_worker_progress_and_exit_after_http_seek_are_ignored(self):
        play_entered, release_play, callbacks_done = (
            threading.Event(), threading.Event(), threading.Event())
        replacement_play_entered = threading.Event()
        callback_results = []
        intents = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                if len(intents) == 1:
                    play_entered.set()
                    if not release_play.wait(2):
                        raise TimeoutError('test play gate timed out')
                    callback_results.extend((server.state._report_audio_progress(intent),
                                             server.state._report_audio_exit(
                                                 intent, 'private stale-seek worker failure')))
                    callbacks_done.set()
                else:
                    replacement_play_entered.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            self.assertTrue(play_entered.wait(1), 'fake worker did not enter held play')
            old_intent = intents[0]

            before = time.monotonic()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'position': 5.0})
            self.assertEqual(status, 200, payload)
            sought = json.loads(payload)
            self.assertLess(time.monotonic() - before, 1)
            self.assertEqual(sought['media_id'], media)
            self.assertGreaterEqual(sought['position'], 5.0)
            self.assertLess(sought['position'], 5.1)
            self.assertTrue(sought['playing'])
            self.assertGreater(sought['revision'], old_intent.revision)
            self.assertFalse(sought['audio_process_running'])

            release_play.set()
            self.assertTrue(callbacks_done.wait(1), 'stale-seek callbacks did not complete')
            self.assertTrue(replacement_play_entered.wait(1), 'replacement seek intent did not start')
            snapshot = server.state.snapshot()
            self.assertEqual(callback_results, [False, False])
            self.assertEqual(snapshot['revision'], sought['revision'])
            self.assertEqual(snapshot['media_id'], media)
            self.assertGreaterEqual(snapshot['position'], 5.0)
            self.assertLess(snapshot['position'], 5.1)
            self.assertTrue(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertIsNone(snapshot['audio_error'])
            self.assertNotIn('private stale-seek worker failure', json.dumps(snapshot))
        finally:
            release_play.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_clean_worker_eof_updates_http_once_and_rejects_duplicate_callbacks(self):
        play_entered, release_play, callbacks_done = (
            threading.Event(), threading.Event(), threading.Event())
        callback_results = []
        intents = []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                play_entered.set()
                if not release_play.wait(2):
                    raise TimeoutError('test EOF gate timed out')
                clean_exit = server.state._report_audio_exit(intent, None)
                duplicate_exit = server.state._report_audio_exit(intent, None)
                late_progress = server.state._report_audio_progress(intent)
                callback_results.extend((clean_exit, duplicate_exit, late_progress))
                callbacks_done.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            started = json.loads(payload)
            self.assertTrue(play_entered.wait(1), 'fake worker did not enter play')
            self.assertTrue(started['playing'])

            release_play.set()
            self.assertTrue(callbacks_done.wait(1), 'fake clean EOF callbacks did not complete')
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            ended = json.loads(payload)
            self.assertEqual(callback_results, [True, False, False])
            self.assertEqual(ended['revision'], started['revision'] + 1)
            self.assertEqual(ended['media_id'], media)
            self.assertFalse(ended['playing'])
            self.assertFalse(ended['audio_process_running'])
            self.assertFalse(ended['audio_command_accepted'])
            self.assertIsNone(ended['audio_error'])
        finally:
            release_play.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_late_old_eof_callbacks_do_not_stop_http_restart(self):
        first_play_entered, release_first, eof_committed, release_late = (
            threading.Event(), threading.Event(), threading.Event(), threading.Event())
        second_play_entered, callbacks_done = threading.Event(), threading.Event()
        callback_results, intents = [], []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                if len(intents) == 1:
                    first_play_entered.set()
                    def finish_old_play():
                        if not release_first.wait(2):
                            raise TimeoutError('test first-play gate timed out')
                        callback_results.append(server.state._report_audio_exit(intent, None))
                        eof_committed.set()
                        if not release_late.wait(2):
                            raise TimeoutError('test late-EOF gate timed out')
                        callback_results.extend((server.state._report_audio_exit(intent, None),
                                                 server.state._report_audio_progress(intent)))
                        callbacks_done.set()

                    threading.Thread(target=finish_old_play, daemon=True).start()
                else:
                    second_play_entered.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            first = json.loads(payload)
            self.assertTrue(first_play_entered.wait(1), 'first fake play did not start')

            release_first.set()
            self.assertTrue(eof_committed.wait(1), 'clean EOF was not committed')
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            ended = json.loads(payload)
            self.assertFalse(ended['playing'])
            self.assertIsNone(ended['audio_error'])
            self.assertEqual(ended['revision'], first['revision'] + 1)

            status, _, payload = self.request(
                'POST', '/api/v1/session', {'playing': True})
            self.assertEqual(status, 200, payload)
            restarted = json.loads(payload)
            self.assertTrue(restarted['playing'])
            self.assertGreater(restarted['revision'], ended['revision'])
            self.assertTrue(second_play_entered.wait(1), 'replacement fake play did not start')
            current_revision = server.state.snapshot()['revision']

            release_late.set()
            self.assertTrue(callbacks_done.wait(1), 'late callbacks from completed play did not finish')
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            current = json.loads(payload)
            self.assertEqual(callback_results, [True, False, False])
            self.assertEqual(current['revision'], current_revision)
            self.assertEqual(current['media_id'], media)
            self.assertTrue(current['playing'])
            self.assertFalse(current['audio_process_running'])
            self.assertIsNone(current['audio_error'])
        finally:
            release_first.set()
            release_late.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_late_old_error_callbacks_do_not_stop_http_restart(self):
        first_play_entered, release_first, error_committed, release_late = (
            threading.Event(), threading.Event(), threading.Event(), threading.Event())
        second_play_entered, callbacks_done = threading.Event(), threading.Event()
        callback_results, intents = [], []

        class Sink:
            reports_progress = True

            def play(self, intent):
                intents.append(intent)
                if len(intents) == 1:
                    first_play_entered.set()

                    def fail_old_play():
                        if not release_first.wait(2):
                            raise TimeoutError('test first-error gate timed out')
                        callback_results.append(server.state._report_audio_exit(
                            intent, 'audio_process_stopped'))
                        error_committed.set()
                        if not release_late.wait(2):
                            raise TimeoutError('test late-error gate timed out')
                        callback_results.extend((server.state._report_audio_exit(
                                                     intent, 'private stale worker error'),
                                                 server.state._report_audio_progress(intent)))
                        callbacks_done.set()

                    threading.Thread(target=fail_old_play, daemon=True).start()
                else:
                    second_play_entered.set()

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200, payload)
            first = json.loads(payload)
            self.assertTrue(first_play_entered.wait(1), 'first fake play did not start')

            release_first.set()
            self.assertTrue(error_committed.wait(1), 'fake worker error was not committed')
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            failed = json.loads(payload)
            self.assertFalse(failed['playing'])
            self.assertFalse(failed['audio_process_running'])
            self.assertEqual(failed['audio_error'], 'audio_process_stopped')
            self.assertEqual(failed['revision'], first['revision'] + 1)

            status, _, payload = self.request(
                'POST', '/api/v1/session', {'playing': True})
            self.assertEqual(status, 200, payload)
            restarted = json.loads(payload)
            self.assertTrue(restarted['playing'])
            self.assertIsNone(restarted['audio_error'])
            self.assertGreater(restarted['revision'], failed['revision'])
            self.assertTrue(second_play_entered.wait(1), 'replacement fake play did not start')
            current_revision = server.state.snapshot()['revision']

            release_late.set()
            self.assertTrue(callbacks_done.wait(1), 'late callbacks from failed play did not finish')
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(status, 200, payload)
            current = json.loads(payload)
            self.assertEqual(callback_results, [True, False, False])
            self.assertEqual(current['revision'], current_revision)
            self.assertEqual(current['media_id'], media)
            self.assertTrue(current['playing'])
            self.assertFalse(current['audio_process_running'])
            self.assertIsNone(current['audio_error'])
            self.assertNotIn('private stale worker error', json.dumps(current))
        finally:
            release_first.set()
            release_late.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_pcm_startup_timeout_fails_closed_over_http(self):
        from pcm_worker_sink import PCMWorkerSink

        consumer_threads = []
        decode_calls = []
        original_start = threading.Thread.start

        def defer_pcm_consumer_start(target):
            if target.name == 'movie-pcm-consumer':
                consumer_threads.append(target)
                return
            return original_start(target)

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)

        def factory():
            return PCMWorkerSink(lambda intent: 'test-only-fixture', None,
                                 server.state._report_audio_exit,
                                 decode=lambda *args: decode_calls.append(args),
                                 startup_timeout=.02)

        server.state._install_test_audio_worker(factory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_server, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            with patch.object(threading.Thread, 'start', new=defer_pcm_consumer_start):
                before = time.monotonic()
                status, _, payload = self.request(
                    'POST', '/api/v1/session', {'media_id': media, 'playing': True})
                self.assertEqual(status, 200, payload)
                self.assertLess(time.monotonic() - before, 1)

                deadline = time.monotonic() + 1
                snapshot = None
                while time.monotonic() < deadline:
                    status, _, payload = self.request('GET', '/api/v1/session')
                    self.assertEqual(status, 200, payload)
                    snapshot = json.loads(payload)
                    if snapshot['audio_error'] is not None:
                        break
                    time.sleep(.005)

            self.assertEqual(len(consumer_threads), 1)
            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            self.assertEqual(decode_calls, [], 'timed-out consumer started before test cleanup')
            self.assertTrue(consumer_threads[0]._args[1].cancel.is_set())
        finally:
            self.server = original_server
            for consumer in consumer_threads:
                if consumer.ident is None:
                    original_start(consumer)
                consumer.join(1)
            server.shutdown()
            server.server_close()
            thread.join(2)
        self.assertEqual(len(decode_calls), 1)
        self.assertTrue(decode_calls[0][3].is_set(), 'late fake consumer did not see cancellation')

    def test_worker_backend_exception_is_bounded_in_http_snapshot(self):
        entered, fail = threading.Event(), threading.Event()
        secret_path = 'C:\\private\\movie.mkv'
        secret_token = 'test-secret-token-value'

        class Sink:
            def play(self, intent):
                entered.set()
                if not fail.wait(2):
                    raise TimeoutError('failure gate timed out')
                raise RuntimeError(f'{secret_path} {secret_token} driver detail')

            def close(self):
                pass

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200)
            self.assertTrue(entered.wait(1))
            fail.set()

            deadline = time.monotonic() + 1
            snapshot = None
            while time.monotonic() < deadline:
                status, _, payload = self.request('GET', '/api/v1/session')
                self.assertEqual(status, 200)
                snapshot = json.loads(payload)
                if snapshot['audio_error'] is not None:
                    break
                time.sleep(.005)

            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            encoded = json.dumps(snapshot)
            self.assertNotIn(secret_path, encoded)
            self.assertNotIn(secret_token, encoded)
            self.assertNotIn('driver detail', encoded)
        finally:
            fail.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_pcm_decoder_failure_reaches_http_as_bounded_status(self):
        decode_entered = threading.Event()
        private_detail = 'private decoder path and token detail'

        def decode(path, stream_index, position, cancel, consume):
            decode_entered.set()
            raise PCMStreamError(private_detail)

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)

        def factory():
            return PCMWorkerSink(lambda intent: 'test-only-fixture', None,
                                 server.state._report_audio_exit, decode=decode,
                                 reports_progress=True)

        server.state._install_test_audio_worker(factory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            status, _, payload = self.request(
                'POST', '/api/v1/session', {'media_id': media, 'playing': True})
            self.assertEqual(status, 200)
            self.assertTrue(decode_entered.wait(1))

            deadline = time.monotonic() + 1
            snapshot = None
            while time.monotonic() < deadline:
                status, _, payload = self.request('GET', '/api/v1/session')
                self.assertEqual(status, 200)
                snapshot = json.loads(payload)
                if snapshot['audio_error'] is not None:
                    break
                time.sleep(.005)

            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            self.assertNotIn(private_detail, json.dumps(snapshot))
        finally:
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_isolated_helper_failure_reaches_http_as_bounded_status(self):
        helper_entered, fail_helper = threading.Event(), threading.Event()
        private_detail = 'private helper path endpoint token and driver detail'

        def fail_isolated_helper(path, index, position, cancel, **kwargs):
            helper_entered.set()
            if not fail_helper.wait(2):
                raise TimeoutError('test helper gate timed out')
            raise PCMStreamError(private_detail)

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)

        def factory():
            return isolated_worker_sink(lambda intent: 'test-only-fixture',
                                        server.state._report_audio_exit)

        server.state._install_test_audio_worker(factory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            with patch('audio_process.play_isolated', side_effect=fail_isolated_helper):
                status, _, payload = self.request(
                    'POST', '/api/v1/session', {'media_id': media, 'playing': True})
                self.assertEqual(status, 200)
                self.assertTrue(helper_entered.wait(1))
                fail_helper.set()

                deadline = time.monotonic() + 1
                snapshot = None
                while time.monotonic() < deadline:
                    status, _, payload = self.request('GET', '/api/v1/session')
                    self.assertEqual(status, 200)
                    snapshot = json.loads(payload)
                    if snapshot['audio_error'] is not None:
                        break
                    time.sleep(.005)

            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            self.assertNotIn(private_detail, json.dumps(snapshot))
        finally:
            fail_helper.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def _assert_isolated_helper_error_is_bounded(self, helper_error):
        helper_entered, fail_helper = threading.Event(), threading.Event()
        private_detail = 'private helper path endpoint token driver diagnostic'

        def fail_isolated_helper(path, index, position, cancel, **kwargs):
            helper_entered.set()
            if not fail_helper.wait(2):
                raise TimeoutError('test helper gate timed out')
            raise PCMStreamError(f'{helper_error}: {private_detail}')

        server = create_server('127.0.0.1', 0, [self.root, self.other], b'w' * 32)
        server.state._install_test_audio_worker(lambda: isolated_worker_sink(
            lambda intent: 'test-only-fixture', server.state._report_audio_exit))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original, self.server = self.server, server
        try:
            self.pair()
            media = self.movie_id()
            with patch('audio_process.play_isolated', side_effect=fail_isolated_helper):
                status, _, _ = self.request(
                    'POST', '/api/v1/session', {'media_id': media, 'playing': True})
                self.assertEqual(status, 200)
                self.assertTrue(helper_entered.wait(1))
                fail_helper.set()

                deadline = time.monotonic() + 1
                snapshot = None
                while time.monotonic() < deadline:
                    status, _, payload = self.request('GET', '/api/v1/session')
                    self.assertEqual(status, 200)
                    snapshot = json.loads(payload)
                    if snapshot['audio_error'] is not None:
                        break
                    time.sleep(.005)

            self.assertFalse(snapshot['playing'])
            self.assertFalse(snapshot['audio_process_running'])
            self.assertFalse(snapshot['audio_command_accepted'])
            self.assertEqual(snapshot['audio_error'], 'audio_unavailable')
            self.assertNotIn(private_detail, json.dumps(snapshot))
        finally:
            fail_helper.set()
            self.server = original
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_helper_exit_without_result_is_bounded_over_http(self):
        self._assert_isolated_helper_error_is_bounded('audio helper failed')

    def test_helper_timeout_is_bounded_over_http(self):
        self._assert_isolated_helper_error_is_bounded('audio helper stalled')

    def test_create_server_rejects_audio_with_custom_factory(self):
        def unused_fake_factory(path):
            raise AssertionError('audio factory must not be constructed')

        with patch('server.ThreadingHTTPServer') as http_server:
            with self.assertRaisesRegex(ValueError, 'shared PC audio disabled'):
                create_server('127.0.0.1', 0, [self.root], b'k' * 32,
                              enable_audio=True, factory=unused_fake_factory)
            http_server.assert_not_called()

    def test_create_server_rejects_pc_audio_owner_before_server_creation(self):
        with patch('server.ThreadingHTTPServer') as http_server:
            with self.assertRaisesRegex(ValueError, 'shared PC audio disabled'):
                create_server('127.0.0.1', 0, [self.root], b'k' * 32,
                              audio_owner='pc')
            http_server.assert_not_called()

    def test_create_server_rejects_unavailable_or_invalid_owner_before_server_creation(self):
        for owner, message in (('quest', 'Quest audio unavailable'),
                               ('speaker', 'invalid audio owner')):
            with self.subTest(owner=owner), patch('server.ThreadingHTTPServer') as http_server:
                with self.assertRaisesRegex(ValueError, message):
                    create_server('127.0.0.1', 0, [self.root], b'k' * 32,
                                  audio_owner=owner)
                http_server.assert_not_called()

    def test_create_server_rejects_malformed_test_route_before_server_creation(self):
        for options in ({'_test_live_route': 'yes'},
                        {'quest_audio_live': {}},
                        {'quest_audio_live': dict(endpoint='  ', device_index=0,
                                                  confirm_audible=True)},
                        {'quest_audio_live': dict(endpoint='selected', device_index=True,
                                                  confirm_audible=True)},
                        {'quest_audio_live': dict(endpoint='selected', device_index=0,
                                                  confirm_audible=1)}):
            with self.subTest(options=options), patch('server.ThreadingHTTPServer') as http_server:
                with self.assertRaisesRegex(ValueError, 'invalid (test route opt-in|live route configuration)'):
                    create_server('127.0.0.1', 0, [self.root], b'k' * 32, **options)
                http_server.assert_not_called()

    def test_create_server_rejects_invalid_general_options_before_server_creation(self):
        for options, message in (({'enable_audio': 1}, 'invalid server boolean option'),
                                 ({'allow_no_code': 1}, 'invalid server boolean option'),
                                 ({'preload_participants': True}, 'preload participants must be 1 or 2'),
                                 ({'preload_participants': 3}, 'preload participants must be 1 or 2')):
            with self.subTest(options=options), patch('server.ThreadingHTTPServer') as http_server:
                with self.assertRaisesRegex(ValueError, message):
                    create_server('127.0.0.1', 0, [self.root], b'k' * 32, **options)
                http_server.assert_not_called()

    def test_create_server_rejects_invalid_audio_options_before_server_creation(self):
        live = dict(endpoint='selected', device_index=0, confirm_audible=True)
        cases = (
            ({'enable_audio': True}, 'shared PC audio disabled'),
            ({'audio_owner': 'pc'}, 'shared PC audio disabled'),
            ({'audio_owner': 'quest'}, 'Quest audio unavailable'),
            ({'audio_owner': 'unknown'}, 'invalid audio owner'),
            ({'_test_live_route': 'yes'}, 'invalid test route opt-in'),
            ({'_test_live_route': True, 'quest_audio_silent': True}, 'test route requires'),
            ({'quest_audio_silent': 1}, 'invalid Quest audio opt-in'),
            ({'quest_audio_silent': True, 'quest_audio_live': live}, 'choose exactly one'),
            ({'quest_audio_live': []}, 'choose exactly one Quest audio route'),
            ({'quest_audio_live': {}}, 'invalid live route configuration'),
            ({'quest_audio_live': live, 'audio_owner': 'pc'}, 'shared PC audio disabled'),
            ({'quest_audio_observer_token': 'ab' * 32}, 'observer requires silent mode'),
            ({'quest_audio_silent': True, 'quest_audio_observer_token': 'short'},
             'observer requires silent mode'),
            ({'allow_no_code': 1}, 'invalid server boolean option'),
            ({'preload_participants': True}, 'preload participants must be 1 or 2'),
        )
        for options, message in cases:
            with self.subTest(options=options), patch('server.ThreadingHTTPServer') as http_server:
                with self.assertRaisesRegex(ValueError, message):
                    create_server('127.0.0.1', 0, [self.root], b'k' * 32, **options)
                http_server.assert_not_called()

    def browse(self, item=''):
        status, _, payload = self.request('GET', '/api/v1/library' + ('/' + item if item else ''))
        self.assertEqual(status, 200)
        return json.loads(payload)['entries']

    def movie_id(self):
        roots = self.browse()
        root = next(e for e in roots if e['name'] == 'source')
        return next(e['id'] for e in self.browse(root['id']) if e['name'] == 'movie.mp4')

    def test_pair_auth_and_replay(self):
        self.assertEqual(self.request('GET', '/api/v1/library')[0], 401)
        code = self.pair()
        self.assertEqual(self.request('POST', '/api/v1/pair', {'code': code})[0], 403)
        self.assertEqual(len(self.browse()), 2)
        self.server.state.tokens.clear()
        self.assertEqual(self.request('GET', '/api/v1/session')[0], 401)

    def test_clock_exchange_is_authenticated_monotonic_and_clock_domain_stable(self):
        body = {'client_clock_id': 'a' * 32, 'client_send_ns': 123_456_789}
        self.assertEqual(self.request('POST', '/api/v1/clock/exchange', body)[0], 401)
        self.pair()
        status, _, payload = self.request('POST', '/api/v1/clock/exchange', body)
        self.assertEqual(status, 200)
        first = json.loads(payload)
        self.assertEqual(first['client_clock_id'], body['client_clock_id'])
        self.assertEqual(first['client_send_ns'], body['client_send_ns'])
        self.assertRegex(first['server_clock_id'], r'^[0-9a-f]{32}$')
        self.assertIs(type(first['server_receive_ns']), int)
        self.assertIs(type(first['server_send_ns']), int)
        self.assertLessEqual(first['server_receive_ns'], first['server_send_ns'])

        body['client_send_ns'] += 1
        status, _, payload = self.request('POST', '/api/v1/clock/exchange', body)
        self.assertEqual(status, 200)
        second = json.loads(payload)
        self.assertEqual(second['server_clock_id'], first['server_clock_id'])
        self.assertGreaterEqual(second['server_send_ns'], first['server_send_ns'])

        for invalid in (
                {'client_clock_id': 'bad', 'client_send_ns': 1},
                {'client_clock_id': 'a' * 32, 'client_send_ns': True},
                {'client_clock_id': 'a' * 32, 'client_send_ns': -1},
                {'client_clock_id': 'a' * 32, 'client_send_ns': 1 << 63},
                {**body, 'extra': 1}):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    self.request('POST', '/api/v1/clock/exchange', invalid)[0], 400)

        control = json.loads(self.request('POST', '/api/v1/local-control', {})[2])['token']
        player_token, self.token = self.token, None
        try:
            self.assertEqual(self.request(
                'POST', '/api/v1/clock/exchange', body,
                headers={'Authorization': 'Bearer ' + control})[0], 403)
        finally:
            self.token = player_token

    def test_two_client_http_clock_samples_feed_existing_roster_selector(self):
        code_a = self.server.state.new_code()
        status_a, _, body_a = self.request(
            'POST', '/api/v1/pair', {'code': code_a, 'client_name': 'clock-a'})
        code_b = self.server.state.new_code()
        status_b, _, body_b = self.request(
            'POST', '/api/v1/pair', {'code': code_b, 'client_name': 'clock-b'})
        self.assertEqual((status_a, status_b), (200, 200))
        client_a = json.loads(body_a)['token']
        client_b = json.loads(body_b)['token']
        self.assertNotEqual(client_a, client_b)
        from host_audio_clock import audio_host_clock_ns
        client_ids = {'a' * 32: client_a, 'b' * 32: client_b}
        client_origins = {clock_id: audio_host_clock_ns() for clock_id in client_ids}
        estimates = []

        for _ in range(3):
            for clock_id, token in client_ids.items():
                client_send_ns = audio_host_clock_ns() - client_origins[clock_id]
                status, _, payload = self.request(
                    'POST', '/api/v1/clock/exchange',
                    {'client_clock_id': clock_id.ljust(32, '0'),
                     'client_send_ns': client_send_ns},
                    headers={'Authorization': 'Bearer ' + token})
                self.assertEqual(status, 200)
                server_receive_ns = audio_host_clock_ns()
                response = json.loads(payload)
                client_receive_ns = audio_host_clock_ns() - client_origins[clock_id]
                estimates.append(estimate_clock_exchange(
                    client_send_ns, response['server_receive_ns'],
                    response['server_send_ns'], client_receive_ns,
                    client_clock_id=response['client_clock_id'],
                    server_clock_id=response['server_clock_id']))
                self.assertGreaterEqual(server_receive_ns, response['server_send_ns'])

        server_clock_ids = {item.server_clock_id for item in estimates}
        self.assertEqual(len(server_clock_ids), 1)
        selected = select_roster_clock_estimates_server_time(
            estimates, client_clock_ids=('a' * 32, 'b' * 32),
            server_clock_id=next(iter(server_clock_ids)),
            now_server_ns=audio_host_clock_ns(), max_age_ns=5_000_000_000,
            max_uncertainty_twice_ns=5_000_000_000,
            max_offset_deviation_twice_ns=5_000_000_000)
        self.assertIsNotNone(selected)
        self.assertEqual(set(selected), {'a' * 32, 'b' * 32})

    def test_clock_receipts_are_token_bound_bounded_and_server_roster_is_fenced(self):
        pair_results = []
        for name in ('clock-a', 'clock-b'):
            code = self.server.state.new_code()
            status, _, payload = self.request(
                'POST', '/api/v1/pair', {'code': code, 'client_name': name})
            self.assertEqual(status, 200)
            pair_results.append(json.loads(payload)['token'])
        token_a, token_b = pair_results
        self.token = token_a
        self.assertEqual(self.request('GET', '/api/v1/clock/roster')[0], 409)

        client_a, client_b = 'a' * 32, 'b' * 32

        def request_as(token, method, path, body=None):
            previous = self.token
            self.token = None
            try:
                return self.request(method, path, body,
                                    headers={'Authorization': 'Bearer ' + token})
            finally:
                self.token = previous

        def exchange(token, client_id, send_ns):
            status, _, payload = request_as(
                token,
                'POST', '/api/v1/clock/exchange',
                {'client_clock_id': client_id, 'client_send_ns': send_ns})
            self.assertEqual(status, 200)
            return json.loads(payload)

        def receipt(token, response, receive_ns):
            body = dict(response, client_receive_ns=receive_ns)
            return request_as(token, 'POST', '/api/v1/clock/receipt', body)

        response_a = exchange(token_a, client_a, 100)
        response_b = exchange(token_b, client_b, 200)
        roster = json.loads(self.request('GET', '/api/v1/clock/roster')[2])
        self.assertEqual([item['client_clock_id'] for item in roster['participants']],
                         sorted((client_a, client_b)))
        self.assertEqual([len(item['samples']) for item in roster['participants']], [0, 0])

        self.assertEqual(receipt(token_a, response_a, 150)[0], 200)
        self.assertFalse(json.loads(receipt(token_a, response_a, 150)[2])['accepted'])
        # A's pending receipt cannot be committed under B's bearer.
        self.assertFalse(json.loads(receipt(token_b, response_a, 150)[2])['accepted'])
        self.assertEqual(receipt(token_b, response_b, 250)[0], 200)
        self.assertEqual(self.request(
            'POST', '/api/v1/clock/receipt', dict(response_a, client_receive_ns=True),
            headers={'Authorization': 'Bearer ' + token_a})[0], 400)

        roster = json.loads(self.request('GET', '/api/v1/clock/roster')[2])
        by_client = {item['client_clock_id']: item['samples'] for item in roster['participants']}
        self.assertEqual(set(by_client), {client_a, client_b})
        self.assertEqual(len(by_client[client_a]), 1)
        self.assertEqual(len(by_client[client_b]), 1)
        self.assertEqual(set(by_client[client_a][0]), {
            'client_send_ns', 'server_receive_ns', 'server_send_ns',
            'client_receive_ns'})

        for index in range(1, 11):
            pending = exchange(token_a, client_a, 100 + index)
            self.assertTrue(json.loads(receipt(token_a, pending, 150 + index)[2])['accepted'])
        roster = json.loads(self.request('GET', '/api/v1/clock/roster')[2])
        by_client = {item['client_clock_id']: item['samples'] for item in roster['participants']}
        self.assertEqual(len(by_client[client_a]), 8)
        self.assertEqual(by_client[client_a][0]['client_send_ns'], 103)

        changed = exchange(token_a, 'c' * 32, 500)
        self.assertTrue(json.loads(receipt(token_a, changed, 550)[2])['accepted'])
        roster = json.loads(self.request('GET', '/api/v1/clock/roster')[2])
        by_client = {item['client_clock_id']: item['samples'] for item in roster['participants']}
        self.assertEqual(len(by_client['c' * 32]), 1)
        self.assertEqual(by_client['c' * 32][0]['client_send_ns'], 500)
        self.assertNotIn(client_a, by_client)

        self.token = token_a
        self.assertEqual(self.request(
            'POST', '/api/v1/participant/leave', {},
            headers={'Authorization': 'Bearer ' + token_a})[0], 200)
        self.assertEqual(request_as(token_b, 'GET', '/api/v1/clock/roster')[0], 409)

    def test_clock_receipt_is_rejected_after_live_route_enters_playing(self):
        pair_results = []
        for name in ('live-clock-a', 'live-clock-b'):
            code = self.server.state.new_code()
            status, _, payload = self.request(
                'POST', '/api/v1/pair', {'code': code, 'client_name': name})
            self.assertEqual(status, 200)
            pair_results.append(json.loads(payload)['token'])
        token_a, token_b = pair_results
        state = self.server.state
        original_route = state._test_audio_route
        class LiveClockFence:
            mode = 'live_pcm_51_v1'
            phase = 'await_attach'

            def invalidate(self, epoch=None):
                return True

        route = LiveClockFence()
        state._test_audio_route = route
        self.addCleanup(setattr, state, '_test_audio_route', original_route)

        client_ids = ('a' * 32, 'b' * 32)
        for token, client_id, send_ns in zip((token_a, token_b), client_ids, (100, 200)):
            route.phase = 'await_attach'
            exchange_status, _, exchange_payload = self.request(
                'POST', '/api/v1/clock/exchange',
                {'client_clock_id': client_id, 'client_send_ns': send_ns},
                headers={'Authorization': 'Bearer ' + token})
            self.assertEqual(exchange_status, 200)
            response = json.loads(exchange_payload)
            receipt = dict(response, client_receive_ns=send_ns + 50)
            self.assertTrue(state.clock_pending.get(token))
            # An exchange that began before live release cannot be turned into a
            # new roster sample after the route enters its commit-capable phase.
            route.phase = 'playing'
            receipt_status, _, receipt_payload = self.request(
                'POST', '/api/v1/clock/receipt', receipt,
                headers={'Authorization': 'Bearer ' + token})
            self.assertEqual(receipt_status, 200)
            self.assertFalse(json.loads(receipt_payload)['accepted'])
            self.assertIsNone(state.clock_samples.get(token))

    def test_identity_auth_cache_change_and_streaming(self):
        self.pair()
        item = self.movie_id()
        url = '/api/v1/media/' + item + '/identity'
        token = self.token
        self.token = None
        self.assertEqual(self.request('GET', url)[0], 401)
        self.token = token
        status, _, payload = self.request('GET', url)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {'media_id': item, 'name': 'movie.mp4',
                         'size': 10, 'sha256': hashlib.sha256(b'0123456789').hexdigest()})
        with patch('server.hashlib.sha256', side_effect=AssertionError('unexpected rehash')):
            self.assertEqual(self.request('GET', url)[0], 200)
        (self.root / 'movie.mp4').write_bytes(b'new content')
        status, _, payload = self.request('GET', url)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)['sha256'], hashlib.sha256(b'new content').hexdigest())
        self.assertEqual(self.request('GET', '/api/v1/media/' + item, headers={'Range': 'bytes=0-2'})[2], b'new')
        self.assertEqual(self.request('GET', '/api/v1/media/' + 'a' * 64 + '/identity')[0], 400)

    def test_identity_detects_mid_hash_change(self):
        self.pair()
        item = self.movie_id()
        library = self.server.state.library
        signature = library.file_signature
        calls = []
        def changed(info):
            calls.append(None)
            result = signature(info)
            return result if len(calls) == 1 else result + ('changed',)
        with patch.object(library, 'file_signature', side_effect=changed):
            status, _, payload = self.request('GET', '/api/v1/media/' + item + '/identity')
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(payload), {'error': 'media_changed'})
        self.assertNotIn(item, library.identity_cache)

    def test_concurrent_identity_requests_hash_once(self):
        self.pair()
        item = self.movie_id()
        url = '/api/v1/media/' + item + '/identity'
        real_hash = hashlib.sha256
        barrier = threading.Barrier(4)
        results = []
        def get_identity():
            barrier.wait()
            results.append(self.request('GET', url))
        with patch('server.hashlib.sha256', wraps=real_hash) as sha:
            workers = [threading.Thread(target=get_identity) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(5)
            self.assertEqual(sha.call_count, 1)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result[0] == 200 for result in results))
        self.assertEqual(len({result[2] for result in results}), 1)

    def test_readiness_policy_http_validation(self):
        self.pair()
        status, _, body = self.request('POST', '/api/v1/session', {'readiness_required': True})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['readiness_required'])
        self.assertEqual(self.request('POST', '/api/v1/session', {'readiness_required': 1})[0], 400)
        self.assertTrue(json.loads(self.request('GET', '/api/v1/session')[2])['readiness_required'])

    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'Windows and FFmpeg tools required')
    def test_two_http_clients_release_real_silent_decoder(self):
        self._exercise_http_silent_decoder(pause=False)

    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'Windows and FFmpeg tools required')
    def test_http_pause_cancels_acknowledged_real_silent_decoder(self):
        self._exercise_http_silent_decoder(pause=True)

    def _exercise_http_silent_decoder(self, *, pause):
        with wave.open(str(self.root / 'movie.mp4'), 'wb') as output:
            output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            output.writeframes(b'\0\0' * 8000)
        state = self.server.state
        finished = threading.Event()
        results = []
        progress = []
        from audio_process import play_isolated
        original = state._prepare_silent_start

        def observe_helper(*args, on_progress, **kwargs):
            def observed_progress():
                progress.append(state.snapshot())
                on_progress()
            return play_isolated(*args, on_progress=observed_progress, **kwargs)

        supervisor_patch = patch('audio_process.play_isolated', side_effect=observe_helper)
        supervisor_patch.start()
        self.addCleanup(supervisor_patch.stop)

        def observe(*args):
            original(*args)
            results.append(state.snapshot())
            finished.set()

        state._prepare_silent_start = observe
        state._install_silent_pcm_probe(start_delay=1.5)

        def request(method, endpoint, body=None, expected=200):
            status, _, payload = self.request(method, '/api/v1/' + endpoint, body)
            self.assertEqual(status, expected, payload)
            return json.loads(payload)

        self.pair()
        first = self.token
        media = self.movie_id()
        selected = request('POST', 'session', {'media_id': media, 'preload_required': True})
        self.token = state.join_local_control()
        request('POST', 'session/audio-tracks', dict(media_id=media, stream_index=0,
                expected_revision=selected['revision'], media_generation=selected['media_generation']))
        self.pair()
        second = self.token
        identity = request('GET', f'media/{media}/identity')
        def reserve(controller, position):
            for self.token in (first, second):
                request('POST', 'preload', dict(mode='ready', media_id=media, epoch=selected['preload_epoch'],
                        size=identity['size'], sha256=identity['sha256']))
                request('POST', 'readiness', {'capability': 'seek_landing_v1'})
            self.token = controller
            current = request('GET', 'session')
            barrier = request('POST', 'session', {'playing': True, 'position': position,
                                                  'expected_revision': current['revision']})['seek_barrier']
            self.assertEqual(barrier['target_seconds'], position)
            for self.token in (first, second):
                request('POST', 'readiness', dict(capability='seek_landing_v1', **barrier,
                                                  landed_pts_seconds=position))
            deadline = time.monotonic() + 4
            while True:
                reserved = request('GET', 'session')
                if reserved['scheduled_start_in'] is not None:
                    break
                self.assertTrue(reserved['silent_start_preparing'], reserved)
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            self.assertFalse(reserved['playing'])
            self.assertFalse(reserved['audio_process_running'])
            return reserved, dict(capability='silent_start_v1', muted=True, revision=reserved['revision'])

        def acknowledge(ack):
            for self.token in (first, second):
                self.assertFalse(request('POST', 'readiness', ack)['playing'])

        reserved, ack = reserve(first, 0)
        acknowledge(ack)
        if pause:
            self.token = first
            paused = request('POST', 'session', {'playing': False, 'expected_revision': reserved['revision']})
            self.assertIsNone(paused['scheduled_start_in'])
            self.assertFalse(paused['playing'])
            self.assertTrue(finished.wait(4), 'cancelled helper did not exit')
            self.assertEqual(progress, [])
            self.assertFalse(results[0]['playing'])
            self.assertEqual(results[0]['revision'], paused['revision'])
            request('POST', 'readiness', ack, expected=409)
            finished.clear()
            results.clear()
            reserved, fresh_ack = reserve(second, .25)
            self.assertGreater(fresh_ack['revision'], ack['revision'])
            request('POST', 'readiness', ack, expected=409)
            self.assertEqual(progress, [])
            acknowledge(fresh_ack)
            ack = fresh_ack
        self.assertTrue(finished.wait(4), 'prepared helper did not finish')
        self.assertEqual(len(results), 1)
        self.assertEqual(len(progress), 1)
        self.assertTrue(progress[0]['playing'])
        self.assertEqual(progress[0]['revision'], reserved['revision'] + 1)
        self.assertEqual(results[0]['revision'], reserved['revision'] + 2)
        self.assertIsNone(results[0]['seek_barrier_error'])
        self.assertFalse(results[0]['playing'])
        self.assertFalse(results[0]['audio_enabled'])
        request('POST', 'readiness', ack, expected=409)

    def test_preload_http_auth_epoch_and_two_clients(self):
        self.pair()
        first = self.token
        item = self.movie_id()
        self.pair()
        second = self.token
        status, _, payload = self.request('POST', '/api/v1/session',
                                          {'media_id': item, 'preload_required': True, 'playing': True})
        state = json.loads(payload)
        self.assertEqual(status, 200)
        self.assertFalse(state['playing'])
        epoch = state['preload_epoch']
        ready = dict(mode='ready', media_id=item, epoch=epoch,
                     size=10, sha256=hashlib.sha256(b'0123456789').hexdigest())
        self.token = None
        self.assertEqual(self.request('POST', '/api/v1/preload', ready)[0], 401)
        self.token = first
        self.assertEqual(self.request('POST', '/api/v1/preload', ready)[0], 200)
        self.assertFalse(json.loads(self.request('POST', '/api/v1/session', {'playing': True})[2])['playing'])
        self.token = second
        self.assertEqual(self.request('POST', '/api/v1/preload', dict(ready, epoch=epoch - 1))[0], 409)
        status, _, payload = self.request('POST', '/api/v1/preload', ready)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(payload)['preload_ready'])
        self.assertFalse(json.loads(self.request('POST', '/api/v1/session', {'playing': True})[2])['playing'])
        for token in (first, second):
            self.token = token
            self.assertEqual(self.request('POST', '/api/v1/readiness', {'capability': 'seek_landing_v1'})[0], 200)
        barrier = json.loads(self.request('POST', '/api/v1/session', {'playing': True})[2])['seek_barrier']
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        self.token = first
        self.assertFalse(json.loads(self.request('POST', '/api/v1/readiness', ack)[2])['playing'])
        self.token = second
        self.assertTrue(json.loads(self.request('POST', '/api/v1/readiness', ack)[2])['playing'])

    def test_roster_reset_http_requires_auth_and_current_generation(self):
        self.pair()
        token = self.token
        item = self.movie_id()
        state = json.loads(self.request('POST', '/api/v1/session', {'media_id': item, 'preload_required': True})[2])
        reset = dict(epoch=state['preload_epoch'], expected_revision=state['revision'])
        self.token = None
        self.assertEqual(self.request('POST', '/api/v1/preload/reset', reset)[0], 401)
        self.token = token
        self.assertEqual(self.request('POST', '/api/v1/preload/reset', dict(reset, epoch=True))[0], 400)
        self.assertEqual(self.request('POST', '/api/v1/preload/reset', dict(reset, expected_revision=-1))[0], 409)
        status, _, body = self.request('POST', '/api/v1/preload/reset', reset)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['preload_epoch'], reset['epoch'] + 1)
        self.assertEqual(self.request('POST', '/api/v1/preload/reset', reset)[0], 409)

    def test_no_code_join_disabled_by_default_and_pair_still_works(self):
        self.assertEqual(self.request('POST', '/api/v1/join', {'client_name': 'Quest'})[0], 403)
        self.assertEqual(self.request('GET', '/api/v1/library')[0], 401)
        self.pair()
        self.assertEqual(len(self.browse()), 2)

    def test_no_code_join_grants_full_access_and_is_bounded(self):
        self.server.state.allow_no_code = True
        self.assertEqual(self.request('POST', '/api/v1/join', {'client_name': 'Quest'}, {'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.request('POST', '/api/v1/join', [])[0], 400)
        status, headers, payload = self.request('POST', '/api/v1/join', {'client_name': 'Quest'})
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.token = json.loads(payload)['token']
        self.assertEqual(len(self.browse()), 2)
        self.assertEqual(self.request('POST', '/api/v1/session', {'position': 3})[0], 200)
        self.server.state.no_code_grants = 64
        self.assertEqual(self.request('POST', '/api/v1/join', {})[0], 403)
        self.server.state.tokens.clear()
        self.assertEqual(self.request('GET', '/api/v1/session')[0], 401)

    def test_two_digit_code_leading_zero_and_token(self):
        with patch('server.secrets.randbelow', return_value=7) as random_code:
            code = self.server.state.new_code()
        random_code.assert_called_once_with(100)
        self.assertEqual(code, '07')
        self.assertEqual(self.request('POST', '/api/v1/pair', {'code': 7})[0], 403)
        status, _, payload = self.request('POST', '/api/v1/pair', {'code': code})
        self.assertEqual(status, 200)
        token = json.loads(payload)['token']
        import base64
        self.assertEqual(len(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))), 32)
        self.assertNotEqual(token, code)
        self.assertEqual(self.request('POST', '/api/v1/pair', {'code': code})[0], 403)

    def test_code_expiry_boundary_and_replacement(self):
        state = self.server.state
        with patch('server.time.monotonic', return_value=100.0), patch('server.secrets.randbelow', return_value=0):
            self.assertEqual(state.new_code(), '00')
        self.assertEqual(state.expiry, 7300.0)
        with patch('server.time.monotonic', return_value=7299.999):
            self.assertIsNotNone(state.pair('00'))
        with patch('server.time.monotonic', return_value=100.0), patch('server.secrets.randbelow', side_effect=[1, 99]):
            self.assertEqual(state.new_code(), '01')
            self.assertEqual(state.new_code(), '99')
            self.assertIsNone(state.pair('01'))
        with patch('server.time.monotonic', return_value=7300.0):
            self.assertIsNone(state.pair('99'))

    def test_one_use_under_concurrent_redemption(self):
        state = self.server.state
        code = state.new_code()
        barrier = threading.Barrier(2)
        results = []
        def redeem():
            barrier.wait()
            results.append(state.pair(code))
        workers = [threading.Thread(target=redeem) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_pair_limit_and_expiry(self):
        self.server.state.new_code()
        for _ in range(5):
            self.assertEqual(self.request('POST', '/api/v1/pair', {'code': 'bad'})[0], 403)
        self.assertEqual(self.request('POST', '/api/v1/pair', {'code': self.server.state.code})[0], 403)
        code = self.server.state.new_code()
        self.server.state.expiry = time.monotonic() - 1
        self.assertEqual(self.request('POST', '/api/v1/pair', {'code': code})[0], 403)

    def test_ranges_and_head(self):
        self.pair()
        path = '/api/v1/media/' + self.movie_id()
        for value, expected in [('bytes=2-4', b'234'), ('bytes=7-', b'789'), ('bytes=-3', b'789')]:
            status, headers, body = self.request('GET', path, headers={'Range': value})
            self.assertEqual((status, body), (206, expected))
            self.assertEqual(int(headers['Content-Length']), len(expected))
        self.assertEqual(self.request('GET', path)[2], b'0123456789')
        status, headers, body = self.request('HEAD', path, headers={'Range': 'bytes=1-2'})
        self.assertEqual((status, headers['Content-Range'], body), (206, 'bytes 1-2/10', b''))
        for value in ['bytes=99-', 'bytes=-0', 'bytes=0-1,3-4', 'items=0-1']:
            self.assertEqual(self.request('GET', path, headers={'Range': value})[0], 416)

    def test_session_and_multiple_clients(self):
        self.pair()
        first = self.token
        media = self.movie_id()
        self.pair()
        self.assertNotEqual(first, self.token)
        status, _, payload = self.request('POST', '/api/v1/session', {'media_id': media, 'position': 3, 'playing': True, 'expected_revision': 0})
        state = json.loads(payload)
        self.assertEqual((status, state['revision'], state['playing']), (200, 1, True))
        time.sleep(.03)
        self.token = first
        state = json.loads(self.request('GET', '/api/v1/session')[2])
        self.assertGreater(state['position'], 3)
        self.assertEqual(self.request('POST', '/api/v1/session', {'playing': False, 'expected_revision': 0})[0], 409)
        state = json.loads(self.request('POST', '/api/v1/session', {'media_id': None})[2])
        self.assertEqual((state['media_id'], state['position'], state['playing']), (None, 0, False))
        self.assertEqual(self.request('POST', '/api/v1/session', {'playing': True})[0], 400)

    def test_stable_ids(self):
        self.pair()
        item = self.movie_id()
        other = create_server('127.0.0.1', 0, [self.root], b'k' * 32)
        try:
            root_id = other.state.library.browse()[0]['id']
            self.assertEqual(item, next(e['id'] for e in other.state.library.browse(root_id) if e['name'] == 'movie.mp4'))
        finally:
            other.server_close()

    def test_calibration_direct_file_cross_client(self):
        calibration = self.other / 'second.txt'
        dedicated = create_server('127.0.0.1', 0, [], b'k' * 32, calibration_file=calibration)
        worker = threading.Thread(target=dedicated.serve_forever, daemon=True)
        worker.start()
        old_server = self.server
        self.server = dedicated
        try:
            self.assertEqual(self.request('GET', '/api/v1/library')[0], 401)
            self.pair()
            first = self.token
            entries = self.browse()
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual((entry['name'], entry['type']), ('second.txt', 'file'))
            self.assertEqual(self.request('GET', '/api/v1/library/' + entry['id'])[0], 400)
            status, _, payload = self.request('POST', '/api/v1/session', {'media_id': entry['id']})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload)['media_name'], 'second.txt')
            self.pair()
            self.assertNotEqual(first, self.token)
            status, _, payload = self.request('GET', '/api/v1/session')
            self.assertEqual(json.loads(payload)['media_name'], 'second.txt')
            self.assertEqual(self.request('GET', '/api/v1/media/' + entry['id'], headers={'Range': 'bytes=0-2'})[2], b'oth')
            self.assertIsNone(json.loads(self.request('POST', '/api/v1/session', {'media_id': None})[2])['media_name'])
            self.token = None
            self.assertEqual(self.request('GET', '/api/v1/media/' + entry['id'])[0], 401)
        finally:
            dedicated.shutdown()
            dedicated.server_close()
            worker.join()
            self.server = old_server

    def test_invalid_calibration_rejected(self):
        with self.assertRaises((ValueError, OSError)):
            create_server('127.0.0.1', 0, [], b'k' * 32, calibration_file=self.other)

    def test_file_grant_cannot_become_directory_grant(self):
        calibration = self.other / 'second.txt'
        dedicated = create_server('127.0.0.1', 0, [], b'k' * 32, calibration_file=calibration)
        try:
            entry = dedicated.state.library.browse()[0]
            calibration.unlink()
            calibration.mkdir()
            (calibration / 'secret.txt').write_text('private')
            self.assertEqual(dedicated.state.library.browse(), [])
            with self.assertRaises(ValueError):
                dedicated.state.library.browse(entry['id'])
        finally:
            dedicated.server_close()

    def test_ids_are_opaque_and_session_conflict_atomic(self):
        self.pair()
        for item in ['.', '..', 'a' * 64, 'f' * 65, '%2e%2e', 'C:%5csecret']:
            self.assertEqual(self.request('GET', '/api/v1/media/' + item)[0], 400)
        item = self.movie_id()
        results = []
        barrier = threading.Barrier(2)
        def update():
            barrier.wait()
            results.append(self.request('POST', '/api/v1/session', {'media_id': item, 'expected_revision': 0})[0])
        workers = [threading.Thread(target=update) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
        self.assertEqual(sorted(results), [200, 409])

    def test_unread_body_is_not_another_request(self):
        self.pair()
        embedded = b'GET /api/v1/library HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer ' + self.token.encode() + b'\r\n\r\n'
        first = b'POST /unknown HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer ' + self.token.encode() + b'\r\nContent-Length: ' + str(len(embedded)).encode() + b'\r\n\r\n'
        with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=3) as conn:
            conn.sendall(first + embedded)
            chunks = []
            while True:
                data = conn.recv(8192)
                if not data:
                    break
                chunks.append(data)
        self.assertEqual(b''.join(chunks).count(b'HTTP/1.1 '), 1)

    def test_requested_calibration_file(self):
        from gui import DEFAULT_CALIBRATION
        path = Path(__file__).resolve().parent.parent / 'calibration' / 'Audio_Video_Sync_Test.mp4'
        self.assertEqual(DEFAULT_CALIBRATION, path)
        if not path.is_file():
            self.skipTest('user-requested calibration asset unavailable')
        dedicated = create_server('127.0.0.1', 0, [], b'k' * 32, calibration_file=path)
        worker = threading.Thread(target=dedicated.serve_forever, daemon=True)
        worker.start()
        old_server = self.server
        self.server = dedicated
        try:
            self.pair()
            entry = self.browse()[0]
            self.assertEqual(entry['name'], path.name)
            status, headers, payload = self.request('GET', '/api/v1/media/' + entry['id'], headers={'Range': 'bytes=0-31'})
            with path.open('rb') as stream:
                expected = stream.read(32)
            self.assertEqual((status, payload), (206, expected))
            self.assertEqual(headers['Content-Range'], f'bytes 0-31/{path.stat().st_size}')
        finally:
            dedicated.shutdown()
            dedicated.server_close()
            worker.join()
            self.server = old_server

    def test_outside_links(self):
        self.pair()
        try:
            (self.root / 'escape').symlink_to(self.other, target_is_directory=True)
        except OSError:
            self.skipTest('symlink creation not permitted on this Windows host')
        root_id = next(e['id'] for e in self.browse() if e['name'] == 'source')
        self.assertNotIn('escape', [e['name'] for e in self.browse(root_id)])
        self.assertEqual(self.request('GET', '/api/v1/media/../../secret')[0], 400)


if __name__ == '__main__':
    unittest.main()
