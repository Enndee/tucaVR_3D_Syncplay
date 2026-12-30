"""Experimental in-process packet admission gate; not wired to TQA2.

The permit must be delivered to the authenticated sender only after commit.
This gate is not encryption, replay protection, an audio clock, or a sink flush.
"""
import hmac
import secrets
import threading


class CommitGate:
    """Generate one fresh permit per monotonically increasing route epoch."""

    def __init__(self):
        self._lock = threading.Lock()
        self._epoch = 0
        self._permit = None

    def commit(self, epoch):
        if type(epoch) is not int or epoch <= 0:
            raise ValueError('positive integer epoch required')
        with self._lock:
            if epoch <= self._epoch:
                raise ValueError('stale or reused epoch')
            self._epoch = epoch
            self._permit = secrets.token_bytes(32)
            return self._permit

    def allows(self, epoch, permit):
        with self._lock:
            return (type(epoch) is int and epoch == self._epoch and
                    self._permit is not None and type(permit) is bytes and
                    hmac.compare_digest(self._permit, permit))

    def revoke(self, epoch):
        """A stale disconnect must not revoke a newer committed route."""
        with self._lock:
            if type(epoch) is not int or epoch != self._epoch:
                return False
            self._permit = None
            return True