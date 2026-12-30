"""In-memory, one-use credentials for an experimental audio stream lease.

This is not a transport or a device identity system. The caller must authenticate
the control request and must revoke the lease on every session change. Plaintext
transport exposes these credentials to observers.
"""
import secrets
import threading
import time


class StreamCredentials:
    def __init__(self, ttl=10, *, clock=time.monotonic):
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 0 < ttl <= 60:
            raise ValueError('invalid credential lifetime')
        self._ttl, self._clock = ttl, clock
        self._lock = threading.Lock()
        self._entry = None

    def issue(self, epoch, source, session):
        if (type(epoch) is not int or epoch < 1 or not isinstance(source, str)
                or not source or not isinstance(session, str) or not session):
            raise ValueError('invalid binding')
        with self._lock:
            token = secrets.token_hex(32)
            self._entry = (token, epoch, source, session, self._clock() + self._ttl)
            return token

    def claim(self, token, epoch, source, session):
        if not isinstance(token, str) or not token.isascii() or type(epoch) is not int:
            return False
        with self._lock:
            entry = self._entry
            if entry is None:
                return False
            secret, expected_epoch, expected_source, expected_session, expires = entry
            if self._clock() >= expires:
                self._entry = None
                return False
            if (not secrets.compare_digest(secret, token) or epoch != expected_epoch
                    or source != expected_source or session != expected_session):
                return False
            self._entry = None
            return True

    def revoke(self):
        with self._lock:
            self._entry = None