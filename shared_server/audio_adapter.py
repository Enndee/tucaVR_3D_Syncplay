"""Host-only revision/lease fencing for a future shared-session audio backend.

This module defines and validates adapter messages but ships no audio backend and
is intentionally not wired into `server.State` or the GUI.
"""
from dataclasses import dataclass, field
import math
import threading
import time


class AudioAdapterError(RuntimeError):
    """A bounded, safe adapter/session failure category."""


@dataclass(frozen=True)
class AudioCommand:
    session_id: str
    revision: int
    media_id: str | None
    audio_stream_index: int | None
    position_seconds: float
    intent: str
    route_lease: int
    cancel_event: threading.Event = field(default_factory=threading.Event, compare=False, repr=False)

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id or len(self.session_id) > 128:
            raise ValueError('invalid session id')
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError('invalid revision')
        if self.media_id is not None and (not isinstance(self.media_id, str) or not self.media_id):
            raise ValueError('invalid media id')
        if self.audio_stream_index is not None and (type(self.audio_stream_index) is not int or self.audio_stream_index < 0):
            raise ValueError('invalid stream index')
        if isinstance(self.position_seconds, bool) or not isinstance(self.position_seconds, (int, float)) or not math.isfinite(self.position_seconds) or self.position_seconds < 0:
            raise ValueError('invalid position')
        if self.intent not in ('play', 'pause', 'stop'):
            raise ValueError('invalid intent')
        if type(self.route_lease) is not int or self.route_lease < 1:
            raise ValueError('invalid route lease')
        if not isinstance(self.cancel_event, threading.Event):
            raise ValueError('invalid cancellation signal')
        if self.intent == 'play' and (self.media_id is None or self.audio_stream_index is None):
            raise ValueError('play requires explicit media and audio stream')


@dataclass(frozen=True)
class AudioAcknowledgement:
    session_id: str
    revision: int
    route_lease: int
    accepted: bool
    process_running: bool
    error_category: str | None = None
    clock_kind: str = 'none'
    presentation_timestamp: bool = False

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError('invalid acknowledgement session')
        if type(self.revision) is not int or self.revision < 0 or type(self.route_lease) is not int or self.route_lease < 1:
            raise ValueError('invalid acknowledgement fence')
        if type(self.accepted) is not bool or type(self.process_running) is not bool:
            raise ValueError('invalid acknowledgement health')
        if self.error_category not in (None, 'adapter_rejected', 'adapter_failed', 'endpoint_unavailable', 'format_unsupported'):
            raise ValueError('invalid acknowledgement error')
        if self.clock_kind not in ('none', 'diagnostic', 'monotonic_estimate', 'measured_presentation'):
            raise ValueError('invalid clock kind')
        if type(self.presentation_timestamp) is not bool or (self.presentation_timestamp and self.clock_kind != 'measured_presentation'):
            raise ValueError('invalid presentation timestamp claim')


@dataclass(frozen=True)
class SessionAudioTransition:
    """Pure proposed playback state and its matching immutable audio intent."""
    revision: int
    media_id: str | None
    position_seconds: float
    playing: bool
    requested_playing: bool
    blocked: bool
    defer: bool
    barrier_required: frozenset
    command: AudioCommand


