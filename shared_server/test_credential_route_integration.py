import json
import socket
import struct
import threading
import unittest

import quest_audio_receiver as wire
from audio_route import RouteError
from route_control import ExperimentalRouteControl
from test_audio_route import PC
from test_quest_audio_receiver import TOKEN, CFG, Sink, frame, pack


class CredentialRouteIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.pc = PC()
        self.sinks = []
        self.failure = threading.Event()
        self.control_ref = []
        def factory():
            sink = Sink()
            self.sinks.append(sink)
            return sink
        def failed(epoch):
            self.control_ref[0].failed(epoch, 'source', 'session')
            self.failure.set()
        self.receiver = wire.StagedReceiver(TOKEN, factory, failed, test_only=True)
        self.control = ExperimentalRouteControl(self.pc, self.receiver, enabled=True)
        self.control_ref.append(self.control)
        self.addCleanup(self.control.invalidate)

    def test_real_receiver_credential_commit_disconnect_and_replay(self):
        self.control.request_pc()
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.control.request_quest('source', 'session')
        self.control.wait_teardown(2)
        epoch = self.control.request_quest('source', 'session')
        self.assertFalse(self.pc.active)
        token = self.control.issue_stream_credential(epoch, 'source', 'session')
        with self.assertRaises(RouteError):
            self.control.issue_stream_credential(epoch, 'source', 'session')
        with self.assertRaises(RouteError):
            self.control.receive(epoch, 'other', 'session', token, None)
        left, right = socket.socketpair()
        left.settimeout(2)
        errors = []
        def receive():
            try:
                self.control.receive(epoch, 'source', 'session', token, right)
            except (wire.ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right:
            worker = threading.Thread(target=receive)
            worker.start()
            cfg = dict(CFG, token=token)
            left.sendall(wire.MAGIC + pack(1, json.dumps(cfg).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(wire.record(left), (5, struct.pack('>Q', 1)))
            self.assertTrue(self.receiver.wait_ready(epoch, 2))
            with self.assertRaises(RouteError):
                self.control.receive(epoch, 'source', 'session', token, None)
            self.assertEqual(self.sinks[0].writes, [])
            self.control.muted(epoch, 'source', 'session')
            self.control.commit(epoch, 'source', 'session')
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()) + pack(4))
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(self.sinks[0].writes, [frame()])
            self.assertTrue(self.sinks[0].closed)
            self.assertEqual(self.control.snapshot()['owner'], 'none')
            self.assertFalse(self.pc.active)

    def test_claim_then_invalidate_before_socket_registration(self):
        epoch = self.control.request_quest('source', 'session')
        token = self.control.issue_stream_credential(epoch, 'source', 'session')
        entered, proceed = threading.Event(), threading.Event()
        original = self.receiver.receive
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(proceed.wait(2))
            return original(*args, **kwargs)
        self.receiver.receive = delayed
        errors = []
        left, right = socket.socketpair()
        def receive():
            try:
                self.control.receive(epoch, 'source', 'session', token, right)
            except Exception as exc:
                errors.append(exc)
        with left, right:
            worker = threading.Thread(target=receive)
            worker.start()
            self.assertTrue(entered.wait(2))
            self.control.invalidate()
            self.control.wait_teardown(2)
            next_epoch = self.control.request_quest('source', 'session')
            proceed.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], wire.ProtocolError)
            self.assertEqual(self.receiver.epoch, next_epoch)
            self.assertEqual(self.receiver.state, 'preparing')
            self.assertFalse(self.pc.active)

    def test_wrong_config_token_revokes_without_fallback(self):
        epoch = self.control.request_quest('source', 'session')
        token = self.control.issue_stream_credential(epoch, 'source', 'session')
        left, right = socket.socketpair()
        errors = []
        def receive():
            try:
                self.control.receive(epoch, 'source', 'session', token, right)
            except wire.ProtocolError as exc:
                errors.append(exc)
        with left, right:
            worker = threading.Thread(target=receive)
            worker.start()
            left.sendall(wire.MAGIC + pack(1, json.dumps(CFG).encode()))
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertEqual(self.control.snapshot()['owner'], 'none')
            self.assertFalse(self.pc.active)
            self.assertEqual(self.sinks, [])


if __name__ == '__main__':
    unittest.main()