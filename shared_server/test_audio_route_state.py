import tempfile
import unittest
import json
import socket
import struct
import threading
from pathlib import Path
from unittest import mock

from audio_route import AudioRouteCoordinator, RouteError
from server import State
from test_audio_route import PC, Receiver
from test_quest_audio_receiver import TOKEN, CFG, Sink, frame, pack
import quest_audio_receiver as wire
from session_quest_route import SessionQuestRoute


class StateRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'movie.mp4').write_bytes(b'test')
        self.pc = PC()
        self.receiver = Receiver(self.pc)
        self.route = AudioRouteCoordinator(self.pc, self.receiver, allow_quest=True)
        self.state = State([self.root], b'x' * 32, test_audio_route=self.route,
                           test_only_audio_route=True)
        root = self.state.library.browse()[0]['id']
        self.item = self.state.library.browse(root)[0]['id']
        self.state.update({'media_id': self.item, 'playing': True})

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def activate(self):
        epoch = self.state.test_request_audio_route('quest', 'device')
        self.state.test_audio_route_muted(epoch, 'device')
        self.state.test_audio_route_ready(epoch)
        self.state.test_audio_route_commit(epoch)
        self.assertTrue(self.receiver.active)
        self.assertFalse(self.pc.active)
        return epoch

    def test_option_requires_explicit_consent_and_disabled_pc(self):
        with self.assertRaises(ValueError):
            State([self.root], b'x' * 32, test_audio_route=self.route)
        with self.assertRaises(ValueError):
            State([self.root], b'x' * 32, True, test_audio_route=self.route,
                  test_only_audio_route=True)
        with self.assertRaises(ValueError):
            self.state.test_request_audio_route('pc')

    def test_raw_coordinator_request_prepares_outside_state_lock(self):
        entered, release = threading.Event(), threading.Event()
        pc = PC()

        class BlockedReceiver(Receiver):
            def prepare(self, epoch):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('receiver prepare gate timed out')
                super().prepare(epoch)

        receiver = BlockedReceiver(pc)
        coordinator = AudioRouteCoordinator(pc, receiver, allow_quest=True)
        state = State([self.root], b'x' * 32, test_audio_route=coordinator,
                      test_only_audio_route=True)
        root_id = state.library.browse()[0]['id']
        media_id = state.library.browse(root_id)[0]['id']
        state.update({'media_id': media_id, 'playing': True})
        result = {}

        def request():
            try:
                result['epoch'] = state.test_request_audio_route('quest', 'source')
            except Exception as exc:
                result['error'] = exc

        try:
            requester = threading.Thread(target=request, daemon=True)
            requester.start()
            self.assertTrue(entered.wait(1), 'receiver preparation did not reach its gate')
            acquired = state.lock.acquire(timeout=1)
            try:
                self.assertTrue(acquired, 'receiver.prepare ran while State.lock was held')
                state.update({'playing': False})
            finally:
                if acquired:
                    state.lock.release()
            self.assertTrue(coordinator.snapshot()['teardown_pending'])
            release.set()
            requester.join(2)
            self.assertFalse(requester.is_alive(), 'request did not finish after prepare gate release')
            self.assertIn('error', result)
            coordinator.wait_teardown(2)
            self.assertIsNone(receiver.epoch)
        finally:
            release.set()
            state.close()

    def test_state_update_snapshot_reports_pending_route_without_secrets(self):
        entered, release = threading.Event(), threading.Event()

        class BlockedReceiver(Receiver):
            def stop(self, epoch):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('receiver stop gate timed out')
                super().stop(epoch)

        pc = PC()
        receiver = BlockedReceiver(pc)
        coordinator = AudioRouteCoordinator(pc, receiver, allow_quest=True)
        state = State([self.root], b'x' * 32, allow_no_code=True,
                      test_audio_route=coordinator, test_only_audio_route=True)
        root_id = state.library.browse()[0]['id']
        media_id = state.library.browse(root_id)[0]['id']
        state.update({'media_id': media_id, 'playing': True})
        try:
            epoch = state.test_request_audio_route('quest', 'source')
            state.test_audio_route_muted(epoch, 'source')
            state.test_audio_route_ready(epoch)
            state.test_audio_route_commit(epoch)
            result = {}
            transition_done = threading.Event()

            def pause():
                result['snapshot'] = state.update({'playing': False})
                transition_done.set()

            transition = threading.Thread(target=pause)
            transition.start()
            self.assertTrue(entered.wait(1), 'receiver teardown did not reach its gate')
            self.assertTrue(transition_done.wait(1), 'State.update waited for receiver teardown')
            lifecycle = result['snapshot']['quest_audio_lifecycle']
            self.assertEqual(lifecycle, {
                'phase': 'revoking', 'teardown_pending': True, 'poisoned': False})
            self.assertNotIn('source', str(result['snapshot']))
        finally:
            release.set()
            if 'transition' in locals():
                transition.join(2)
            coordinator.wait_teardown(2)
            state.close()

    def test_pause_seek_media_change_and_close_revoke(self):
        epoch = self.activate()
        self.state.update({'position': 2})
        self.route.wait_teardown(2)
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)
        with self.assertRaises(RouteError):
            self.state.test_audio_route_ready(epoch)
        self.activate()
        self.state.update({'playing': False})
        self.route.wait_teardown(2)
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)
        with self.assertRaises(RuntimeError):
            self.state.test_request_audio_route('quest', 'device')
        self.state.update({'playing': True})
        self.activate()
        self.state.close()
        self.route.wait_teardown(2)
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)

    def test_disconnect_fenced_and_pauses_without_fallback(self):
        old = self.activate()
        self.route.wait_teardown(2)
        self.state.update({'position': 3})
        self.route.wait_teardown(2)
        current = self.activate()
        self.assertFalse(self.state.test_audio_route_failed(old))
        self.assertTrue(self.receiver.active)
        self.assertTrue(self.state.test_audio_route_failed(current))
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)
        self.assertFalse(self.state.snapshot()['playing'])
        self.assertFalse(self.pc.active)

    def test_state_request_runs_session_listener_setup_outside_state_lock(self):
        entered, release = threading.Event(), threading.Event()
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
                return ('127.0.0.1', 45681)

            def accept(self):
                raise OSError('test listener is not connected')

            def close(self):
                self.closed = True

        listener = BlockedListener()
        session_route = SessionQuestRoute(PC(), wire.StagedReceiver(
            TOKEN, lambda: Sink(), lambda epoch: None, test_only=True), enabled=True)
        state = State([self.root], b'x' * 32, allow_no_code=True,
                      test_audio_route=session_route, test_only_audio_route=True)
        session_route.bind(state)
        principal = state.join()
        root_id = state.library.browse()[0]['id']
        media_id = state.library.browse(root_id)[0]['id']
        state.update({'media_id': media_id, 'playing': True})

        def request():
            try:
                result['lease'] = state.test_request_audio_route('quest', principal)
            except Exception as exc:
                result['error'] = exc

        try:
            with mock.patch('session_quest_route.socket.socket', return_value=listener):
                requester = threading.Thread(target=request, daemon=True)
                requester.start()
                self.assertTrue(entered.wait(1), 'State route did not reach listener setup')
                acquired = state.lock.acquire(timeout=1)
                try:
                    self.assertTrue(acquired, 'State.test_request_audio_route held State.lock during listener setup')
                    state.update({'playing': False})
                finally:
                    if acquired:
                        state.lock.release()
                release.set()
                requester.join(2)
                self.assertFalse(requester.is_alive(), 'route setup did not end after listener gate release')
            session_route.wait_teardown(2)
            self.assertIn('error', result)
            self.assertNotIn('lease', result)
            self.assertTrue(listener.closed)
            self.assertIsNone(session_route.binding)
        finally:
            release.set()
            state.close()

    def test_state_transition_stays_nonblocking_while_listener_close_is_pending(self):
        entered, release_close, close_entered = (
            threading.Event(), threading.Event(), threading.Event())
        transition_done = threading.Event()

        class BlockedListener:
            def bind(self, address):
                pass

            def listen(self, backlog):
                pass

            def settimeout(self, timeout):
                pass

            def getsockname(self):
                return ('127.0.0.1', 45683)

            def accept(self):
                entered.set()
                release_close.wait(2)
                raise OSError('listener closed')

            def close(self):
                close_entered.set()
                if not release_close.wait(2):
                    raise TimeoutError('listener close gate timed out')

        listener = BlockedListener()
        route = SessionQuestRoute(PC(), wire.StagedReceiver(
            TOKEN, lambda: Sink(), lambda epoch: None, test_only=True), enabled=True)
        state = State([self.root], b'x' * 32, allow_no_code=True,
                      test_audio_route=route, test_only_audio_route=True)
        route.bind(state)
        principal = state.join()
        root_id = state.library.browse()[0]['id']
        media_id = state.library.browse(root_id)[0]['id']
        state.update({'media_id': media_id, 'playing': True})
        errors = []

        def request():
            try:
                state.test_request_audio_route('quest', principal)
            except Exception as exc:
                errors.append(exc)

        def pause():
            try:
                state.update({'playing': False})
            finally:
                transition_done.set()

        try:
            with mock.patch('session_quest_route.socket.socket', return_value=listener):
                requester = threading.Thread(target=request, daemon=True)
                requester.start()
                self.assertTrue(entered.wait(1), 'accept worker did not enter its gate')
                transition = threading.Thread(target=pause)
                transition.start()
                self.assertTrue(close_entered.wait(1), 'teardown worker did not begin listener close')
                self.assertTrue(route.control.snapshot()['teardown_pending'])
                with self.assertRaisesRegex(RouteError, 'teardown pending'):
                    route.control.reserve_quest('replacement', 'session')
                self.assertTrue(transition_done.wait(1), 'State transition waited for listener close')
                self.assertFalse(release_close.is_set(), 'listener close gate was released too early')
                acquired = threading.Event()

                def probe_state_lock():
                    with state.lock:
                        acquired.set()

                probe = threading.Thread(target=probe_state_lock)
                probe.start()
                try:
                    self.assertTrue(acquired.wait(1), 'listener close held State.lock')
                finally:
                    release_close.set()
                    transition.join(2)
                    requester.join(2)
                    probe.join(2)
                self.assertFalse(transition.is_alive())
                self.assertFalse(requester.is_alive())
            route.wait_teardown(2)
            self.assertEqual(len(errors), 0)
            self.assertEqual(route.control.snapshot()['phase'], 'idle')
        finally:
            release_close.set()
            state.close()


class StagedStateIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'movie.mp4').write_bytes(b'test')
        self.pc = PC()
        self.sinks = []
        self.failure_done = threading.Event()
        self.write_done = threading.Event()
        self.worker_errors = []

        test = self
        class ObservedSink(Sink):
            def write(self, data):
                super().write(data)
                test.write_done.set()

        def factory():
            sink = ObservedSink()
            self.sinks.append(sink)
            return sink

        def failed(epoch):
            try:
                self.state.test_audio_route_failed(epoch)
            finally:
                self.failure_done.set()

        self.receiver = wire.StagedReceiver(TOKEN, factory, failed, test_only=True)
        self.route = AudioRouteCoordinator(self.pc, self.receiver, allow_quest=True)
        self.state = State([self.root], b'x' * 32, test_audio_route=self.route,
                           test_only_audio_route=True)
        root = self.state.library.browse()[0]['id']
        item = self.state.library.browse(root)[0]['id']
        self.state.update({'media_id': item, 'playing': True})
        self.left, self.right = socket.socketpair()
        self.left.settimeout(2)
        self.thread = None

    def tearDown(self):
        self.state.close()
        self.left.close()
        self.right.close()
        if self.thread:
            self.thread.join(2)
            self.assertFalse(self.thread.is_alive(), 'receiver worker did not stop')
        self.tmp.cleanup()

    def start_receiver(self):
        epoch = self.state.test_request_audio_route('quest', 'device')
        def receive():
            try:
                self.receiver.receive(epoch, self.right)
            except (wire.ProtocolError, OSError) as exc:
                self.worker_errors.append(exc)
        self.thread = threading.Thread(target=receive, daemon=True)
        self.thread.start()
        self.left.sendall(wire.MAGIC + pack(1, json.dumps(CFG).encode()) +
                          pack(3, struct.pack('>Q', 1)))
        self.assertEqual(wire.record(self.left), (5, struct.pack('>Q', 1)))
        self.assertTrue(self.receiver.wait_ready(epoch, 2), 'receiver never became ready')
        self.assertEqual(self.sinks[0].writes, [])
        self.state.test_audio_route_muted(epoch, 'device')
        self.state.test_audio_route_ready(epoch)
        self.state.test_audio_route_commit(epoch)
        self.left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
        self.assertTrue(self.write_done.wait(2), 'committed packet never reached sink')
        self.assertFalse(self.pc.active)
        return epoch

    def test_seek_stops_actual_receiver_and_fences_callbacks(self):
        epoch = self.start_receiver()
        self.state.update({'position': 5})
        self.route.wait_teardown(2)
        self.assertTrue(self.sinks[0].closed)
        self.assertEqual(self.route.snapshot()['owner'], 'none')
        self.assertFalse(self.state.test_audio_route_failed(epoch))
        self.assertTrue(self.state.snapshot()['playing'])
        self.assertFalse(self.pc.active)

    def test_transport_disconnect_revokes_and_pauses(self):
        self.start_receiver()
        self.left.close()
        self.assertTrue(self.failure_done.wait(3), 'disconnect callback not delivered')
        self.route.wait_teardown(2)
        self.route.wait_teardown(2)
        self.assertTrue(self.sinks[0].closed)
        self.assertFalse(self.state.snapshot()['playing'])
        self.assertEqual(self.route.snapshot()['owner'], 'none')
        self.assertFalse(self.pc.active)

    def test_state_transition_releases_lock_while_sink_write_is_blocked(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockedSink(Sink):
            def write(self, data):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError('test write release timed out')
                super().write(data)

        self.receiver.factory = BlockedSink
        epoch = self.state.test_request_audio_route('quest', 'device')
        def receive():
            try:
                self.receiver.receive(epoch, self.right)
            except (wire.ProtocolError, OSError):
                pass
        self.thread = threading.Thread(target=receive, daemon=True)
        self.thread.start()
        self.left.sendall(wire.MAGIC + pack(1, json.dumps(CFG).encode()) +
                          pack(3, struct.pack('>Q', 1)))
        self.assertEqual(wire.record(self.left), (5, struct.pack('>Q', 1)))
        self.assertTrue(self.receiver.wait_ready(epoch, 2))
        self.state.test_audio_route_muted(epoch, 'device')
        self.state.test_audio_route_ready(epoch)
        self.state.test_audio_route_commit(epoch)
        self.left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
        self.assertTrue(entered.wait(2), 'sink write did not block')
        returned = threading.Event()
        transition = threading.Thread(target=lambda: (self.state.update({'playing': False}), returned.set()))
        transition.start()
        try:
            self.assertTrue(returned.wait(1), 'State transition waited for blocked sink write')
            acquired = threading.Event()
            probe = threading.Thread(target=lambda: (self.state.lock.acquire(), acquired.set(), self.state.lock.release()))
            probe.start()
            self.assertTrue(acquired.wait(1), 'State.lock remained held after transition')
            self.assertTrue(self.route.snapshot()['teardown_pending'])
            with self.assertRaises(Exception):
                self.route.request('pc')
        finally:
            release.set()
            transition.join(2)
            self.route.wait_teardown(3)


if __name__ == '__main__':
    unittest.main()