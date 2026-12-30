import json
import socket
import struct
import unittest

import quest_audio_receiver as wire
from audio_route import RouteError
from quest_audio_lab import LoopbackLab, SilentCapture
from test_quest_audio_receiver import CFG, frame, pack


class LabTests(unittest.TestCase):
    def test_explicit_opt_in_and_capture_limit(self):
        with self.assertRaises(ValueError):
            LoopbackLab('device', 'session')
        capture = SilentCapture(5)
        capture.write(b'123456')
        self.assertEqual(capture.summary()['bytes'], 5)
        self.assertTrue(capture.summary()['truncated'])
        capture.close()
        with self.assertRaises(RuntimeError):
            capture.write(b'x')

    def test_real_loopback_staged_receiver_and_route(self):
        with LoopbackLab('device', 'session', enabled=True) as lab:
            epoch, token, port = lab.start()
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(wire.record(client), (5, struct.pack('>Q', 1)))
                with self.assertRaises(RouteError):
                    lab.commit()
                with self.assertRaises(RouteError):
                    lab.acknowledge_muted(epoch, 'wrong-device', 'session')
                lab.acknowledge_muted(epoch, 'device', 'session')  # simulated test ACK, not device evidence
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                self.assertTrue(lab.capture.written.wait(2))
                self.assertEqual(lab.capture.summary()['packets'], 1)
                self.assertEqual(lab.control.snapshot()['owner'], 'quest')
        self.assertTrue(lab.capture.summary()['closed'])
        self.assertEqual(lab.control.snapshot()['owner'], 'none')

    def test_close_without_peer(self):
        lab = LoopbackLab('device', 'session', enabled=True)
        lab.start()
        lab.close()
        self.assertFalse(lab.worker.is_alive())


if __name__ == '__main__':
    unittest.main()