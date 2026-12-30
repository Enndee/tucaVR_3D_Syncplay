import json
import socket
import struct
import threading
import unittest
from unittest.mock import patch

import quest_audio_receiver as r
from audio_route import AudioRouteCoordinator, RouteError
from test_audio_route import PC
from test_quest_audio_receiver import TOKEN, CFG, Sink, frame, pack


class IntegratedRouteTests(unittest.TestCase):
    def test_stop_fences_a_packet_waiting_to_write(self):
        validated = threading.Event()
        original_validate = r.validate_ac3
        sink = Sink()
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None, test_only=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(1, right)
            except (r.ProtocolError, OSError):
                pass
        def validate(data):
            original_validate(data)
            validated.set()
        with left, right, patch.object(r, 'validate_ac3', validate):
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(1, 2))
            receiver.commit(1)
            receiver.write_lock.acquire()
            try:
                left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                self.assertTrue(validated.wait(2))
                stopped = threading.Event()
                errors = []
                def stop():
                    try:
                        receiver.stop(1, timeout=2)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        stopped.set()
                stopper = threading.Thread(target=stop)
                stopper.start()
                self.assertTrue(receiver.cancel.wait(2))
            finally:
                receiver.write_lock.release()
            self.assertTrue(stopped.wait(3))
            stopper.join(2)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(sink.writes, [])

    def test_prepare_ready_commit_stop_and_stale_epoch(self):
        sinks, errors = [], []
        seen_second = threading.Event()
        original_validate = r.validate_ac3
        old_frame = frame()
        new_frame = frame()[:-1] + b'\x01'
        def validate(data):
            original_validate(data)
            if data == new_frame:
                seen_second.set()
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        route_ref = []
        receiver = r.StagedReceiver(TOKEN, factory,
                                    lambda epoch: route_ref[0].invalidate(epoch), test_only=True)
        route = AudioRouteCoordinator(PC(), receiver, allow_quest=True)
        route_ref.append(route)
        epoch = route.request('quest', 'headset')
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(epoch, right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right, patch.object(r, 'validate_ac3', validate):
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left), (5, struct.pack('>Q', 1)))
            self.assertTrue(receiver.wait_ready(epoch, 1))
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + old_frame) +
                         pack(2, struct.pack('>Qqq', 1, 1, 1) + new_frame))
            self.assertTrue(seen_second.wait(2))
            self.assertNotIn(old_frame, sinks[0].writes)
            route.headset_muted(epoch, 'headset')
            route.receiver_ready(epoch)
            route.commit(epoch)
            left.sendall(pack(2, struct.pack('>Qqq', 1, 2, 2) + new_frame))
            # A later END is ordered after the committed packet and invalidates route.
            left.sendall(pack(4))
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertIn(new_frame, sinks[0].writes)
            self.assertNotIn(old_frame, sinks[0].writes)
            self.assertTrue(sinks[0].closed)
            self.assertTrue(receiver.done.is_set())
            # Route invalidation is safe even while failure callback competes.
            route.invalidate(epoch)
            self.assertEqual(route.snapshot()['owner'], 'none')
            with self.assertRaises(RouteError):
                route.receiver_ready(epoch)
            receiver.stop(epoch)
            receiver.stop(epoch)
            next_epoch = route.request('quest', 'headset')
            receiver.stop(epoch)  # stale stop must not revoke the new preparation
            self.assertEqual(receiver.epoch, next_epoch)
            self.assertEqual(receiver.state, 'preparing')
            route.invalidate(next_epoch)

    def test_stop_while_failure_callback_waits_for_coordinator_lock(self):
        callback_entered = threading.Event()
        route_ref = []
        def callback(epoch):
            callback_entered.set()
            route_ref[0].invalidate(epoch)
        receiver = r.StagedReceiver(TOKEN, Sink, callback, test_only=True)
        route = AudioRouteCoordinator(PC(), receiver, allow_quest=True)
        route_ref.append(route)
        epoch = route.request('quest', 'headset')
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(epoch, right)
            except (r.ProtocolError, OSError):
                pass
        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            with route._lock:
                left.sendall(pack(4))
                self.assertTrue(callback_entered.wait(2))
                self.assertTrue(route.invalidate(epoch))
                worker.join(2)
                self.assertFalse(worker.is_alive())
            self.assertFalse(route.snapshot()['poisoned'])


if __name__ == '__main__':
    unittest.main()