def plan_session_audio_transition(session_id, current, update, *, next_revision,
                                  route_lease, audio_stream_index=None,
                                  audio_enabled=False, readiness_required=None,
                                  preload_ready=True,
                                  fresh_seek_participants=frozenset(),
                                  preload_participants=frozenset()):
    """Plan playback and readiness/preload gating without side effects.

    Participant sets and `preload_ready` are captured/validated by the caller under
    its authoritative lock. The caller still owns barrier token/epoch/deadline,
    preload identity checks, policy persistence, lease allocation, and commit.
    This helper intentionally does not resolve media IDs to paths or perform I/O.
    """
    if not isinstance(current, dict) or not isinstance(update, dict):
        raise ValueError('invalid session transition')
    if set(update) - {'media_id', 'position', 'playing', 'expected_revision',
                      'readiness_required', 'preload_required'}:
        raise ValueError('unsupported transition fields')
    if type(audio_enabled) is not bool or type(preload_ready) is not bool:
        raise ValueError('invalid audio policy')
    current_readiness = current.get('readiness_required', False)
    current_preload = current.get('preload_required', False)
    readiness_required = update.get(
        'readiness_required', current_readiness if readiness_required is None else readiness_required)
    preload_required = update.get('preload_required', current_preload)
    if any(type(value) is not bool for value in
           (current_readiness, current_preload, readiness_required, preload_required)):
        raise ValueError('invalid readiness/preload policy')
    if not isinstance(fresh_seek_participants, (set, frozenset)) or not isinstance(
            preload_participants, (set, frozenset)):
        raise ValueError('invalid participant snapshot')
    fresh_seek_participants = frozenset(fresh_seek_participants)
    preload_participants = frozenset(preload_participants)
    current_revision = current.get('revision')
    if type(current_revision) is not int or current_revision < 0:
        raise ValueError('invalid current revision')
    if 'expected_revision' in update and (
            type(update['expected_revision']) is not int
            or update['expected_revision'] != current_revision):
        raise AudioAdapterError('revision_conflict')
    if type(next_revision) is not int or next_revision <= current_revision:
        raise ValueError('invalid next revision')

    current_media = current.get('media_id')
    current_position = current.get('position')
    current_playing = current.get('playing')
    if (current_media is not None and (not isinstance(current_media, str) or not current_media)
            or isinstance(current_position, bool)
            or not isinstance(current_position, (int, float))
            or not math.isfinite(current_position) or current_position < 0
            or type(current_playing) is not bool):
        raise ValueError('invalid current playback state')

    media_id = update.get('media_id', current_media)
    if media_id is not None and (not isinstance(media_id, str) or not media_id):
        raise ValueError('invalid media id')
    changed = media_id != current_media
    position = update.get('position', 0.0 if changed else current_position)
    playing = update.get('playing', False if changed else current_playing)
    if (isinstance(position, bool) or not isinstance(position, (int, float))
            or not math.isfinite(position) or position < 0 or type(playing) is not bool):
        raise ValueError('invalid playback state')
    if media_id is None and playing:
        raise ValueError('no media selected')

    position = float(position)
    policy_changed = preload_required != current_preload
    if changed or policy_changed:
        # A media/policy generation change starts with an empty preload roster.
        preload_participants = frozenset()
        if preload_required:
            preload_ready = False if preload_required else True
    required = preload_participants if preload_required else fresh_seek_participants
    seek_enabled = audio_enabled or readiness_required or preload_required
    seek_missing = not required or not required.issubset(fresh_seek_participants)
    preload_blocked = preload_required and playing and not preload_ready
    blocked = bool(preload_blocked or
                   (seek_enabled and playing and readiness_required and seek_missing) or
                   (preload_required and playing and seek_missing))
    needs_start = (changed or 'position' in update or not current_playing or
                   (readiness_required and not current_readiness))
    defer = bool(not blocked and seek_enabled and playing and required and needs_start)
    effective_playing = playing and not blocked and not defer
    intent = ('play' if effective_playing else
              'stop' if media_id is None else 'pause')
    command = AudioCommand(session_id, next_revision, media_id,
                           audio_stream_index if intent == 'play' else None,
                           position, intent, route_lease)
    return SessionAudioTransition(next_revision, media_id, position, effective_playing,
                                  playing, blocked, defer, required, command)


def command_from_session_snapshot(session_id, snapshot, route_lease, *, audio_stream_index=None):
    """Translate a server snapshot to a command without guessing its audio stream.

    This pure bridge is useful for offline integration tests. `route_lease` must
    be supplied by the caller; production ownership and HTTP integration are not
    provided here.
    """
    if not isinstance(snapshot, dict):
        raise ValueError('invalid session snapshot')
    revision = snapshot.get('revision')
    media_id = snapshot.get('media_id')
    position = snapshot.get('position')
    playing = snapshot.get('playing')
    if type(playing) is not bool:
        raise ValueError('invalid session playback state')
    if playing:
        intent = 'play'
    elif media_id is None:
        intent = 'stop'
    else:
        intent = 'pause'
    return AudioCommand(session_id, revision, media_id,
                        audio_stream_index if intent == 'play' else None,
                        position, intent, route_lease)


