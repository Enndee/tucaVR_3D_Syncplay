"""Single-owner testable handoff; the worker never calls a sink with State.lock held."""
from dataclasses import dataclass, field
import threading


@dataclass(frozen=True)
class SinkStartResult:
    """Command acceptance is separate from running/output progress status."""

    accepted: bool
    error: str | None = None

    def __post_init__(self):
        if type(self.accepted) is not bool:
            raise ValueError('invalid sink acceptance')
        if self.error not in (None, 'audio_unavailable', 'audio_teardown_unresolved'):
            raise ValueError('invalid sink error category')
        if self.accepted and self.error is not None:
            raise ValueError('accepted sink start cannot contain an error')


@dataclass(frozen=True)
class PlaybackIntent:
    revision: int
    media_generation: int
    media_id: str | None
    stream_index: int | None
    position: float
    playing: bool
    cancel: threading.Event = field(default_factory=threading.Event, compare=False)


class StateAudioWorker:
    def __init__(self, lock, factory, publish, publish_ack=None):
        self._condition = threading.Condition(lock)
        self._factory = factory
        self._publish = publish
        self._publish_ack = publish_ack
        self._pending = self._current = None
        self._closing = False
        self.quarantined = False
        self._thread = threading.Thread(target=self._run, name='state-audio', daemon=True)
        self._thread.start()

    def submit(self, intent):
        with self._condition:
            if self._closing:
                raise RuntimeError('audio worker closed')
            if self._current is not None:
                self._current.cancel.set()
            self._current = self._pending = intent
            self._condition.notify()

    def owns(self, intent):
        with self._condition:
            return self._current is intent and not intent.cancel.is_set()

    def request_close(self):
        with self._condition:
            if self._current is not None:
                self._current.cancel.set()
            self._current = self._pending = None
            self._closing = True
            self._condition.notify()

    def join(self, timeout):
        self._thread.join(timeout)
        return not self._thread.is_alive() and not self.quarantined

    def _notify_current(self, intent, *, running=None, error=None, accepted=None,
                        allow_cancelled=False):
        """Publish State changes atomically with respect to a newer intent.

        State callbacks only update cached session fields. They run under the
        shared re-entrant condition lock, never while a sink method is active.
        This makes the current-intent check and publication one linearizable
        operation with submit() and request_close().
        """
        with self._condition:
            if (self._current is not intent or
                    (not allow_cancelled and intent.cancel.is_set())):
                return False
            if (accepted is not None and self._publish_ack and
                    (allow_cancelled or not intent.cancel.is_set())):
                self._publish_ack(intent, accepted)
            if running is not None:
                self._publish(intent, running, error)
            return True

    def _run(self):
        sink = None
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closing or self._pending is not None)
                intent, self._pending = self._pending, None
            # Never create another sink until closing the old one succeeded.
            if sink is not None and not self.quarantined:
                try:
                    sink.close()
                    sink = None
                except Exception:
                    self.quarantined = True
            if intent is None:
                return
            if intent.cancel.is_set():
                continue
            error = 'audio_teardown_unresolved' if self.quarantined else None
            running = False
            if intent.playing and not error:
                try:
                    sink = self._factory()
                    if not intent.cancel.is_set():
                        result = sink.play(intent)
                        if result is not None:
                            if not isinstance(result, SinkStartResult):
                                raise TypeError('sink returned invalid start result')
                            if not result.accepted:
                                error = result.error or 'audio_unavailable'
                                if sink is not None:
                                    try:
                                        sink.close()
                                        sink = None
                                    except Exception:
                                        self.quarantined = True
                                        error = 'audio_teardown_unresolved'
                                # Rejection is terminal for this still-current command even
                                # when the sink cancelled it to stop a timed-out startup.
                                self._notify_current(intent, accepted=False, running=False,
                                                     error=error, allow_cancelled=True)
                                continue
                            self._notify_current(intent, accepted=True)
                        elif self._publish_ack:
                            # Legacy in-process test sinks acknowledge on return only.
                            self._notify_current(intent, accepted=True)
                        if getattr(sink, 'reports_progress', False):
                            # Starting the supervisor thread is not playback. Its
                            # callback owns publication, including synchronous progress.
                            continue
                        running = True
                except Exception:
                    error = 'audio_unavailable'
                    if sink is not None:
                        try:
                            sink.close()
                            sink = None
                        except Exception:
                            self.quarantined = True
                            error = 'audio_teardown_unresolved'
            self._notify_current(intent, running=running, error=error)
