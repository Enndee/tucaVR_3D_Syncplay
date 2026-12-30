"""Explicit in-process, loopback-only, silent shared-preload experiment.

No HTTP endpoint, audio hardware, production route, or automatic unmute. Deliver
the returned grant privately; the caller must verify the exact paused reload.
"""
import secrets

try:
    from .quest_audio_lab import LoopbackLab
    from .silent_preload_fence import PreloadSnapshot, SilentPreloadFence
except ImportError:
    from quest_audio_lab import LoopbackLab
    from silent_preload_fence import PreloadSnapshot, SilentPreloadFence


class StagedPreloadLab:
    def __init__(self, *, enabled=False, timeout=10):
        if enabled is not True or not 0 < timeout <= 30:
            raise ValueError('explicit silent lab opt-in and bounded timeout required')
        self.timeout = timeout
        self.state = None
        self.lab = None
        self.fence = None
        self.source = None
        self.session = None
        self.roster = None
        self.revision = None
        self.preload_epoch = None
        self._authorizing = False
        self._phase = 'idle'

    def bind(self, state):
        with state.lock:
            if (self.state is not None or state.closed or state._test_audio_route is not self
                    or state.audio_enabled or state.audio_owner != 'none'):
                raise RuntimeError('exclusive silent session required')
            self.state = state

    def _snapshot(self):
        s = self.state
        return PreloadSnapshot(s.media_id, s.revision, s.preload_epoch,
                               frozenset(s.preload_clients), s.playing)

    def arm(self, source, media_id, revision, preload_epoch):
        s = self.state
        if s is None:
            raise RuntimeError('bind first')
        with s.lock:
            snap = self._snapshot()
            if (self._phase != 'idle' or s.closed or s.playing or s.seek_barrier or
                    not s.preload_required or not s._preload_ready() or
                    not isinstance(source, str) or not s.authorized(source) or
                    source not in snap.roster or (media_id, revision, preload_epoch) !=
                    (snap.media_id, snap.revision, snap.preload_epoch)):
                raise RuntimeError('paused ready preload session required')
            self.source, self.session = source, secrets.token_urlsafe(32)
            self.roster, self.revision, self.preload_epoch = snap.roster, revision, preload_epoch
            self.fence = SilentPreloadFence(snap, source, ttl=self.timeout)
            self.lab = LoopbackLab(source, self.session, enabled=True, timeout=self.timeout)
            try:
                epoch, token, port = self.lab.start()
                nonce = self.fence.grant()
                self._phase = 'armed'
                return dict(epoch=epoch, session=self.session, token=token,
                            port=port, start_nonce=nonce)
            except Exception:
                self.invalidate()
                raise

    def authorize_start(self, source, nonce):
        s = self.state
        with s.lock:
            try:
                if (self._phase != 'armed' or s.closed or not s._preload_ready() or
                        not isinstance(source, str) or not s.authorized(source)):
                    raise RuntimeError('stale silent route')
                self.fence.authorize_start(source, nonce, self._snapshot())
                self._authorizing = True
                result = s.update({'playing': True, 'expected_revision': self.revision})
                if not result['playing'] and not result['seek_barrier']:
                    raise RuntimeError('start blocked')
                return result
            except Exception:
                self.invalidate()
                raise
            finally:
                self._authorizing = False

    def allow_authorized_update(self, data):
        return (self._authorizing and self._phase == 'armed' and
                data == {'playing': True, 'expected_revision': self.revision})

    def authorized_update_complete(self):
        self.revision = self.state.revision
        self._phase = 'starting'

    def barrier_released(self):
        if self._phase == 'starting':
            self.revision = self.state.revision

    def _check(self, source, epoch, session):
        s = self.state
        if (self._phase != 'starting' or s.closed or not s.playing or
                s.revision != self.revision or s.preload_epoch != self.preload_epoch or
                frozenset(s.preload_clients) != self.roster or not s._preload_ready() or
                source != self.source or not s.authorized(source) or
                session != self.session or self.lab is None or epoch != self.lab.epoch):
            self.invalidate()
            raise RuntimeError('stale silent route')

    def muted(self, source, epoch, session):
        with self.state.lock:
            self._check(source, epoch, session)
            self.lab.acknowledge_muted(epoch, source, session)

    def commit(self, source, epoch, session):
        with self.state.lock:
            self._check(source, epoch, session)
            self.lab.commit(timeout=0)

    def invalidate(self, epoch=None):
        if epoch is not None and (self.lab is None or self.lab.epoch != epoch):
            return False
        if self._phase == 'idle' and self.lab is None:
            return True
        if self.fence:
            self.fence.invalidate()
        self._phase = 'closed'
        if self.lab:
            self.lab.stopped.set()
            self.lab.listener.close()
            self.lab.control.invalidate()
        return True

    def close(self):
        if self.state is not None:
            with self.state.lock:
                self.invalidate()
        if self.lab:
            self.lab.close()