class RevisionFencedAudioSession:
    """Serialize fakeable adapter calls and reject stale revision/lease results."""

    def __init__(self, session_id, adapter_factory):
        if not isinstance(session_id, str) or not session_id:
            raise ValueError('invalid session id')
        if not callable(adapter_factory):
            raise ValueError('adapter factory required')
        self.session_id = session_id
        self._factory = adapter_factory
        self._lock = threading.RLock()
        self._backend_lock = threading.Lock()
        self._revision = -1
        self._lease = 0
        self._adapter = None
        self._closed = False
        self._poisoned = False
        self._playing = False
        self._error = None
        self._active_cancel = None

    def snapshot(self):
        with self._lock:
            return dict(revision=self._revision, route_lease=self._lease,
                        playing=self._playing, error=self._error,
                        adapter_created=self._adapter is not None,
                        poisoned=self._poisoned, closed=self._closed)

    def cancel_active(self):
        """Terminally fence the current operation before dispatcher shutdown waits."""
        with self._lock:
            if self._active_cancel is not None:
                self._active_cancel.set()
                self._active_cancel = None
                self._lease += 1
                self._playing = False
                self._poisoned = True

    def reserve(self, *, revision, media_id=None, audio_stream_index=None,
                position_seconds=0.0, intent, expected_revision=None):
        """Fence a command now; the returned immutable command may execute later."""
        with self._lock:
            if self._closed or self._poisoned:
                raise AudioAdapterError('session_unavailable')
            if expected_revision is not None and (type(expected_revision) is not int
                                                  or expected_revision != self._revision):
                raise AudioAdapterError('revision_conflict')
            if type(revision) is not int or revision <= self._revision:
                raise AudioAdapterError('stale_revision')
            command = AudioCommand(self.session_id, revision, media_id,
                                   audio_stream_index, position_seconds, intent,
                                   self._lease + 1)
            if self._active_cancel is not None:
                self._active_cancel.set()
            self._revision = revision
            self._lease = command.route_lease
            self._playing = False
            self._error = None
            self._active_cancel = command.cancel_event
            return command

    def command(self, *, revision, media_id=None, audio_stream_index=None,
                position_seconds=0.0, intent, expected_revision=None,
                _reserved_command=None):
        with self._lock:
            if self._closed or self._poisoned:
                raise AudioAdapterError('session_unavailable')
            if _reserved_command is None:
                if expected_revision is not None and (type(expected_revision) is not int
                                                      or expected_revision != self._revision):
                    raise AudioAdapterError('revision_conflict')
                if type(revision) is not int or revision <= self._revision:
                    raise AudioAdapterError('stale_revision')
                lease = self._lease + 1
                command = AudioCommand(self.session_id, revision, media_id,
                                       audio_stream_index, position_seconds, intent, lease)
                if self._active_cancel is not None:
                    self._active_cancel.set()
                self._revision = revision
                self._lease = lease
                self._playing = False
                self._error = None
                self._active_cancel = command.cancel_event
            else:
                command = _reserved_command
                if (not isinstance(command, AudioCommand)
                        or command.revision != revision
                        or command.route_lease != self._lease
                        or command.session_id != self.session_id):
                    raise AudioAdapterError('stale_revision')
                lease = command.route_lease

        # Serialize backend side effects. Recheck after acquiring the lock so a
        # delayed older caller cannot run after a newer command was reserved.
        with self._backend_lock:
            with self._lock:
                if self._closed or self._poisoned or revision != self._revision or lease != self._lease:
                    return dict(accepted=False, stale=True, revision=revision, route_lease=lease)
                if intent == 'stop':
                    adapter = self._adapter
                else:
                    if self._adapter is None and intent == 'pause':
                        self._playing = False
                        return dict(accepted=True, revision=revision, route_lease=lease,
                                    process_running=False, clock_kind='none', presentation_timestamp=False)
                    if self._adapter is None:
                        try:
                            self._adapter = self._factory()
                        except Exception as exc:
                            self._poisoned = True
                            self._error = 'adapter_failed'
                            raise AudioAdapterError('adapter_failed') from exc
                    adapter = self._adapter
                if adapter is None and intent == 'stop':
                    self._playing = False
                    return dict(accepted=True, revision=revision, route_lease=lease,
                                process_running=False, clock_kind='none', presentation_timestamp=False)
            stop_close_attempted = False
            try:
                acknowledgement = adapter.apply(command) if adapter is not None else None
                if intent == 'stop' and adapter is not None:
                    stop_close_attempted = True
                    adapter.close()
            except Exception as exc:
                with self._lock:
                    # Backend failure leaves output state ambiguous even when a
                    # newer revision was already reserved. Quarantine the owner
                    # unconditionally and invalidate queued reservations before
                    # they can touch the failed adapter.
                    self._poisoned = True
                    self._playing = False
                    self._error = 'adapter_failed'
                    self._lease += 1
                    if self._active_cancel is not None:
                        self._active_cancel.set()
                    if adapter is not None:
                        self._adapter = None
                try:
                    if adapter is not None and not stop_close_attempted:
                        adapter.close()
                except Exception:
                    pass
                raise AudioAdapterError('adapter_failed') from exc

            close_adapter = False
            fatal_error = None
            with self._lock:
                if self._closed or revision != self._revision or lease != self._lease:
                    return dict(accepted=False, stale=True, revision=revision, route_lease=lease)
                if intent == 'stop':
                    # A successful close call alone does not prove this stop
                    # acknowledgement belongs to the current lease or that the
                    # adapter reports itself quiescent. Treat ambiguity as a
                    # poisoned owner; never publish a false stopped result.
                    if (not isinstance(acknowledgement, AudioAcknowledgement)
                            or acknowledgement.session_id != self.session_id
                            or acknowledgement.revision != revision
                            or acknowledgement.route_lease != lease
                            or not acknowledgement.accepted
                            or acknowledgement.process_running):
                        self._poisoned = True
                        self._playing = False
                        self._error = 'adapter_failed'
                        self._lease += 1
                        if self._active_cancel is not None:
                            self._active_cancel.set()
                        self._adapter = None
                        fatal_error = 'invalid_stop_acknowledgement'
                    else:
                        self._adapter = None
                        self._playing = False
                        return dict(accepted=True, revision=revision, route_lease=lease,
                                    process_running=False, clock_kind='none',
                                    presentation_timestamp=False)
                elif not isinstance(acknowledgement, AudioAcknowledgement):
                    fatal_error = 'invalid_acknowledgement'
                elif (acknowledgement.session_id != self.session_id
                      or acknowledgement.revision != revision
                      or acknowledgement.route_lease != lease):
                    fatal_error = 'stale_acknowledgement'

                if fatal_error is not None:
                    self._poisoned = True
                    self._error = 'adapter_failed'
                    self._playing = False
                    self._lease += 1
                    if self._active_cancel is not None:
                        self._active_cancel.set()
                    self._adapter = None
                    close_adapter = True
                elif not acknowledgement.accepted:
                    self._playing = False
                    self._error = acknowledgement.error_category or 'adapter_rejected'
                    if acknowledgement.process_running:
                        self._poisoned = True
                        self._error = 'adapter_failed'
                        self._lease += 1
                        if self._active_cancel is not None:
                            self._active_cancel.set()
                        self._adapter = None
                        close_adapter = True
                    result = dict(accepted=False, revision=revision, route_lease=lease,
                                  process_running=acknowledgement.process_running,
                                  clock_kind=acknowledgement.clock_kind,
                                  presentation_timestamp=acknowledgement.presentation_timestamp,
                                  error=self._error)
                else:
                    self._playing = intent == 'play' and acknowledgement.process_running
                    if ((intent == 'play' and not acknowledgement.process_running)
                            or (intent != 'play' and acknowledgement.process_running)):
                        self._poisoned = True
                        self._error = 'adapter_failed'
                        self._playing = False
                        self._lease += 1
                        if self._active_cancel is not None:
                            self._active_cancel.set()
                        self._adapter = None
                        close_adapter = True
                    result = dict(accepted=True, revision=revision, route_lease=lease,
                                  process_running=acknowledgement.process_running,
                                  clock_kind=acknowledgement.clock_kind,
                                  presentation_timestamp=acknowledgement.presentation_timestamp,
                                  error=self._error)

            # Closing a backend can block. Keep it outside the coordinator state
            # lock so status, cancellation, and owner fencing remain responsive.
            if close_adapter:
                try:
                    adapter.close()
                except Exception:
                    pass
            if fatal_error == 'invalid_stop_acknowledgement':
                raise AudioAdapterError(fatal_error)
            if fatal_error is not None:
                raise AudioAdapterError(fatal_error)
            return result

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._playing = False
            self._lease += 1
            if self._active_cancel is not None:
                self._active_cancel.set()
                self._active_cancel = None
            adapter = self._adapter
            self._adapter = None
        if adapter is not None:
            with self._backend_lock:
                try:
                    adapter.close()
                except Exception:
                    with self._lock:
                        self._poisoned = True
                        self._error = 'adapter_failed'


