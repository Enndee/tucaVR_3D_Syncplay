import http.client
import json
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

from server import create_server
from quest_audio_receiver import MAGIC, record
from test_quest_audio_receiver import CFG, frame, pack


class QuestAudioHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'movie.mp4').write_bytes(b'x')
        self.playback_factory = mock.Mock(side_effect=AssertionError('silent route requested PC playback'))
        self.server = create_server('127.0.0.1', 0, [root], b'x' * 32,
                                    factory=self.playback_factory,
                                    allow_no_code=True, preload_participants=1,
                                    quest_audio_silent=True, quest_audio_observer_token='ab' * 32)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.token = self.server.state.join()
        state = self.server.state
        root_id = state.library.browse()[0]['id']
        media = state.library.browse(root_id)[0]['id']
        state.update({'media_id': media, 'preload_required': True})
        state.preload_clients[self.token] = dict(mode='ready', expiry=time.monotonic() + 60,
                                                sha256='a' * 64, size=1)
        state.readiness(self.token, {'capability': 'seek_landing_v1'})

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def request(self, path, body=None, token=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        headers = {'Authorization': 'Bearer ' + (token or self.token)}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        conn.request('GET' if body is None else 'POST', path,
                     None if body is None else json.dumps(body), headers)
        response = conn.getresponse()
        status, data = response.status, json.loads(response.read())
        conn.close()
        return status, data

    def test_real_handshake_and_seek_revocation(self):
        status, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(status, 200)
        self.assertEqual(lease['media_id'], self.server.state.media_id)
        self.assertEqual(self.request('/api/v1/quest-audio/request', {})[0], 409)
        status, snapshot = self.request('/api/v1/session')
        self.assertEqual(snapshot['quest_audio'], {'epoch': lease['epoch'], 'session': lease['session'], 'phase': 'prepared'})
        self.assertNotIn(lease['token'], json.dumps(snapshot))
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 404)
            self.assertEqual(self.request('/api/v1/session', {'position': 2})[0], 200)
            snapshot = self.request('/api/v1/session')[1]
            self.assertEqual(snapshot['quest_audio']['route_lifecycle'], {
                'phase': 'revoking', 'teardown_pending': True, 'poisoned': False})
            self.assertEqual(self.request('/api/v1/quest-audio/start', lease)[0], 409)

    def test_local_control_session_exposes_barrier_counts_only_to_local_operator(self):
        started = self.request('/api/v1/session', {'playing': True})[1]
        self.assertFalse(started['playing'])
        self.assertIsNotNone(started['seek_barrier'])

        participant = self.request('/api/v1/session')[1]
        self.assertNotIn('seek_barrier_diagnostics', participant)

        control = self.request('/api/v1/local-control', {})[1]['token']
        try:
            status, operator = self.request('/api/v1/session', token=control)
            self.assertEqual(status, 200)
            diagnostics = operator['seek_barrier_diagnostics']
            self.assertEqual(diagnostics['required_count'], 1)
            self.assertEqual(diagnostics['ready_count'], 0)
            self.assertEqual(diagnostics['fresh_required_count'], 1)
            self.assertGreater(diagnostics['deadline_remaining_seconds'], 0)
            self.assertLessEqual(diagnostics['deadline_remaining_seconds'], 10)
            self.assertNotIn(self.token, json.dumps(diagnostics))
        finally:
            self.assertEqual(self.request('/api/v1/local-control/release', {}, token=control)[0], 200)

    def test_start_cancel_and_authorization(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(self.request('/api/v1/quest-audio/start', lease, token='invalid')[0], 401)
        self.assertEqual(self.request('/api/v1/quest-audio/start', lease)[0], 200)
        status, cancelled = self.request('/api/v1/quest-audio/cancel', lease)
        self.assertEqual(status, 200)
        self.assertTrue(cancelled['teardown_complete'])
        self.assertIsNone(self.request('/api/v1/session')[1]['quest_audio'])
        # A retry for the exact terminal lease is idempotent, but a new lease
        # fences that old identity from future cancellation acknowledgements.
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)
        _, fresh = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 409)
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', fresh)[0], 200)

    def test_cancel_ack_waits_after_session_lifecycle_revocation(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        self.server.state.update({'playing': False})
        self.assertIsNone(self.server.quest_audio_route.binding)
        status, cancelled = self.request('/api/v1/quest-audio/cancel', lease)
        self.assertEqual(status, 200)
        self.assertTrue(cancelled['teardown_complete'])
        self.assertFalse(self.server.quest_audio_route.control.snapshot()['teardown_pending'])

    def test_observer_and_session_report_pending_teardown_without_lease_secrets(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        route = self.server.quest_audio_route
        receiver = route.control._receiver
        entered, release = threading.Event(), threading.Event()
        original_stop = receiver.stop

        def blocked_stop(epoch, timeout=5):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('receiver stop gate timed out')
            return original_stop(epoch, timeout)

        receiver.stop = blocked_stop
        cancel_result = {}

        def cancel():
            try:
                cancel_result['value'] = self.request('/api/v1/quest-audio/cancel', lease)
            except Exception as exc:
                cancel_result['error'] = exc

        try:
            cancel_thread = threading.Thread(target=cancel, daemon=True)
            cancel_thread.start()
            self.assertTrue(entered.wait(1), 'teardown worker did not reach receiver stop')
            status, observed = self.request('/api/v1/quest-audio/observe', token='ab' * 32)
            self.assertEqual(status, 200)
            self.assertFalse(observed['active'])
            self.assertEqual(observed['route_lifecycle'], {
                'phase': 'revoking', 'teardown_pending': True, 'poisoned': False})
            self.assertNotIn(lease['token'], json.dumps(observed))
            self.assertNotIn(lease['session'], json.dumps(observed))

            status, snapshot = self.request('/api/v1/session')
            self.assertEqual(status, 200)
            self.assertEqual(snapshot['quest_audio_lifecycle'], {
                'phase': 'revoking', 'teardown_pending': True, 'poisoned': False})
            self.assertEqual(snapshot['quest_audio'], {'route_lifecycle': {
                'phase': 'revoking', 'teardown_pending': True, 'poisoned': False}})
            self.assertNotIn(lease['token'], json.dumps(snapshot))
            self.assertNotIn(lease['session'], json.dumps(snapshot))
        finally:
            release.set()
            if 'cancel_thread' in locals():
                cancel_thread.join(2)
            route.wait_teardown(2)
        self.assertNotIn('error', cancel_result, cancel_result)
        self.assertEqual(cancel_result['value'][0], 200)

    def test_request_does_not_wait_or_bind_while_previous_teardown_is_pending(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        route = self.server.quest_audio_route
        receiver = route.control._receiver
        entered, release = threading.Event(), threading.Event()
        original_stop = receiver.stop

        def blocked_stop(epoch, timeout=5):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('receiver stop gate timed out')
            return original_stop(epoch, timeout)

        receiver.stop = blocked_stop
        cancel_result, retry_result = {}, {}

        def cancel():
            try:
                cancel_result['value'] = self.request('/api/v1/quest-audio/cancel', lease)
            except Exception as exc:
                cancel_result['error'] = exc

        def retry():
            started = time.monotonic()
            try:
                retry_result['value'] = self.request('/api/v1/quest-audio/request', {})
            except Exception as exc:
                retry_result['error'] = exc
            retry_result['elapsed'] = time.monotonic() - started

        try:
            cancel_thread = threading.Thread(target=cancel, daemon=True)
            cancel_thread.start()
            self.assertTrue(entered.wait(1), 'teardown did not reach receiver stop')
            retry_thread = threading.Thread(target=retry, daemon=True)
            retry_thread.start()
            retry_thread.join(1)
            self.assertFalse(retry_thread.is_alive(), 'request waited for pending teardown')
            self.assertEqual(retry_result['value'][0], 409)
            self.assertIn('teardown pending', retry_result['value'][1]['error'])
            self.assertLess(retry_result['elapsed'], 1)
            self.assertEqual(route.control.snapshot()['phase'], 'revoking')
            self.assertIsNone(route.binding)
        finally:
            release.set()
            if 'cancel_thread' in locals():
                cancel_thread.join(2)
            route.wait_teardown(2)
        self.assertNotIn('error', cancel_result, cancel_result)
        self.assertEqual(cancel_result['value'][0], 200)

    def test_status_response_write_does_not_hold_state_lock(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        write_entered = threading.Event()
        release_write = threading.Event()
        original_respond = self.server.RequestHandlerClass.respond

        def gated_respond(handler, status, data):
            if handler.path.startswith('/api/v1/quest-audio/status'):
                write_entered.set()
                if not release_write.wait(2):
                    raise TimeoutError('test response gate timed out')
            return original_respond(handler, status, data)

        self.server.RequestHandlerClass.respond = gated_respond
        result = {}

        def request_status():
            try:
                result['value'] = self.request('/api/v1/quest-audio/status', lease)
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_status, daemon=True)
        requester.start()
        acquired = False
        try:
            self.assertTrue(write_entered.wait(2), 'status response did not reach gated write')
            acquired = self.server.state.lock.acquire(timeout=1)
            self.assertTrue(acquired, 'status HTTP response write held State.lock')
        finally:
            if acquired:
                self.server.state.lock.release()
            release_write.set()
            requester.join(3)
            self.server.RequestHandlerClass.respond = original_respond
        self.assertFalse(requester.is_alive(), 'status request did not finish after releasing response gate')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)

    def test_attached_response_write_does_not_hold_state_lock(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = bootstrap['seek_barrier']
        status, landed = self.request('/api/v1/readiness', dict(
            capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier))
        self.assertEqual(status, 200)
        self.assertFalse(landed['playing'])
        self.assertEqual(self.server.quest_audio_route.phase, 'await_attach')

        write_entered = threading.Event()
        release_write = threading.Event()
        original_respond = self.server.RequestHandlerClass.respond

        def gated_respond(handler, status, data):
            if handler.path.startswith('/api/v1/quest-audio/attached'):
                write_entered.set()
                if not release_write.wait(2):
                    raise TimeoutError('test response gate timed out')
            return original_respond(handler, status, data)

        self.server.RequestHandlerClass.respond = gated_respond
        result = {}

        def request_attached():
            try:
                result['value'] = self.request('/api/v1/quest-audio/attached', lease)
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_attached, daemon=True)
        requester.start()
        acquired = False
        try:
            self.assertTrue(write_entered.wait(2), 'attached response did not reach gated write')
            acquired = self.server.state.lock.acquire(timeout=1)
            self.assertTrue(acquired, 'attached HTTP response write held State.lock')
        finally:
            if acquired:
                self.server.state.lock.release()
            release_write.set()
            requester.join(3)
            self.server.RequestHandlerClass.respond = original_respond
        self.assertFalse(requester.is_alive(), 'attached request did not finish after releasing response gate')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)
        self.assertTrue(result['value'][1]['playing'])

    def test_session_snapshot_response_write_does_not_hold_state_lock(self):
        self.assertEqual(self.request('/api/v1/session')[0], 200)
        write_entered = threading.Event()
        release_write = threading.Event()
        original_respond = self.server.RequestHandlerClass.respond

        def gated_respond(handler, status, data):
            if handler.path.split('?', 1)[0] == '/api/v1/session' and handler.command == 'GET':
                write_entered.set()
                if not release_write.wait(2):
                    raise TimeoutError('test response gate timed out')
            return original_respond(handler, status, data)

        self.server.RequestHandlerClass.respond = gated_respond
        result = {}

        def request_snapshot():
            try:
                result['value'] = self.request('/api/v1/session')
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_snapshot, daemon=True)
        requester.start()
        acquired = False
        try:
            self.assertTrue(write_entered.wait(2), 'session response did not reach gated write')
            acquired = self.server.state.lock.acquire(timeout=1)
            self.assertTrue(acquired, 'session HTTP response write held State.lock')
        finally:
            if acquired:
                self.server.state.lock.release()
            release_write.set()
            requester.join(3)
            self.server.RequestHandlerClass.respond = original_respond
        self.assertFalse(requester.is_alive(), 'session request did not finish after releasing response gate')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)

    def test_observer_snapshot_response_write_does_not_hold_state_lock(self):
        observer_token = 'ab' * 32
        self.assertEqual(self.request('/api/v1/quest-audio/observe', token=observer_token)[0], 200)
        write_entered = threading.Event()
        release_write = threading.Event()
        original_respond = self.server.RequestHandlerClass.respond

        def gated_respond(handler, status, data):
            if handler.path.split('?', 1)[0] == '/api/v1/quest-audio/observe' and handler.command == 'GET':
                write_entered.set()
                if not release_write.wait(2):
                    raise TimeoutError('test response gate timed out')
            return original_respond(handler, status, data)

        self.server.RequestHandlerClass.respond = gated_respond
        result = {}

        def request_observer():
            try:
                result['value'] = self.request('/api/v1/quest-audio/observe', token=observer_token)
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_observer, daemon=True)
        requester.start()
        acquired = False
        try:
            self.assertTrue(write_entered.wait(2), 'observer response did not reach gated write')
            acquired = self.server.state.lock.acquire(timeout=1)
            self.assertTrue(acquired, 'observer HTTP response write held State.lock')
        finally:
            if acquired:
                self.server.state.lock.release()
            release_write.set()
            requester.join(3)
            self.server.RequestHandlerClass.respond = original_respond
        self.assertFalse(requester.is_alive(), 'observer request did not finish after releasing response gate')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)

    def test_quest_audio_request_response_write_does_not_hold_state_lock(self):
        write_entered = threading.Event()
        release_write = threading.Event()
        original_respond = self.server.RequestHandlerClass.respond

        def gated_respond(handler, status, data):
            if handler.path.split('?', 1)[0] == '/api/v1/quest-audio/request' and handler.command == 'POST':
                write_entered.set()
                if not release_write.wait(2):
                    raise TimeoutError('test response gate timed out')
            return original_respond(handler, status, data)

        self.server.RequestHandlerClass.respond = gated_respond
        result = {}

        def request_lease():
            try:
                result['value'] = self.request('/api/v1/quest-audio/request', {})
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_lease, daemon=True)
        requester.start()
        acquired = False
        try:
            self.assertTrue(write_entered.wait(2), 'request response did not reach gated write')
            acquired = self.server.state.lock.acquire(timeout=1)
            self.assertTrue(acquired, 'quest-audio request response write held State.lock')
        finally:
            if acquired:
                self.server.state.lock.release()
            release_write.set()
            requester.join(3)
            self.server.RequestHandlerClass.respond = original_respond
        self.assertFalse(requester.is_alive(), 'request did not finish after releasing response gate')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)

    def test_quest_audio_request_rejects_stale_preload_during_listener_setup(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockedListener:
            def __init__(self):
                self.closed = False

            def bind(self, address):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('listener bind gate timed out')

            def listen(self, backlog):
                pass

            def settimeout(self, timeout):
                pass

            def getsockname(self):
                return ('127.0.0.1', 45679)

            def accept(self):
                raise OSError('test listener is not connected')

            def close(self):
                self.closed = True

        listener = BlockedListener()
        session_route = self.server.quest_audio_route
        session_route_module = __import__('session_quest_route')
        request_result = {}
        isolated_socket = SimpleNamespace(
            AF_INET=socket.AF_INET,
            SOCK_STREAM=socket.SOCK_STREAM,
            socket=lambda *args, **kwargs: listener)

        def request_lease():
            try:
                request_result['value'] = self.request('/api/v1/quest-audio/request', {})
            except Exception as exc:
                request_result['error'] = exc

        with mock.patch.object(session_route_module, 'socket', isolated_socket):
            requester = threading.Thread(target=request_lease, daemon=True)
            requester.start()
            try:
                self.assertTrue(entered.wait(2), 'listener setup did not reach bind gate')
                with self.server.state.lock:
                    self.server.state.preload_epoch += 1
                release.set()
                requester.join(3)
                self.assertFalse(requester.is_alive(), 'request did not exit after setup gate release')
                self.assertNotIn('error', request_result)
                self.assertEqual(request_result['value'][0], 409)
                self.assertTrue(listener.closed)
                session_route.wait_teardown(2)
                self.assertIsNone(session_route.binding)
            finally:
                release.set()
                requester.join(3)

    def test_pc_audio_cannot_coexist(self):
        with self.assertRaises(ValueError):
            create_server('127.0.0.1', 0, [], b'x' * 32, enable_audio=True,
                          quest_audio_silent=True)

    def test_silent_commit_capture_bound_and_revocation(self):
        self.server.quest_audio_route._capture_limit = 128
        status, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual((status, lease['mode']), (200, 'silent_capture_v1'))
        self.server.state.tokens.add('other-authorized-bearer')
        self.assertEqual(self.request('/api/v1/quest-audio/status', lease,
                                      token='other-authorized-bearer')[0], 409)
        self.server.state.tokens.remove('other-authorized-bearer')
        self.assertEqual(self.request('/api/v1/quest-audio/test-commit', lease)[0], 409)
        status, start = self.request('/api/v1/quest-audio/start', lease)
        self.assertEqual(status, 200)
        barrier = start['seek_barrier']
        self.assertIsNotNone(barrier)
        self.server.state.readiness(self.token, dict(capability='seek_landing_v1',
                                    landed_pts_seconds=barrier['target_seconds'], **barrier))
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.server.quest_audio_route._silent_receiver.wait_ready(lease['epoch'], 2))
            self.assertEqual(self.request('/api/v1/quest-audio/status', lease, token='bad')[0], 401)
            status, result = self.request('/api/v1/quest-audio/test-commit', lease)
            self.assertEqual(status, 200)
            self.assertTrue(result['committed'])
            self.assertEqual(result['packets'], 0)
            packet = pack(2, struct.pack('>Qqq', 1, 1, 1) + frame())
            sender.sendall(packet * 4)
            capture = self.server.quest_audio_route._capture
            self.assertTrue(capture.written.wait(2))
            # Flush the receiver with a bounded wait for at least two packets.
            deadline = time.monotonic() + 2
            while capture.summary()['packets'] < 2 and time.monotonic() < deadline:
                time.sleep(.01)
            status, result = self.request('/api/v1/quest-audio/status', lease)
            self.assertEqual(status, 200)
            self.assertGreaterEqual(result['packets'], 2)
            self.assertEqual(result['bytes'], 128)
            self.assertTrue(result['truncated'])
            self.assertEqual(set(result), {'ready', 'committed', 'packets', 'bytes', 'truncated'})
            self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)
            self.assertTrue(capture.closed)
            self.assertEqual(self.request('/api/v1/quest-audio/status', lease)[0], 409)
        self.playback_factory.assert_not_called()

    def test_disconnect_revokes_and_pauses(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/start', lease)
        barrier = start['seek_barrier']
        self.server.state.readiness(self.token, dict(capability='seek_landing_v1',
                                    landed_pts_seconds=barrier['target_seconds'], **barrier))
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            snapshot = self.request('/api/v1/session')[1]
            if snapshot['quest_audio'] is None and not snapshot['playing']:
                break
            time.sleep(.01)
        self.assertIsNone(snapshot['quest_audio'])
        self.assertFalse(snapshot['playing'])
        self.assertEqual(self.request('/api/v1/quest-audio/status', lease)[0], 409)

    def test_expiry_observed_by_poll_cancels_pending_barrier(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, started = self.request('/api/v1/quest-audio/start', lease)
        self.assertIsNotNone(started['seek_barrier'])
        # Simulate the coordinator timer winning before the listener cleanup.
        route = self.server.quest_audio_route
        route.control._route._expire(lease['epoch'])
        self.assertIsNotNone(route.binding)
        status, snapshot = self.request('/api/v1/session')
        self.assertEqual(status, 200)
        if snapshot['quest_audio'] is not None:
            self.assertEqual(snapshot['quest_audio']['route_lifecycle']['phase'], 'revoking')
            self.assertTrue(snapshot['quest_audio']['route_lifecycle']['teardown_pending'])
        self.assertIsNone(snapshot['seek_barrier'])
        self.assertFalse(snapshot['playing'])
        self.assertEqual(self.request('/api/v1/quest-audio/start', lease)[0], 409)

    def test_expiry_observed_by_poll_pauses_playing_session(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, started = self.request('/api/v1/quest-audio/start', lease)
        barrier = started['seek_barrier']
        result = self.server.state.readiness(self.token, dict(capability='seek_landing_v1',
                           landed_pts_seconds=barrier['target_seconds'], **barrier))
        self.assertTrue(result['playing'])
        route = self.server.quest_audio_route
        route.control._route._expire(lease['epoch'])
        status, snapshot = self.request('/api/v1/session')
        self.assertEqual(status, 200)
        if snapshot['quest_audio'] is not None:
            self.assertEqual(snapshot['quest_audio']['route_lifecycle']['phase'], 'revoking')
            self.assertTrue(snapshot['quest_audio']['route_lifecycle']['teardown_pending'])
        self.assertFalse(snapshot['playing'])

    def test_bootstrap_landing_attach_then_capture_without_second_seek(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        status, result = self.request('/api/v1/quest-audio/bootstrap', lease)
        self.assertEqual(status, 200)
        self.assertFalse(result['playing'])
        barrier = result['seek_barrier']
        self.assertIsNotNone(barrier)
        before_landing = self.request('/api/v1/session')[1]
        self.assertEqual(before_landing['quest_audio']['phase'], 'landing')
        self.assertEqual(before_landing['seek_barrier'], barrier)
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        status, landed = self.request('/api/v1/readiness', ack)
        self.assertEqual(status, 200)
        self.assertFalse(landed['playing'])
        self.assertIsNone(landed['seek_barrier'])
        # Clients reject a changed barrier at the same revision.
        self.assertGreater(landed['revision'], result['revision'])
        after_landing = self.request('/api/v1/session')[1]
        self.assertEqual(after_landing['quest_audio']['phase'], 'await_attach')
        self.assertIsNone(after_landing['seek_barrier'])
        self.assertGreater(after_landing['revision'], before_landing['revision'])
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 409)
        unchanged = self.request('/api/v1/session')[1]
        self.assertEqual(unchanged['revision'], after_landing['revision'])
        self.assertFalse(unchanged['playing'])
        status, released = self.request('/api/v1/quest-audio/attached', lease)
        self.assertEqual(status, 200)
        self.assertTrue(released['playing'])
        self.assertIsNone(released['seek_barrier'])
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'playing')
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.server.quest_audio_route._silent_receiver.wait_ready(lease['epoch'], 2))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                status, diagnostic = self.request('/api/v1/quest-audio/status', lease)
                if status == 200 and diagnostic['committed']:
                    break
                time.sleep(.01)
            self.assertTrue(diagnostic['committed'])
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 1, 1) + frame()) * 3)
            self.assertTrue(self.server.quest_audio_route._capture.written.wait(2))
            self.assertGreater(self.request('/api/v1/quest-audio/status', lease)[1]['packets'], 0)
            code, observed = self.request('/api/v1/quest-audio/observe', token='ab' * 32)
            self.assertEqual(code, 200)
            self.assertGreater(observed['packets'], 0)
            self.assertNotIn(lease['session'], json.dumps(observed))
            self.assertNotIn(lease['token'], json.dumps(observed))
            self.assertNotIn(self.token, json.dumps(observed))

    def test_observer_cannot_control_or_read_full_session(self):
        observer = 'ab' * 32
        _, lease = self.request('/api/v1/quest-audio/request', {})
        for path, body in [('/api/v1/session', None), ('/api/v1/session', {'playing': False}),
                           ('/api/v1/quest-audio/cancel', lease),
                           ('/api/v1/quest-audio/bootstrap', lease),
                           ('/api/v1/quest-audio/test-commit', lease),
                           ('/api/v1/quest-audio/status', lease)]:
            self.assertEqual(self.request(path, body, token=observer)[0], 401, path)
        self.assertEqual(self.request('/api/v1/quest-audio/observe', token='bad')[0], 401)
        self.assertEqual(self.request('/api/v1/quest-audio/observe', token=observer)[0], 200)
        self.assertIsNotNone(self.server.quest_audio_route.binding)

    def test_observer_requires_explicit_silent_mode(self):
        with self.assertRaises(ValueError):
            create_server('127.0.0.1', 0, [], b'x' * 32, quest_audio_observer_token='ab' * 32)
        with self.assertRaises(ValueError):
            create_server('127.0.0.1', 0, [], b'x' * 32, quest_audio_silent=True,
                          quest_audio_observer_token='short')

    def test_bootstrap_rejects_stale_attach_after_seek(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, result = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = result['seek_barrier']
        self.request('/api/v1/readiness', dict(capability='seek_landing_v1',
                     landed_pts_seconds=barrier['target_seconds'], **barrier))
        self.assertEqual(self.request('/api/v1/session', {'position': 2})[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        self.assertFalse(self.request('/api/v1/session')[1]['playing'])

    def test_bootstrap_expired_readiness_fails_closed(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, result = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = result['seek_barrier']
        self.request('/api/v1/readiness', dict(capability='seek_landing_v1',
                     landed_pts_seconds=barrier['target_seconds'], **barrier))
        self.server.state.readiness_clients[self.token] = time.monotonic() - 1
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        snapshot = self.request('/api/v1/session')[1]
        self.assertIsNone(snapshot['quest_audio'])
        self.assertFalse(snapshot['playing'])

    def test_bootstrap_cancel_after_landing_cannot_attach_or_resume(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        status, landed = self.request('/api/v1/readiness', ack)
        self.assertEqual(status, 200)
        self.assertGreater(landed['revision'], start['revision'])
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'await_attach')
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        snapshot = self.request('/api/v1/session')[1]
        self.assertFalse(snapshot['playing'])
        self.assertIsNone(snapshot['quest_audio'])
        self.assertIsNone(snapshot['seek_barrier'])

    def test_bootstrap_expiry_after_landing_cannot_attach_or_resume(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        status, landed = self.request('/api/v1/readiness', ack)
        self.assertEqual(status, 200)
        self.assertGreater(landed['revision'], start['revision'])
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'await_attach')
        # Force coordinator expiry before its listener-cleanup callback.
        self.server.quest_audio_route.control._route._expire(lease['epoch'])
        status, snapshot = self.request('/api/v1/session')
        self.assertEqual(status, 200)
        self.assertFalse(snapshot['playing'])
        self.assertIsNone(snapshot['quest_audio'])
        self.assertIsNone(snapshot['seek_barrier'])
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)

    def test_expired_unobserved_lease_allows_fresh_request(self):
        _, old = self.request('/api/v1/quest-audio/request', {})
        # The coordinator can expire before the listener cleanup or a session poll.
        self.server.quest_audio_route.control._route._expire(old['epoch'])
        status, fresh = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(status, 200)
        self.assertNotEqual(fresh['epoch'], old['epoch'])
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', old)[0], 409)
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', fresh)[0], 200)

    def test_bootstrap_requires_all_enrolled_landing_acks(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60,
                                               sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, result = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = result['seek_barrier']
        observed = self.request('/api/v1/quest-audio/observe', token='ab' * 32)[1]
        self.assertEqual((observed['preload_enrolled'], observed['barrier_required'], observed['barrier_ready']), (2, 2, 0))
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        observed = self.request('/api/v1/quest-audio/observe', token='ab' * 32)[1]
        self.assertEqual((observed['barrier_required'], observed['barrier_ready']), (2, 1))
        self.assertNotIn(self.token, json.dumps(observed))
        self.assertNotIn(follower, json.dumps(observed))
        self.assertNotIn(barrier['token'], json.dumps(observed))
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'landing')
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'await_attach')
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease, token=follower)[0], 409)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)

    def test_two_participant_bootstrap_attach_and_silent_capture(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60,
                                               sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})

        status, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual((status, lease['mode']), (200, 'silent_capture_v1'))
        status, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        self.assertEqual(status, 200)
        barrier = bootstrap['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)

        # Neither participant alone may release the shared session.
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'landing')
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['phase'], 'await_attach')
        self.assertFalse(self.request('/api/v1/session')[1]['playing'])

        status, attached = self.request('/api/v1/quest-audio/attached', lease)
        self.assertEqual(status, 200)
        self.assertTrue(attached['playing'])
        self.assertEqual(self.server.quest_audio_route.phase, 'playing')

        # This is the app's TQA2 wire protocol, but it terminates only in the
        # bounded SilentCapture sink; create_server rejects PC audio with this mode.
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.server.quest_audio_route._silent_receiver.wait_ready(lease['epoch'], 2))
            deadline = time.monotonic() + 2
            status, route_status = self.request('/api/v1/quest-audio/status', lease)
            while not route_status['committed'] and time.monotonic() < deadline:
                time.sleep(.01)
                status, route_status = self.request('/api/v1/quest-audio/status', lease)
            self.assertEqual(status, 200)
            self.assertTrue(route_status['committed'])
            capture = self.server.quest_audio_route._capture
            packet = pack(2, struct.pack('>Qqq', 1, 1, 1) + frame())
            sender.sendall(packet * 3)
            self.assertTrue(capture.written.wait(2))
            deadline = time.monotonic() + 2
            status, captured = self.request('/api/v1/quest-audio/status', lease)
            while status == 200 and captured['packets'] == 0 and time.monotonic() < deadline:
                time.sleep(.01)
                status, captured = self.request('/api/v1/quest-audio/status', lease)
            self.assertEqual(status, 200)
            self.assertTrue(captured['committed'])
            self.assertGreater(captured['packets'], 0)
            self.assertGreater(captured['bytes'], 0)
            self.assertFalse(captured['truncated'])
            observed = self.request('/api/v1/quest-audio/observe', token='ab' * 32)[1]
            self.assertEqual(observed['preload_enrolled'], 2)
            self.assertGreater(observed['packets'], 0)
            self.assertNotIn(lease['token'], json.dumps(observed))
            self.assertNotIn(self.token, json.dumps(observed))
            self.assertNotIn(follower, json.dumps(observed))

    def test_ready_while_paused_does_not_auto_commit_and_cancel_fences_worker(self):
        _, lease = self.request('/api/v1/quest-audio/request', {})
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.server.quest_audio_route._silent_receiver.wait_ready(lease['epoch'], 2))
            time.sleep(.1)
            self.assertFalse(self.request('/api/v1/quest-audio/status', lease)[1]['committed'])
            self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/status', lease)[0], 409)
