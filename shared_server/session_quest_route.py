"""Opt-in, in-process shared-session bridge for a staged Quest receiver.

This is not an HTTP API: the caller must deliver the credential only to the
selected authenticated client and obtain a real mute acknowledgement from it.
The transport is plaintext and is suitable only for an isolated trusted network.
"""
import secrets
import logging
import socket
import struct
import threading
import time

try:
    from .audio_route import RouteError
    from .route_control import ExperimentalRouteControl
    from .silent_preload_fence import PreloadSnapshot, SilentPreloadFence
    from .quest_audio_receiver import MAGIC, MAX_CONFIG, ProtocolError, config
    from .ticketed_audio_diagnostics import safe_ticketed_audio_failure_detail
except ImportError:
    from audio_route import RouteError
    from route_control import ExperimentalRouteControl
    from silent_preload_fence import PreloadSnapshot, SilentPreloadFence
    from quest_audio_receiver import MAGIC, MAX_CONFIG, ProtocolError, config
    from ticketed_audio_diagnostics import safe_ticketed_audio_failure_detail


class _PrefixedSocket:
    """Replay the authenticated config bytes to the unchanged TQA2 receiver."""
    def __init__(self, sock, prefix):
        self.sock, self.prefix = sock, memoryview(prefix)

    def recv(self, size):
        if self.prefix:
            chunk = bytes(self.prefix[:size])
            self.prefix = self.prefix[len(chunk):]
            return chunk
        return self.sock.recv(size)

    def __getattr__(self, name):
        return getattr(self.sock, name)


def _authenticate_socket(sock, credential, deadline):
    """Bound total handshake time, including peers that send one byte at a time."""
    def read(size):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProtocolError('authentication deadline exceeded')
            sock.settimeout(remaining)
            part = sock.recv(size - len(data))
            if not part:
                raise ProtocolError('authentication EOF')
            data.extend(part)
        return bytes(data)

    magic, header = read(4), read(5)
    kind, size = struct.unpack('>BI', header)
    if magic != MAGIC or kind != 1 or size > MAX_CONFIG:
        raise ProtocolError('invalid authentication header')
    payload = read(size)
    config(payload, credential)
    return _PrefixedSocket(sock, magic + header + payload)


