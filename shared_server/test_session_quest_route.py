import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from server import State
from session_quest_route import SessionQuestRoute
from quest_audio_receiver import StagedReceiver, MAGIC, record
from test_audio_route import PC
from test_quest_audio_receiver import Sink, TOKEN, CFG, pack


class SessionQuestRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'a.mp4').write_bytes(b'a')
        self.sinks = []
        def factory():
            sink = Sink()
            self.sinks.append(sink)
            return sink
        self.pc = PC()
        self.receiver = StagedReceiver(TOKEN, factory, lambda epoch: None, test_only=True)
        self.route = SessionQuestRoute(self.pc, self.receiver, enabled=True)
        self.state = State([root], b'x' * 32, allow_no_code=True, test_audio_route=self.route,
                           test_only_audio_route=True)
        self.route.bind(self.state)
        self.source = self.state.join()
        root_id = self.state.library.browse()[0]['id']
        item = self.state.library.browse(root_id)[0]['id']
        self.state.update({'media_id': item, 'playing': True})

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_source_bound_and_session_change_revokes(self):
        lease = self.route.request(self.source)
        with self.assertRaises(RuntimeError):
            self.route.muted('other', lease['epoch'], lease['session'])
        with self.assertRaises(RuntimeError):
            self.route.muted(self.source, lease['epoch'], 'wrong')
        self.route.muted(self.source, lease['epoch'], lease['session'])
        with self.assertRaises(RuntimeError):
            self.route.commit(self.source, lease['epoch'], lease['session'])
        self.state.update({'position': 3})
        self.route.wait_teardown(2)
        with self.assertRaises(RuntimeError):
            self.route.muted(self.source, lease['epoch'], lease['session'])
        self.assertFalse(self.pc.active)

    def test_second_client_cannot_replace_selected_leader(self):
        other = self.state.join()
        lease = self.route.request(self.source)
        with self.assertRaisesRegex(RuntimeError, 'leader already selected'):
            self.route.request(other)
        self.route.muted(self.source, lease['epoch'], lease['session'])
        self.assertEqual(self.route.binding[0], lease['epoch'])
        self.state.update({'playing': False})
        self.route.wait_teardown(2)
        self.assertIsNone(self.route.binding)

    def test_blocked_listener_setup_does_not_hold_state_lock_or_publish_stale_lease(self):
        entered = threading.Event()
        release = threading.Event()
        result = {}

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
                return ('127.0.0.1', 45678)

            def accept(self):
                raise OSError('test listener is not connected')

            def close(self):
                self.closed = True

        listener = BlockedListener()

        def request():
            try:
                result['lease'] = self.route.request(self.source)
            except Exception as exc:
                result['error'] = exc

        with mock.patch('session_quest_route.socket.socket', return_value=listener):
            requester = threading.Thread(target=request, daemon=True)
            requester.start()
            self.assertTrue(entered.wait(1), 'listener bind did not reach gate')
            acquired = self.state.lock.acquire(timeout=1)
            try:
                self.assertTrue(acquired, 'listener bind held State.lock')
                self.state.update({'playing': False})
            finally:
                if acquired:
                    self.state.lock.release()
            self.assertTrue(self.route.control.snapshot()['teardown_pending'])
            release.set()
            requester.join(2)
            self.assertFalse(requester.is_alive(), 'request did not exit after bind release')

        self.route.wait_teardown(2)
        self.assertIn('error', result)
        self.assertNotIn('lease', result)
        self.assertTrue(listener.closed)
        self.assertIsNone(self.route.binding)
        self.assertEqual(self.route.control.snapshot()['phase'], 'idle')

    def test_teardown_acknowledgement_waits_for_accept_worker_exit(self):
        entered, release_close, release_accept, exited = (
            threading.Event(), threading.Event(), threading.Event(), threading.Event())

        class GatedListener:
            closed = False

            def bind(self, address):
                pass

            def listen(self, backlog):
                pass

            def settimeout(self, timeout):
                pass

            def getsockname(self):
                return ('127.0.0.1', 45680)

            def accept(self):
                entered.set()
                if not release_accept.wait(2):
                    raise TimeoutError('accept gate timed out')
                raise OSError('listener closed')

            def close(self):
                if not release_close.wait(2):
                    raise TimeoutError('listener close gate timed out')
                self.closed = True
                release_accept.set()

        listener = GatedListener()
        original_accept = self.route._accept

        def gated_accept(*args):
            try:
                original_accept(*args)
            finally:
                exited.set()

        with mock.patch('session_quest_route.socket.socket', return_value=listener), \
                mock.patch.object(self.route, '_accept', side_effect=gated_accept):
            lease = self.route.request(self.source)
            self.assertTrue(entered.wait(1), 'accept worker did not enter its gate')
            self.state.update({'playing': False})
            route_control = self.route.control
            self.assertTrue(route_control._route.snapshot()['teardown_pending'])
            with self.assertRaisesRegex(RuntimeError, 'teardown pending'):
                route_control.reserve_quest('replacement', 'session')
            release_close.set()
            self.route.wait_teardown(2)

        self.assertTrue(listener.closed)
        self.assertTrue(exited.is_set(), 'teardown was acknowledged before accept worker exit')
        self.assertIsNone(self.route.binding)
        self.assertEqual(self.route.control.snapshot()['phase'], 'idle')
        with self.assertRaises(RuntimeError):
            self.route.muted(self.source, lease['epoch'], lease['session'])

    def test_close_timeout_quarantines_listener_generation_and_releases_state_lock(self):
        entered, release = threading.Event(), threading.Event()

        class BlockedListener:
            def bind(self, address):
                pass

            def listen(self, backlog):
                pass

            def settimeout(self, timeout):
                pass

            def getsockname(self):
                return ('127.0.0.1', 45684)

            def accept(self):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('accept gate timed out')
                raise OSError('listener closed')

            def close(self):
                if not release.wait(2):
                    raise TimeoutError('listener close gate timed out')

        listener = BlockedListener()
        route = self.route
        with mock.patch('session_quest_route.socket.socket', return_value=listener):
            lease = route.request(self.source)
            self.assertTrue(entered.wait(1), 'accept worker did not start')
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                route.close(timeout=.01)

        self.assertTrue(route.state.lock.acquire(timeout=1), 'close timeout retained State.lock')
        route.state.lock.release()
        snapshot = route.control.snapshot()
        self.assertEqual(snapshot['phase'], 'quarantined')
        self.assertTrue(snapshot['poisoned'])
        release.set()
        self.assertTrue(route.control._route._last_ticket.done.wait(1),
                        'late listener teardown did not complete')
        self.assertEqual(route.control.snapshot()['phase'], 'quarantined')
        self.assertTrue(route.control.snapshot()['poisoned'])
        with self.assertRaisesRegex(RuntimeError, 'locked'):
            route.control.reserve_quest('replacement', 'session')
        with self.assertRaises(RuntimeError):
            route.muted(self.source, lease['epoch'], lease['session'])

    def test_paused_session_can_prepare_but_cannot_commit_and_play_revokes(self):
        self.state.update({'playing': False})
        lease = self.route.request(self.source)
        self.route.muted(self.source, lease['epoch'], lease['session'])
        with self.assertRaisesRegex(RuntimeError, 'session is paused'):
            self.route.commit(self.source, lease['epoch'], lease['session'])
        self.state.update({'playing': True})
        self.route.wait_teardown(2)
        self.assertIsNone(self.route.binding)
        with self.assertRaises(RuntimeError):
            self.route.muted(self.source, lease['epoch'], lease['session'])

    def ready_paused_session(self):
        self.state.preload_participants = 1
        self.state.update({'playing': False, 'preload_required': True})
        self.state.preload_clients[self.source] = dict(
            mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)

    def test_silent_grant_preserves_only_authorized_start(self):
        self.ready_paused_session()
        self.state.readiness(self.source, {'capability': 'seek_landing_v1'})
        lease = self.route.request(self.source)
        grant = self.route.grant_silent_start(self.source, lease['epoch'], lease['session'])
        self.route.start_silent(self.source, lease['epoch'], lease['session'], grant)
        self.assertEqual(self.route.binding[0], lease['epoch'])
        self.assertEqual(self.route.binding[-1], self.state.revision)
        with self.assertRaises(RuntimeError):
            self.route.start_silent(self.source, lease['epoch'], lease['session'], grant)
        self.assertFalse(self.pc.active)
        self.state.update({'playing': False})
        self.route.wait_teardown(2)
        self.assertIsNone(self.route.binding)

    def test_silent_grant_rejects_changed_roster_and_expired_readiness(self):
        for change in ('roster', 'expiry'):
            with self.subTest(change=change):
                self.ready_paused_session()
                self.route.wait_teardown(2)
                lease = self.route.request(self.source)
                grant = self.route.grant_silent_start(self.source, lease['epoch'], lease['session'])
                if change == 'roster':
                    other = self.state.join()
                    self.state.preload_clients[other] = dict(
                        mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
                else:
                    self.state.preload_clients[self.source]['expiry'] = time.monotonic() - 1
                with self.assertRaises(RuntimeError):
                    self.route.start_silent(self.source, lease['epoch'], lease['session'], grant)
                self.assertIsNone(self.route.binding)
                self.assertFalse(self.pc.active)

    def test_silent_start_tracks_barrier_release(self):
        self.ready_paused_session()
        self.state.readiness(self.source, {'capability': 'seek_landing_v1'})
        lease = self.route.request(self.source)
        grant = self.route.grant_silent_start(self.source, lease['epoch'], lease['session'])
        start = self.route.start_silent(self.source, lease['epoch'], lease['session'], grant)
        self.assertFalse(start['playing'])
        self.assertIsNotNone(start['seek_barrier'])
        self.state.readiness(self.source, dict(capability='seek_landing_v1',
                             landed_pts_seconds=start['seek_barrier']['target_seconds'],
                             **start['seek_barrier']))
        self.assertTrue(self.state.playing)
        self.assertEqual(self.route.binding[-1], self.state.revision)
        self.route.muted(self.source, lease['epoch'], lease['session'])
        self.assertFalse(self.pc.active)

    def test_receiver_listens_and_requires_mute_before_audio(self):
        lease = self.route.request(self.source)
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=2) as sock:
            cfg = dict(CFG, token=lease['token'])
            sock.sendall(MAGIC + pack(1, json.dumps(cfg).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sock), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.receiver.wait_ready(lease['epoch'], 2))
            with self.assertRaises(RuntimeError):
                self.route.commit(self.source, lease['epoch'], lease['session'])
            self.route.muted(self.source, lease['epoch'], lease['session'])
            self.route.commit(self.source, lease['epoch'], lease['session'])
            self.assertFalse(self.pc.active)
            self.state.update({'playing': False})
            self.route.wait_teardown(2)
            self.assertTrue(self.sinks[0].closed)

    def test_unauthorized_connection_does_not_consume_lease(self):
        lease = self.route.request(self.source)
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=2) as attacker:
            attacker.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token='ff' * 32)).encode()))
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                           pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.receiver.wait_ready(lease['epoch'], 2))
            self.route.muted(self.source, lease['epoch'], lease['session'])
            self.route.commit(self.source, lease['epoch'], lease['session'])
            self.assertFalse(self.pc.active)

    def test_all_participants_gate_commit_and_disconnect_stops_sink(self):
        follower = self.state.join()
        lease = self.route.request(self.source)
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=2) as sock:
            sock.settimeout(2)
            sock.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sock), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.receiver.wait_ready(lease['epoch'], 2))
            self.route.muted(self.source, lease['epoch'], lease['session'])
            with self.assertRaisesRegex(RuntimeError, 'all participants'):
                self.route.commit(self.source, lease['epoch'], lease['session'])
            with self.assertRaises(RuntimeError):
                self.route.muted(follower, lease['epoch'], 'wrong')
            self.route.muted(follower, lease['epoch'], lease['session'])
            self.route.commit(self.source, lease['epoch'], lease['session'])
            self.assertTrue(self.route.participant_unavailable(follower, lease['epoch'], lease['session']))
            self.route.wait_teardown(2)
            self.assertTrue(self.sinks[0].closed)
            self.assertIsNone(self.route.binding)
            # Every exact participant may complete its local mute cleanup after
            # the first participant has already initiated shared teardown.
            self.assertTrue(self.route.participant_unavailable(
                self.source, lease['epoch'], lease['session']))
            self.assertFalse(self.route.participant_unavailable(
                self.source, lease['epoch'] + 1, lease['session']))

    def test_join_and_stale_disconnect_cannot_reuse_acknowledgements(self):
        follower = self.state.join()
        old = self.route.request(self.source)
        self.route.muted(follower, old['epoch'], old['session'])
        self.state.join()  # State invalidates before enrolling the new token.
        self.route.wait_teardown(2)
        self.assertIsNone(self.route.binding)
        new = self.route.request(self.source)
        self.assertFalse(self.route.participant_unavailable(follower, old['epoch'], old['session']))
        self.assertEqual(self.route.binding[0], new['epoch'])
        with self.assertRaises(RuntimeError):
            self.route.muted(follower, old['epoch'], old['session'])
        self.assertFalse(self.state.playing)
        self.route.muted(self.source, new['epoch'], new['session'])
        with self.assertRaisesRegex(RuntimeError, 'session is paused'):
            self.route.commit(self.source, new['epoch'], new['session'])


if __name__ == '__main__':
    unittest.main()
