"""Silent, opt-in bridge between a shared State and the loopback audio lab.

This is not a production audio route: the debug Quest adapter opens a separate
local file, not the shared player. The caller must authenticate the selected
device, verify matching media and deliver a genuine mute acknowledgement. This
module never opens an audio output and does not establish A/V synchronisation.
"""
try:
    from .quest_audio_lab import LoopbackLab
    from .quest_audio_lab_runner import run_lab
except ImportError:
    from quest_audio_lab import LoopbackLab
    from quest_audio_lab_runner import run_lab


class SessionAudioLab:
    """Single-use silent receiver fenced by the shared session's lock.

    Pass this object as State's test_audio_route with test_only_audio_route=True
    and PC audio disabled, then bind that State and a selected media ID. Session
    mutations and close revoke the receiver via State's existing lifecycle hook.
    It does not control other processes or other headsets.
    """
    def __init__(self, source, session, *, enabled=False, timeout=10,
                 capture_limit=1024 * 1024):
        if enabled is not True:
            raise ValueError('explicit silent lab opt-in required')
        self.lab = LoopbackLab(source, session, enabled=True, timeout=timeout,
                               capture_limit=capture_limit)
        self.state = None
        self.media_id = None
        self.revision = None
        self.started = False
        self.closed = False

    def bind(self, state, media_id):
        with state.lock:
            if (self.state is not None or self.closed or state.closed or
                    state._test_audio_route is not self or state.audio_enabled or
                    state.audio_owner != 'none' or not state.playing or
                    not media_id or state.media_id != media_id):
                raise RuntimeError('shared session unavailable for silent lab')
            self.state, self.media_id, self.revision = state, media_id, state.revision

    def _check(self):
        if (self.closed or self.state.closed or not self.state.playing or
                self.state.media_id != self.media_id or self.state.revision != self.revision):
            raise RuntimeError('shared session changed; fresh lab required')

    def start(self):
        if self.state is None:
            raise RuntimeError('bind shared session first')
        with self.state.lock:
            self._check()
            if self.started:
                raise RuntimeError('lab is single-use')
            self.started = True
            return self.lab.start()

    def acknowledge_muted(self, epoch, source, session):
        with self.state.lock:
            self._check()
            self.lab.acknowledge_muted(epoch, source, session)

    def commit(self, timeout=5):
        # Wait outside the State lock so a pause/seek can revoke immediately.
        if not self.lab.receiver.wait_ready(self.lab.epoch, timeout):
            raise RuntimeError('receiver did not become ready')
        with self.state.lock:
            self._check()
            self.lab.commit(timeout=0)

    def invalidate(self, epoch=None):
        # Invoked by State while holding its lock; no callback into State here.
        if epoch is not None and epoch != self.lab.epoch:
            return False
        self.lab.control.invalidate()
        return True

    @property
    def capture(self):
        return self.lab.capture

    @property
    def control(self):
        return self.lab.control

    @property
    def error(self):
        return self.lab.error

    def close(self):
        if self.state is None:
            self.closed = True
            self.lab.close()
            return
        with self.state.lock:
            self.closed = True
            self.lab.close()


def run_shared_lab(route, state, media_id, *, adb, serial, client, duration=5,
                   timeout=10, diagnostics=None):
    """Run the existing ADB lab under a shared session's silent route fence.

    The caller must first probe and hash the selected media against the device,
    and supply the QuestClient bound to this route's exact source and session.
    No capture is persisted and no sound output is opened. Never call from the
    GUI thread: ADB and receiver teardown may block for their bounded timeouts.
    """
    if not 0 < duration <= 20 or not 0 < timeout <= 20:
        raise ValueError('duration/timeout out of bounds')
    if (getattr(client, 'source', None) != route.lab.source or
            getattr(client, 'session', None) != route.lab.session):
        raise ValueError('client binding mismatch')
    route.bind(state, media_id)

    def selected_route(source, session, **kwargs):
        if source != route.lab.source or session != route.lab.session:
            raise ValueError('route binding mismatch')
        return route

    return run_lab(adb=adb, serial=serial, source=route.lab.source,
                   session=route.lab.session, client=client, duration=duration,
                   timeout=timeout, lab_factory=selected_route,
                   diagnostics=diagnostics)