class SessionQuestRoute:
    """One connection per lease, revoked by State's session lifecycle hook.

    Inject as State's test_audio_route with test_only_audio_route=True and PC
    audio disabled, then bind. No listener is opened until request(). A unique
    pairing bearer is the source identity; names supplied by clients are not.
    """

    def __init__(self, pc, receiver, *, enabled=False, bind_host='127.0.0.1', timeout=10,
                 initial_epoch=0, epoch_limit=None):
        if enabled is not True:
            raise ValueError('explicit Quest route opt-in required')
        self.control = ExperimentalRouteControl(
            pc, receiver, enabled=True, timeout=timeout,
            initial_epoch=initial_epoch, epoch_limit=epoch_limit)
        self.host = bind_host
        self.state = None
        self.binding = None
        self._last_invalidated_binding = None
        self._last_invalidated_participants = frozenset()
        self.listener = None
        self._accept_thread = None
        self._closed = False
        self._start_fence = None
        self._authorized_update = None
        self._starting_snapshot = None
        self._participants = frozenset()
        self._muted = set()
        self._diagnostic_events = 0
        self.control.set_teardown_hook(self._close_listener_for_teardown)
        self.control.set_post_teardown_hook(self._join_accept_worker_for_teardown)
        self.control.set_failure_handler(self._receiver_failed)
        self._cleanup_gate_installed = False

    def _receiver_failed(self, epoch):
        state = self.state
        if state is None:
            return False
        with state.lock:
            binding = self.binding
            if binding is None or binding[0] != epoch:
                return False
            receiver = self.control._receiver
            reason = getattr(receiver, 'failure_reason', None)
            ticketed_detail = safe_ticketed_audio_failure_detail(reason)
            details = {
                'unexpected EOF': 'unexpected_eof',
                'unexpected EOF after stream start': 'unexpected_eof',
                'stream idle timeout': 'stream_idle_timeout',
                'stream ended': 'stream_ended',
                'network error': 'network_error',
            }
            detail = ticketed_detail or details.get(reason, 'other_receiver_error')
            self._diagnostic('receiver_failed', detail)
            sequence = getattr(receiver, 'last_received_sequence', None)
            sequence_label = (str(sequence) if type(sequence) is int and
                              sequence >= 0 else 'unknown')
            logging.getLogger(__name__).warning(
                'Quest audio receiver stopped: category=receiver detail=%s last_received_sequence=%s',
                detail, sequence_label)
        return bool(state.test_audio_route_failed(epoch))

    def _close_listener_for_teardown(self):
        """Close the old listener before receiver teardown; do not wait under State.lock."""
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()

    def _join_accept_worker_for_teardown(self):
        """Acknowledgement is withheld until the old accept worker has exited."""
        accept_thread, self._accept_thread = self._accept_thread, None
        if (accept_thread is not None and accept_thread.ident is not None and
                accept_thread is not threading.current_thread()):
            accept_thread.join(timeout=self.control._route._timeout)
            if accept_thread.is_alive():
                raise RuntimeError('Quest accept teardown timed out')

    def wait_teardown(self, timeout=None):
        return self.control.wait_teardown(timeout)

    def teardown_status(self):
        """Expose only lifecycle state; never disclose route identity or credentials."""
        snapshot = self.control.snapshot()
        return {key: snapshot[key] for key in ('phase', 'teardown_pending', 'poisoned')}

    def _diagnostic(self, event, detail):
        """Emit bounded constant-label route diagnostics without peer/session data."""
        if event not in {'requested', 'receiver_failed', 'ticketed_pcm_failed',
                         'invalidated', 'mute_ack', 'armed_ack'}:
            return
        safe_details = {
            'accepted', 'rejected', 'unexpected_eof', 'stream_idle_timeout',
            'stream_ended', 'protocol_error', 'network_error',
            'invalid_generation_timestamp', 'invalid_record',
            'invalid_ac3_frame', 'incomplete_ac3_frame',
            'other_receiver_error', 'session_lifecycle', 'client_cancel',
        }
        if (detail not in safe_details and
                safe_ticketed_audio_failure_detail(detail) is None):
            detail = 'other_receiver_error'
        if self._diagnostic_events >= 128:
            return
        self._diagnostic_events += 1
        logging.getLogger(__name__).info('quest_route event=%s detail=%s', event, detail)

    def bind(self, state):
        with state.lock:
            if (self.state is not None or state.closed or state.audio_enabled or
                    state.audio_owner != 'none' or state._test_audio_route is not self):
                raise RuntimeError('exclusive shared session required')
            self.state = state
            self.control.set_cleanup_gate(state.lock)
            self._cleanup_gate_installed = True

    def request(self, principal, *, require_paused=False, wait_pending=True):
        reservation = self.reserve_request(principal, require_paused=require_paused,
                                          wait_pending=wait_pending)
        return self.prepare_reserved_request(reservation)

    def reserve_request(self, principal, *, require_paused=False, wait_pending=True):
        state = self.state
        if state is None:
            raise RuntimeError('bind shared session first')
        if (getattr(self, 'mode', None) == 'live_pcm_51_v1' and
                not state.selected_audio_source_is_current()):
            raise RuntimeError('selected host audio stream is stale; select it again')
        deadline = time.monotonic() + self.control._route._timeout
        while True:
            try:
                with state.lock:
                    if (self._closed or state.closed or not state.media_id or
                            not isinstance(principal, str) or not state.authorized(principal)):
                        raise RuntimeError('authenticated session with selected media required')
                    if require_paused:
                        self._paused_snapshot()
                    if self.binding and self.control.snapshot()['epoch'] != self.binding[0]:
                        self.revoke_and_pause(self.binding[0])
                    # A second authenticated client must not silently take over
                    # a live or preparing lease. Session lifecycle owns revocation.
                    if self.binding is not None:
                        raise RuntimeError('Quest audio leader already selected')
                    selected_audio_stream = state.selected_audio_stream
                    selected_audio_track_ordinal = state.selected_audio_track_ordinal
                    selected_audio_profile = state._selected_audio_profile
                    if (getattr(self, 'mode', None) == 'live_pcm_51_v1' and
                            (type(selected_audio_stream) is not int or selected_audio_stream < 0 or
                             type(selected_audio_track_ordinal) is not int or selected_audio_track_ordinal < 0 or
                             not isinstance(selected_audio_profile, dict) or
                             selected_audio_profile.get('codec_name') != 'ac3' or
                             selected_audio_profile.get('sample_rate') != 48000 or
                             selected_audio_profile.get('channels') != 6 or
                             selected_audio_profile.get('channel_layout') != '5.1(side)')):
                        raise RuntimeError('select a compatible AC-3 48 kHz 5.1(side) host audio stream')
                    session = secrets.token_hex(32)
                    epoch = self.control.reserve_quest(principal, session)
                    media_id, revision = state.media_id, state.revision
                    media_generation = state.media_generation
                    preload_epoch = state.preload_epoch
                    # Permit one idempotent cancel acknowledgement for the
                    # terminal lease. A new lease fences all prior identities.
                    self._last_invalidated_binding = None
                    self._last_invalidated_participants = frozenset()
                    self.binding = (epoch, principal, session, media_id, revision)
                    self._participants = frozenset(state.tokens - state.control_tokens)
                    self._muted.clear()
                    return dict(epoch=epoch, principal=principal, session=session,
                                media_id=media_id, revision=revision,
                                media_generation=media_generation,
                                selected_audio_stream=selected_audio_stream,
                                selected_audio_track_ordinal=selected_audio_track_ordinal,
                                selected_audio_profile=selected_audio_profile,
                                preload_epoch=preload_epoch, participants=self._participants,
                                require_paused=require_paused)
            except RuntimeError as exc:
                if 'teardown pending' not in str(exc) or not wait_pending:
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    self.control.wait_teardown(0)
                except RouteError as exc:
                    raise RuntimeError('Quest audio teardown unresolved') from exc
                raise RuntimeError('Quest audio teardown pending')
            try:
                self.control.wait_teardown(remaining)
            except RouteError as exc:
                raise RuntimeError('Quest audio teardown unresolved') from exc

    def prepare_reserved_request(self, reservation):
        state = self.state
        epoch = reservation['epoch']
        principal = reservation['principal']
        session = reservation['session']
        media_id = reservation['media_id']
        revision = reservation['revision']
        listener = None
        published = False
        accept_thread = None
        setup_failed = False
        try:
            credential = self.control.issue_stream_credential(epoch, principal, session)
            self.control.prepare_reserved_quest(epoch, principal, session)
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind((self.host, 0))
            listener.listen(1)
            # Bound teardown latency when close() does not wake a concurrent
            # accept on this platform. The loop rechecks the lease each cycle.
            listener.settimeout(.25)
            with state.lock:
                stale = (state is None or self._closed or state.closed or
                         state.media_id != media_id or state.revision != revision or
                         state.media_generation != reservation['media_generation'] or
                         state.selected_audio_stream != reservation['selected_audio_stream'] or
                         state.selected_audio_track_ordinal != reservation['selected_audio_track_ordinal'] or
                         state._selected_audio_profile != reservation['selected_audio_profile'] or
                         state.preload_epoch != reservation['preload_epoch'] or
                         frozenset(state.tokens - state.control_tokens) != reservation['participants'] or
                         self.binding != (epoch, principal, session, media_id, revision) or
                         self.control.snapshot()['epoch'] != epoch or
                         self.control.snapshot()['phase'] != 'preparing')
                if not stale and reservation['require_paused']:
                    try:
                        self._paused_snapshot()
                    except RuntimeError:
                        stale = True
                if stale:
                    # Hand a late-created listener to the exact reservation's
                    # teardown hook. Its setup completion fence keeps the worker
                    # from racing this publication, even when another thread
                    # already revoked the generation.
                    self.listener = listener
                    published = True
                    self.invalidate(epoch)
                    raise RuntimeError('route revoked during listener setup')
                self.listener = listener
                published = True
                self._diagnostic('requested', 'accepted')
                port = listener.getsockname()[1]
            accept_thread = threading.Thread(
                target=self._accept,
                args=(listener, epoch, principal, session, credential),
                daemon=True)
            # Register before start so teardown owns the thread even if it exits
            # immediately or start itself fails. The setup fence ensures teardown
            # cannot inspect it until this operation reaches finish_setup().
            self._accept_thread = accept_thread
            accept_thread.start()
            with state.lock:
                stale = (self._closed or state.closed or state.media_id != media_id or
                         state.revision != revision or
                         state.media_generation != reservation['media_generation'] or
                         state.selected_audio_stream != reservation['selected_audio_stream'] or
                         state.selected_audio_track_ordinal != reservation['selected_audio_track_ordinal'] or
                         state._selected_audio_profile != reservation['selected_audio_profile'] or
                         state.preload_epoch != reservation['preload_epoch'] or
                         frozenset(state.tokens - state.control_tokens) != reservation['participants'] or
                         self.binding != (epoch, principal, session, media_id, revision) or
                         self.control.snapshot()['epoch'] != epoch or
                         self.control.snapshot()['phase'] != 'preparing')
                if not stale and reservation['require_paused']:
                    try:
                        self._paused_snapshot()
                    except RuntimeError:
                        stale = True
                if stale:
                    if self.binding is not None and self.binding[0] == epoch:
                        self.invalidate(epoch)
                    raise RuntimeError('route revoked during listener setup')
            return {'epoch': epoch, 'session': session, 'token': credential,
                    'port': port, 'media_id': media_id, 'revision': revision,
                    'media_generation': reservation['media_generation'],
                    'selected_audio_stream': reservation['selected_audio_stream'],
                    'selected_audio_track_ordinal': reservation['selected_audio_track_ordinal'],
                    'preload_epoch': reservation['preload_epoch'],
                    'source': session, 'mode': getattr(self, 'mode', 'silent_capture_v1')}
        except Exception:
            setup_failed = True
            with state.lock:
                if self.binding is not None and self.binding[0] == epoch:
                    self.invalidate(epoch)
                    published = published and self.listener is listener
            if listener is not None and not published:
                listener.close()
            raise
        finally:
            self.control.finish_setup(epoch)
            if setup_failed:
                try:
                    self.control.wait_teardown()
                except RouteError:
                    pass

    def _accept(self, listener, epoch, source, session, credential):
        deadline = time.monotonic() + 10
        try:
            while time.monotonic() < deadline:
                with self.state.lock:
                    if (self._closed or self.binding is None or
                            self.binding[:3] != (epoch, source, session)):
                        return
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                with conn:
                    try:
                        peer = _authenticate_socket(conn, credential,
                                                    min(deadline, time.monotonic() + 2))
                    except (ProtocolError, OSError, ValueError):
                        continue
                    self.control.receive(epoch, source, session, credential, peer)
                    break
        except (OSError, RuntimeError, ValueError) as exc:
            # Exception messages may contain peer-supplied data or credentials.
            # Log only a bounded, known category, never the message or peer.
            category = ('protocol' if isinstance(exc, ProtocolError) else
                        'network' if isinstance(exc, OSError) else 'route')
            receiver = self.control._receiver
            reason = getattr(receiver, 'failure_reason', None)
            detail = {
                'unexpected EOF': 'unexpected_eof',
                'unexpected EOF after stream start': 'unexpected_eof',
                'stream idle timeout': 'stream_idle_timeout',
                'stream ended': 'stream_ended',
                'network error': 'network_error',
                'invalid generation or timestamp': 'invalid_generation_timestamp',
                'reset or invalid record requires teardown': 'invalid_record',
                'invalid AC-3 syncframe': 'invalid_ac3_frame',
                'incomplete AC-3 frame': 'incomplete_ac3_frame',
            }
            detail = detail.get(reason, 'protocol_error' if category == 'protocol' else
                                'network_error' if category == 'network' else
                                'other_receiver_error')
            with self.state.lock:
                binding_matches = bool(self.binding and self.binding[:3] ==
                                       (epoch, source, session))
            if binding_matches:
                sequence = getattr(receiver, 'last_received_sequence', None)
                sequence_label = (str(sequence) if type(sequence) is int and
                                  sequence >= 0 else 'unknown')
                logging.getLogger(__name__).warning(
                    'Quest audio receiver stopped: category=%s detail=%s last_received_sequence=%s',
                    category, detail, sequence_label)
                self._diagnostic('receiver_failed', detail)
        finally:
            state = self.state
            if state is not None:
                with state.lock:
                    if self.binding and self.binding[:3] == (epoch, source, session):
                        self.revoke_and_pause(epoch)

    def _check(self, principal, epoch, session):
        state = self.state
        if (state is None or state.closed or
                not isinstance(principal, str) or not state.authorized(principal) or
                type(epoch) is not int or self.control.snapshot()['epoch'] != epoch or
                self.binding != (epoch, principal, session, state.media_id, state.revision)):
            raise RuntimeError('stale or unauthorized route')

    def cancelled_binding_matches(self, principal, epoch, session):
        """Whether this exact authenticated lease was already invalidated."""
        return self._last_invalidated_binding == (epoch, principal, session)

    def muted(self, principal, epoch, session):
        """Record a trusted host's mute acknowledgement for this lease only."""
        with self.state.lock:
            if self.binding is None:
                raise RuntimeError('stale or unauthorized route')
            leader = self.binding[1]
            self._check(leader, epoch, session)
            if (not isinstance(principal, str) or principal not in self._participants or
                    not self.state.authorized(principal) or
                    frozenset(self.state.tokens - self.state.control_tokens) != self._participants):
                raise RuntimeError('stale or unauthorized participant')
            if principal == leader:
                self.control.muted(epoch, leader, session)
            self._muted.add(principal)

    def participant_unavailable(self, principal, epoch, session):
        """Revoke or confirm teardown for an exact route participant."""
        with self.state.lock:
            if (not isinstance(principal, str) or type(epoch) is not int or
                    not isinstance(session, str) or not self.state.authorized(principal)):
                return False
            if self.binding is not None:
                if (self.binding[0] != epoch or self.binding[2] != session or
                        principal not in self._participants):
                    return False
                return self.revoke_and_pause(epoch)

            # Multiple participants may report a failed mute/lifecycle stop at
            # nearly the same time. Allow the exact participants in the
            # terminal roster to wait for the same teardown and receive its
            # completion acknowledgement. A new reservation clears this record.
            last = self._last_invalidated_binding
            return bool(last is not None and last[0] == epoch and last[2] == session and
                        principal in self._last_invalidated_participants)

    def commit(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            if not self.state.playing:
                raise RuntimeError('cannot commit audio while session is paused')
            if (frozenset(self.state.tokens - self.state.control_tokens) != self._participants or
                    self._muted != self._participants):
                raise RuntimeError('all participants must acknowledge mute')
            self.control.commit(epoch, principal, session)

    def _paused_snapshot(self):
        state = self.state
        if (state.closed or state.playing or not state.preload_required or
                not state._preload_ready()):
            raise RuntimeError('paused ready preload required')
        return PreloadSnapshot(state.media_id, state.revision, state.preload_epoch,
                               frozenset(state.preload_clients), False)

    def grant_silent_start(self, principal, epoch, session):
        """Issue an in-process, single-use start grant; never an audio commit."""
        with self.state.lock:
            self._check(principal, epoch, session)
            if self._start_fence is not None:
                raise RuntimeError('start grant already issued')
            snapshot = self._paused_snapshot()
            self._start_fence = SilentPreloadFence(snapshot, principal)
            self._starting_snapshot = snapshot
            return self._start_fence.grant()

    def start_silent(self, principal, epoch, session, grant):
        """Atomically consume a grant and request play, retaining only this lease.

        A readiness barrier may still defer playback. No receiver commit or
        unmute occurs here. This method is not exposed through HTTP.
        """
        with self.state.lock:
            self._check(principal, epoch, session)
            fence, self._start_fence = self._start_fence, None
            if fence is None:
                raise RuntimeError('start grant unavailable')
            try:
                fence.authorize_start(principal, grant, self._paused_snapshot())
                update = {'playing': True, 'expected_revision': self.state.revision}
                self._authorized_update = update
                result = self.state.update(update)
                if not result['playing'] and not result['seek_barrier']:
                    raise RuntimeError('start blocked')
                return result
            except Exception:
                self.invalidate()
                raise
            finally:
                self._authorized_update = None

    def allow_authorized_update(self, data):
        return data is self._authorized_update and self._authorized_update is not None

    def authorized_update_complete(self):
        if self.binding is None or self._authorized_update is None:
            raise RuntimeError('no authorized update')
        epoch, principal, session, media_id, _ = self.binding
        self.binding = (epoch, principal, session, media_id, self.state.revision)

    def barrier_released(self):
        """Advance only the lease associated with the released start barrier."""
        snapshot = self._starting_snapshot
        if (self.binding is None or snapshot is None or not self.state.playing or
                self.state.media_id != snapshot.media_id or
                self.state.preload_epoch != snapshot.preload_epoch or
                frozenset(self.state.preload_clients) != snapshot.roster or
                not self.state._preload_ready()):
            self.invalidate()
            return
        epoch, principal, session, media_id, _ = self.binding
        self.binding = (epoch, principal, session, media_id, self.state.revision)
        self._starting_snapshot = None

    def invalidate(self, epoch=None):
        # State calls this under its lock. Stale callbacks must not revoke a new lease.
        current_binding = self.binding
        if epoch is not None and current_binding is not None and current_binding[0] != epoch:
            return False
        if epoch is not None and current_binding is None:
            # State can revoke between reservation and binding publication only
            # if that reservation was already fenced; do not poison newer leases.
            return self.control.invalidate_epoch(epoch)
        if current_binding is not None:
            self._last_invalidated_binding = current_binding[:3]
            self._last_invalidated_participants = self._participants
            self._diagnostic('invalidated', 'session_lifecycle')
        self.binding = None
        self._participants = frozenset()
        self._muted.clear()
        self._starting_snapshot = None
        if self._start_fence is not None:
            self._start_fence.invalidate()
            self._start_fence = None
        return self.control.invalidate_epoch(epoch) if epoch is not None else self.control.invalidate()

    def close(self, timeout=5):
        """Revoke once, then wait boundedly for listener and receiver teardown."""
        state = self.state
        if state is not None:
            with state.lock:
                self._closed = True
                self.invalidate()
        else:
            self._closed = True
            self.invalidate()
        return self.wait_teardown(timeout)
        return True

    def revoke_and_pause(self, epoch):
        """A lost lease must also cancel a pending start barrier, exactly once."""
        with self.state.lock:
            if (self.binding is None or type(epoch) is not int or
                    self.binding[0] != epoch):
                return False
            if not self.state.closed and (self.state.playing or self.state.seek_barrier):
                self.state.update({'playing': False})
            else:
                self.invalidate(epoch)
            return True
