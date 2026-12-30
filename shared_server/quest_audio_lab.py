"""Temporary loopback-only Quest audio lab; never connects to audio hardware.

Control credentials must be delivered over an independently authenticated channel.
This module deliberately does not implement a headset activation or mute ACK.
Use an isolated server process with PC audio disabled; this does not stop other
processes or prove acoustic silence. Never expose the plaintext stream to a LAN.
"""
import hashlib
import socket
import threading
import time

try:
    from .quest_audio_receiver import StagedReceiver
    from .route_control import ExperimentalRouteControl
except ImportError:
    from quest_audio_receiver import StagedReceiver
    from route_control import ExperimentalRouteControl


class SilentCapture:
    """Bounded in-memory capture of validated, committed AC-3 payloads only."""
    def __init__(self, limit=1024 * 1024):
        if type(limit) is not int or not 0 < limit <= 8 * 1024 * 1024:
            raise ValueError('invalid capture limit')
        self.limit = limit
        self.data = bytearray()
        self.packets = 0
        self.truncated = False
        self.closed = False
        self.lock = threading.Lock()
        self.written = threading.Event()

    def write(self, data):
        with self.lock:
            if self.closed:
                raise RuntimeError('capture closed')
            self.packets += 1
            remaining = self.limit - len(self.data)
            self.data.extend(data[:remaining])
            self.truncated |= len(data) > remaining
            self.written.set()

    def close(self):
        with self.lock:
            self.closed = True

    def summary(self):
        with self.lock:
            return dict(packets=self.packets, bytes=len(self.data),
                        sha256=hashlib.sha256(self.data).hexdigest(),
                        truncated=self.truncated, closed=self.closed)


class _NoAudioPC:
    def stop(self):
        pass

    def start(self, epoch):
        raise RuntimeError('lab forbids PC output')


class LoopbackLab:
    """One ephemeral loopback listener, one lease, one connection, no fallback.

    Caller is responsible for establishing that its selected client and session
    are authentic and that the mute acknowledgement is genuine. The lab never
    manufactures an acknowledgement. Tokens are returned only to the caller.
    """
    def __init__(self, source, session, *, enabled=False, timeout=10, capture_limit=1024*1024):
        if enabled is not True:
            raise ValueError('explicit lab opt-in required')
        self.capture = SilentCapture(capture_limit)
        self.receiver = StagedReceiver('0' * 64, lambda: self.capture,
                                       lambda epoch: self.control.failed(epoch, self.source, self.session),
                                       test_only=True)
        self.control = ExperimentalRouteControl(_NoAudioPC(), self.receiver, enabled=True, timeout=timeout)
        self.source, self.session = source, session
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(1)
        self.listener.settimeout(.2)
        self.timeout = timeout
        self.stopped = threading.Event()
        self.port = self.listener.getsockname()[1]
        self.epoch = None
        self.worker = None
        self.error = None

    def start(self):
        if self.epoch is not None:
            raise RuntimeError('lab is single-use')
        self.epoch = self.control.request_quest(self.source, self.session)
        token = self.control.issue_stream_credential(self.epoch, self.source, self.session)
        self.worker = threading.Thread(target=self._accept, args=(token,), daemon=True)
        self.worker.start()
        return self.epoch, token, self.port

    def _accept(self, token):
        try:
            deadline = time.monotonic() + self.timeout
            while True:
                if self.stopped.is_set() or time.monotonic() >= deadline:
                    raise TimeoutError('lab accept stopped or expired')
                try:
                    conn, address = self.listener.accept()
                    break
                except socket.timeout:
                    continue
            with conn:
                if address[0] != '127.0.0.1':
                    raise RuntimeError('non-loopback peer')
                self.control.receive(self.epoch, self.source, self.session, token, conn)
        except Exception as exc:
            self.error = type(exc).__name__  # never include credential or payload
            self.control.failed(self.epoch, self.source, self.session)
        finally:
            self.listener.close()

    def acknowledge_muted(self, epoch, source, session):
        """Only call after independently authenticating a real client mute ACK."""
        self.control.muted(epoch, source, session)

    def commit(self, timeout=5):
        if not self.receiver.wait_ready(self.epoch, timeout):
            raise RuntimeError('receiver did not become ready')
        self.control.commit(self.epoch, self.source, self.session)

    def close(self):
        self.stopped.set()
        self.control.invalidate()
        self.listener.close()
        if self.worker:
            self.worker.join(2)
            if self.worker.is_alive():
                raise RuntimeError('lab listener did not stop')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()