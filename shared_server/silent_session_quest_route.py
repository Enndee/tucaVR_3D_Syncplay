"""HTTP test route with an unconditionally in-memory, bounded sink.

This does not assert that any headset is muted. It must never be used for
speaker output or interpreted as an audio synchronization test.
"""
import threading
import time

try:
    from .quest_audio_lab import SilentCapture, _NoAudioPC
    from .quest_audio_receiver import StagedReceiver
    from .session_quest_route import SessionQuestRoute
except ImportError:
    from quest_audio_lab import SilentCapture, _NoAudioPC
    from quest_audio_receiver import StagedReceiver
    from session_quest_route import SessionQuestRoute


class SilentSessionQuestRoute(SessionQuestRoute):
    def __init__(self, *, bind_host='127.0.0.1', capture_limit=1024 * 1024,
                 receiver_factory=None, initial_epoch=0, epoch_limit=None):
        self._capture_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._capture = None
        self._capture_limit = capture_limit
        self.phase = 'prepared'
        self._landed_roster = None
        # Validate the bound before creating the listener or accepting a lease.
        SilentCapture(capture_limit)
        if receiver_factory is None:
            receiver = StagedReceiver('0' * 64, self._new_capture, lambda epoch: None,
                                      test_only=True, fence_inflight=True)
        else:
            if not callable(receiver_factory):
                raise ValueError('receiver factory must be callable')
            receiver = receiver_factory()
            if not isinstance(receiver, StagedReceiver):
                raise ValueError('receiver factory returned an invalid staged receiver')
        self._silent_receiver = receiver
        super().__init__(_NoAudioPC(), receiver, enabled=True, bind_host=bind_host,
                         initial_epoch=initial_epoch, epoch_limit=epoch_limit)

    def _new_capture(self):
        capture = SilentCapture(self._capture_limit)
        with self._capture_lock:
            self._capture = capture
        return capture

    def prepare_reserved_request(self, reservation):
        with self._request_lock:
            if self.binding is None:
                with self._capture_lock:
                    self._capture = None
            lease = super().prepare_reserved_request(reservation)
            self.phase = 'prepared'
            threading.Thread(target=self._auto_commit,
                             args=(reservation['principal'], lease['epoch'], lease['session']),
                             daemon=True).start()
            return lease

    def _auto_commit(self, principal, epoch, session):
        # Wait outside State's lock: receiver teardown may wait for its reader.
        # The route coordinator owns the bounded preparation deadline.
        while True:
            ready = self._silent_receiver.wait_ready(epoch, .05)
            # The ready event is also set on failure and then never blocks.
            time.sleep(.01)
            with self.state.lock:
                try:
                    self._check(principal, epoch, session)
                except RuntimeError:
                    return
                if self.control.snapshot()['owner'] == 'quest':
                    return
                if ready and self.state.playing and self.state.seek_barrier is None:
                    try:
                        self.test_commit(principal, epoch, session)
                    except RuntimeError:
                        self.revoke_and_pause(epoch)
                    return

    def bootstrap(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            if self.phase != 'prepared':
                raise RuntimeError('bootstrap already started')
            if principal not in self.state.preload_clients:
                raise RuntimeError('leader must be enrolled in preload')
            # Always start the calibration sync test clip from 0.0 so stopping mid-clip
            # between 32 ms AC-3 frames can never break the next run with origin_pts > position.
            if (getattr(self.state, 'media_name', None) in (
                    'Audio_Video_Sync_Test.51.mp4', 'Audio_Video_Sync_Test.mp4', 'AutoCalib_Chirp.51.mp4')
                    and not self.state.playing and self.state.position > 0.0):
                self.state.position = 0.0
            grant = self.grant_silent_start(principal, epoch, session)
            result = self.start_silent(principal, epoch, session, grant)
            if self.state.seek_barrier is None or self.state.playing:
                self.revoke_and_pause(epoch)
                raise RuntimeError('bootstrap requires seek barrier')
            self.phase = 'landing'
            self.state.seek_barrier['silent_bootstrap'] = True
            return result

    def bootstrap_landed(self, barrier):
        if self.phase != 'landing' or self.binding is None:
            raise RuntimeError('stale bootstrap')
        self._check(self.binding[1], self.binding[0], self.binding[2])
        if (getattr(self, 'mode', None) == 'live_pcm_51_v1' and
                self.state.live_audio_rebootstrap_required and
                not barrier.get('silent_bootstrap')):
            raise RuntimeError('live audio rebootstrap required')
        self._landed_roster = frozenset(barrier['required'])
        self.phase = 'await_attach'

    def bootstrap_revision_advanced(self):
        """Keep the same lease fenced to the newly published session revision.

        Called by State under its lock after completing the bootstrap barrier.
        """
        if self.phase != 'await_attach' or self.binding is None:
            raise RuntimeError('stale bootstrap revision')
        epoch, principal, session, media_id, _ = self.binding
        self.binding = (epoch, principal, session, media_id, self.state.revision)

    def attached(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            state = self.state
            now = time.monotonic()
            if (self.phase != 'await_attach' or state.playing or state.seek_barrier or
                    not state._preload_ready() or
                    self._landed_roster != frozenset(state.preload_clients) or
                    any(state.readiness_clients.get(t, 0) <= now or t not in state.tokens
                        for t in self._landed_roster)):
                self.revoke_and_pause(epoch)
                raise RuntimeError('stale bootstrap attach')
            # The current route still starts immediately at attach. Any separate
            # scheduled-start reservation must be revoked until attach consumes
            # that exact ticket in a future, explicitly qualified adapter.
            self.state._revoke_live_start_ticket('state_changed')
            state.playing = True
            state.anchor, state.updated_at = now, time.time()
            if getattr(self, 'mode', None) == 'live_pcm_51_v1':
                state.live_audio_rebootstrap_required = False
            state.revision += 1
            self.binding = (epoch, principal, session, state.media_id, state.revision)
            self._starting_snapshot = None
            self.phase = 'playing'
            return state.snapshot()

    def invalidate(self, epoch=None):
        result = super().invalidate(epoch)
        if result:
            self.phase = 'prepared'
            self._landed_roster = None
        return result

    def test_commit(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            if not self.state.playing:
                raise RuntimeError('session is paused')
            if self.control.snapshot()['owner'] == 'quest':
                return
            if not self._silent_receiver.wait_ready(epoch, 0):
                raise RuntimeError('receiver not ready')
            # This is a coordinator test gate, NOT a headset mute claim. Only
            # this class constructs its receiver, and its sink cannot play audio.
            self.control.muted(epoch, principal, session)
            self.control.commit(epoch, principal, session)

    def test_status(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            route = self.control.snapshot()
            with self._capture_lock:
                capture = self._capture
            summary = capture.summary() if capture else None
            return {'ready': (route['owner'] == 'quest' or
                              self._silent_receiver.wait_ready(epoch, 0)),
                    'committed': route['owner'] == 'quest',
                    'packets': summary['packets'] if summary else 0,
                    'bytes': summary['bytes'] if summary else 0,
                    'truncated': summary['truncated'] if summary else False}
