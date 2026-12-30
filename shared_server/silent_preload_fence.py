"""Pure, silent-only preload lease fence; not an endpoint or audio route.

The host must hold the session lock when capturing and checking snapshots.  This
does not start playback, open sockets, mute devices, or authorize audio output.
"""
from dataclasses import dataclass
import secrets
import time


@dataclass(frozen=True, repr=False)
class PreloadSnapshot:
    media_id: str
    revision: int
    preload_epoch: int
    roster: frozenset
    playing: bool


class SilentPreloadFence:
    """Single-use authorization for a paused-to-playing debug transition.

    This object is deliberately independent of State until its lifecycle and
    roster hooks can be made atomic. A successful check is not a mute ACK.
    """
    def __init__(self, snapshot, principal, *, ttl=10, clock=time.monotonic):
        if (not isinstance(snapshot, PreloadSnapshot) or not snapshot.media_id or
                type(snapshot.revision) is not int or type(snapshot.preload_epoch) is not int or
                snapshot.playing is not False or not isinstance(snapshot.roster, frozenset) or
                not snapshot.roster or not isinstance(principal, str) or not principal or
                principal not in snapshot.roster or not 0 < ttl <= 30):
            raise ValueError('invalid paused preload snapshot')
        self._snapshot = snapshot
        self._principal = principal
        self._clock = clock
        self._expires = clock() + ttl
        self._nonce = secrets.token_urlsafe(32)
        self._consumed = False

    def grant(self):
        """Return the secret once to the authenticated selected principal only."""
        if self._consumed or self._nonce is None or self._clock() >= self._expires:
            raise RuntimeError('lease unavailable')
        nonce, self._nonce = self._nonce, None
        self._grant = nonce
        return nonce

    def authorize_start(self, principal, nonce, snapshot):
        """Consume even on failure; caller must atomically perform transition."""
        if self._consumed:
            raise RuntimeError('lease unavailable')
        self._consumed = True
        expected = getattr(self, '_grant', None)
        self._grant = None
        self._nonce = None
        if (self._clock() >= self._expires or principal != self._principal or
                not isinstance(nonce, str) or expected is None or
                not secrets.compare_digest(nonce, expected) or snapshot != self._snapshot):
            raise RuntimeError('stale or unauthorized silent lease')

    def invalidate(self):
        self._consumed = True
        self._nonce = None
        self._grant = None