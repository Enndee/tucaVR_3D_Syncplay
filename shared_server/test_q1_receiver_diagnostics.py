import json
import socket
import struct
import threading
import unittest

import quest_audio_receiver as receiver_module
from test_quest_audio_receiver import TOKEN, CFG, Sink, frame, pack


class Q1ReceiverDiagnosticsTests(unittest.TestCase):
    def test_staged_failure_keeps_category_private_and_reports_last_validated_record(self):
        receiver = receiver_module.StagedReceiver(
            TOKEN, Sink, lambda epoch: None, test_only=True)
        receiver.prepare(17)
        left, right = socket.socketpair()
        failures = []

        def run():
            try:
                receiver.receive(17, right)
            except (receiver_module.ProtocolError, OSError) as exc:
                failures.append(exc)

        try:
            with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
                worker = threading.Thread(target=run)
                worker.start()
                left.sendall(receiver_module.MAGIC +
                             pack(1, json.dumps(CFG).encode()) +
                             pack(3, struct.pack('>Q', 1)))
                self.assertEqual(receiver_module.record(left)[0], 5)
                left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                self.assertTrue(receiver.wait_ready(17, 2))
                # The staged receiver intentionally drops pre-commit audio, but
                # still counts validated records. Close without a protocol END.
                left.shutdown(socket.SHUT_WR)
                worker.join(2)
                self.assertFalse(worker.is_alive())
            self.assertTrue(failures)
            rendered = '\n'.join(captured.output)
            self.assertIn('unexpected EOF', rendered)
            self.assertNotIn(TOKEN, rendered)
            self.assertEqual(receiver.last_received_sequence, 1)
            self.assertEqual(receiver.failure_reason, 'unexpected EOF')
        finally:
            left.close()
            right.close()
            receiver.stop(17)

    def test_route_failure_detail_is_from_allowlisted_reason_and_sequence(self):
        from test_live_session_quest_route import LiveRouteTests

        case = LiveRouteTests(
            'test_route_diagnostics_distinguish_mute_ack_and_receiver_eof_without_identifiers')
        case.setUp()
        try:
            with case.assertLogs(level='INFO') as captured:
                follower = case.server.state.join()
                state = case.server.state
                state.preload_clients[follower] = dict(
                    mode='ready', expiry=receiver_module.time.monotonic() + 60,
                    sha256='a' * 64, size=1)
                state.readiness(follower, {'capability': 'seek_landing_v1'})
                _, lease = case.request('/api/v1/quest-audio/request', {})
                _, start = case.request('/api/v1/quest-audio/bootstrap', lease)
                barrier = start['seek_barrier']
                ack = dict(capability='seek_landing_v1',
                           landed_pts_seconds=barrier['target_seconds'], **barrier)
                case.assertEqual(case.request('/api/v1/readiness', ack)[0], 200)
                case.assertEqual(case.request('/api/v1/readiness', ack, token=follower)[0], 200)
                case.assertEqual(case.request('/api/v1/quest-audio/armed', lease)[0], 200)
                case.assertEqual(case.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
                case.assertEqual(case.request('/api/v1/quest-audio/attached', lease)[0], 200)
                case.assertEqual(case.request('/api/v1/quest-audio/muted', lease)[0], 200)
                with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
                    sender.sendall(receiver_module.MAGIC +
                                   pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                                   pack(3, struct.pack('>Q', 1)) +
                                   pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                    self.assertEqual(receiver_module.record(sender)[0], 5)
                    sender.shutdown(socket.SHUT_WR)
                    deadline = receiver_module.time.monotonic() + 3
                    while (case.server.quest_audio_route.control._receiver.last_received_sequence != 1
                           and receiver_module.time.monotonic() < deadline):
                        receiver_module.time.sleep(.01)
                    while case.server.quest_audio_route.binding is not None and receiver_module.time.monotonic() < deadline:
                        receiver_module.time.sleep(.01)
            rendered = '\n'.join(captured.output)
            case.assertIn('detail=unexpected_eof', rendered)
            case.assertIn('last_received_sequence=1', rendered)
            for private in (lease['token'], lease['session'], follower, state.media_id):
                case.assertNotIn(private, rendered)
            case.assertEqual(case.sinks, [])
        finally:
            case.tearDown()


if __name__ == '__main__':
    unittest.main()