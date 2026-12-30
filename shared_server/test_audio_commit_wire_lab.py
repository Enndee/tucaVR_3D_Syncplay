import socket
import struct
import threading
import unittest

from audio_commit_wire_lab import MAGIC, PACKET_KIND, PERMIT_KIND, SilentCommitWireLab, framed
from quest_audio_receiver import ProtocolError, record
from test_quest_audio_receiver import Sink, frame


class CommitWireLabTests(unittest.TestCase):
    def run_exchange(self, *, buffered=False, wrong_epoch=False):
        sink = Sink()
        lab = SilentCommitWireLab(sink)
        errors = []
        left, right = socket.socketpair()
        def receive():
            try:
                lab.receive(right)
            except (ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right:
            left.settimeout(2)
            worker = threading.Thread(target=receive)
            worker.start()
            left.sendall(MAGIC)
            self.assertTrue(lab.ready.wait(2))
            if buffered:
                left.sendall(framed(PACKET_KIND, struct.pack('>Q', 1) + bytes(32) + frame()))
            lab.commit()
            kind, payload = record(left)
            self.assertEqual(kind, PERMIT_KIND)
            epoch, permit = struct.unpack('>Q', payload[:8])[0], payload[8:]
            self.assertEqual(len(permit), 32)
            if not buffered:
                left.sendall(framed(PACKET_KIND, struct.pack('>Q', epoch + int(wrong_epoch)) + permit + frame()))
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertTrue(sink.closed)
        return sink, errors

    def test_valid_committed_packet_reaches_silent_sink(self):
        sink, errors = self.run_exchange()
        self.assertEqual(errors, [])
        self.assertEqual(sink.writes, [frame()])

    def test_bytes_queued_before_commit_are_not_admitted_after_commit(self):
        sink, errors = self.run_exchange(buffered=True)
        self.assertEqual(sink.writes, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ProtocolError)

    def test_wrong_epoch_fails_closed(self):
        sink, errors = self.run_exchange(wrong_epoch=True)
        self.assertEqual(sink.writes, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ProtocolError)

    def test_commit_requires_ready_and_is_one_shot(self):
        lab = SilentCommitWireLab(Sink())
        with self.assertRaises(RuntimeError):
            lab.commit()
        lab.ready.set()
        lab.commit()
        with self.assertRaises(RuntimeError):
            lab.commit()


if __name__ == '__main__':
    unittest.main()