class LatestAudioIntentDispatcher:
    """Run audio coordinator calls on one worker with one latest-wins pending slot.

    `submit` never performs backend work or waits for the worker. This class is a
    host-side handoff primitive only; callers must still fence it to authoritative
    session state. A worker that fails to stop at close timeout remains quarantined
    and is never replaced by this dispatcher.
    """

    def __init__(self, session, *, close_timeout=1.0):
        if not callable(getattr(session, 'command', None)):
            raise ValueError('audio session command required')
        if (isinstance(close_timeout, bool) or not isinstance(close_timeout, (int, float))
                or not math.isfinite(close_timeout) or not 0 < close_timeout <= 30):
            raise ValueError('invalid dispatcher close timeout')
        self._session = session
        self._close_timeout = float(close_timeout)
        self._condition = threading.Condition()
        self._pending = None
        self._latest_revision = -1
        self._result = None
        self._closed = False
        self._worker_busy = False
        self._worker = threading.Thread(target=self._run, name='shared-audio-dispatch', daemon=True)
        self._worker.start()

    def submit(self, **command):
        """Replace pending work with a newer revision, without waiting for I/O."""
        revision = command.get('revision')
        if type(revision) is not int or revision < 0:
            raise ValueError('invalid command revision')
        with self._condition:
            if self._closed:
                raise AudioAdapterError('dispatcher_closed')
            if revision <= self._latest_revision:
                raise AudioAdapterError('stale_revision')
            reserved = self._session.reserve(**command)
            self._latest_revision = revision
            self._pending = (dict(command), reserved)
            self._result = None
            self._condition.notify()
            return dict(accepted=True, queued=True, revision=revision)

    def snapshot(self):
        with self._condition:
            return dict(latest_revision=self._latest_revision,
                        pending_revision=(self._pending[0]['revision'] if self._pending else None),
                        worker_busy=self._worker_busy,
                        worker_alive=self._worker.is_alive(), closed=self._closed,
                        result=dict(self._result) if self._result is not None else None)

    def _run(self):
        while True:
            with self._condition:
                while self._pending is None and not self._closed:
                    self._condition.wait()
                if self._closed and self._pending is None:
                    break
                command, reserved = self._pending
                self._pending = None
                self._worker_busy = True
            try:
                result = self._session.command(**command, _reserved_command=reserved)
                if isinstance(result, dict):
                    allowed = ('accepted', 'stale', 'route_lease', 'process_running',
                               'clock_kind', 'presentation_timestamp', 'error')
                    safe_result = {key: result[key] for key in allowed if key in result}
                    if safe_result.get('error') not in (
                            None, 'adapter_rejected', 'adapter_failed',
                            'endpoint_unavailable', 'format_unsupported'):
                        safe_result['error'] = 'adapter_failed'
                else:
                    safe_result = {'accepted': False, 'error': 'invalid_result'}
            except AudioAdapterError as exc:
                category = str(exc) if str(exc) in {
                    'session_unavailable', 'revision_conflict', 'stale_revision',
                    'dispatcher_closed', 'invalid_acknowledgement', 'stale_acknowledgement',
                } else 'adapter_failed'
                safe_result = {'accepted': False, 'error': category}
            except Exception:
                safe_result = {'accepted': False, 'error': 'adapter_failed'}
            with self._condition:
                if command['revision'] == self._latest_revision:
                    safe_result['revision'] = command['revision']
                    self._result = safe_result
                self._worker_busy = False
                self._condition.notify_all()
        # Close only after all in-flight coordinator work has returned, so close
        # cannot race apply. It runs on this same worker and remains quarantined
        # if the coordinator/backend cannot complete it.
        try:
            self._session.close()
        except Exception:
            pass

    def wait_for_revision(self, revision, timeout):
        """Wait boundedly for the latest revision's result; return None on timeout."""
        if type(revision) is not int or revision < 0:
            raise ValueError('invalid command revision')
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid wait timeout')
        deadline = time.monotonic() + float(timeout)
        with self._condition:
            while (self._result is None or self._result.get('revision') != revision):
                if revision != self._latest_revision or self._closed:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)
            return dict(self._result)

    def close(self, *, timeout=None):
        """Discard pending work and request worker shutdown; never spawn a replacement."""
        timeout = self._close_timeout if timeout is None else timeout
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 <= timeout <= 30):
            raise ValueError('invalid dispatcher close timeout')
        with self._condition:
            self._closed = True
            self._pending = None
            self._condition.notify_all()
        # The worker cannot call session.close() until its current command returns.
        # Signal that command before joining, or a cooperative adapter would never
        # get the cancellation that allows it to return.
        cancel_active = getattr(self._session, 'cancel_active', None)
        if callable(cancel_active):
            cancel_active()
        if threading.current_thread() is not self._worker:
            self._worker.join(float(timeout))
        return not self._worker.is_alive()