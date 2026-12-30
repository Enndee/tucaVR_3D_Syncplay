"""Silent socket experiment for a post-commit packet permit; not production.

The peer is already authenticated by the test harness. This protocol does not
provide confidentiality, replay protection, an audio clock or a hardware flush.
It is intentionally incompatible with the installed TQA2 sender.
"""
import socket
import struct
import threading

from audio_commit_gate import CommitGate
from quest_audio_receiver import ProtocolError, read_exact, record, validate_ac3

MAGIC = b'TQX3'
PERMIT_KIND = 6
PACKET_KIND = 2


def framed(kind, payload):
    return struct.pack('>BI', kind, len(payload)) + payload


class SilentCommitWireLab:
    """One prepared socket and epoch, with a finite commit wait and silent sink."""

    def __init__(self, sink, epoch=1, timeout=2):
        if type(epoch) is not int or epoch <= 0 or not 0 < timeout <= 10:
            raise ValueError('invalid lab epoch or timeout')
        self.sink, self.epoch, self.timeout = sink, epoch, timeout
        self.gate = CommitGate()
        self.ready = threading.Event()
        self.committed = threading.Event()
        self._lock = threading.Lock()
        self._permit = None
        self._used = False

    def commit(self):
        with self._lock:
            if not self.ready.is_set() or self._used:
                raise RuntimeError('lab is not ready or already used')
            self._used = True
            self._permit = self.gate.commit(self.epoch)
            self.committed.set()

    def receive(self, sock):
        sock.settimeout(self.timeout)
        try:
            if read_exact(sock, 4) != MAGIC:
                raise ProtocolError('wrong lab protocol')
            self.ready.set()
            if not self.committed.wait(self.timeout):
                raise ProtocolError('commit timeout')
            with self._lock:
                permit = self._permit
            sock.sendall(framed(PERMIT_KIND, struct.pack('>Q', self.epoch) + permit))
            kind, data = record(sock)
            if kind != PACKET_KIND or len(data) < 41:
                raise ProtocolError('invalid permitted packet')
            epoch = struct.unpack('>Q', data[:8])[0]
            if not self.gate.allows(epoch, data[8:40]):
                raise ProtocolError('uncommitted or stale packet')
            validate_ac3(data[40:])
            self.sink.write(data[40:])
        finally:
            self.gate.revoke(self.epoch)
            self.sink.close()