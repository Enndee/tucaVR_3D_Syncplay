"""Single-thread owner for one ticket-bound mapped PCM queue.

This worker moves decoded blocks into MappedPcmQueue, offers exact priming
evidence to a caller-owned start coordinator, then hands scheduled blocks to a
caller-owned bounded consumer within an explicit submit-ahead horizon. It has
no endpoint or decoder imports. The consumer must be nonblocking and recheck
the supplied guard at its final PCM handoff point.
"""

import math
import threading
import time

try:
    from .ticketed_pcm_admission import TicketedPcmAdmission
    from .timestamped_decode_session import DecodeSessionState
except ImportError:
    from ticketed_pcm_admission import TicketedPcmAdmission
    from timestamped_decode_session import DecodeSessionState


class TicketedPcmQueueOwner:
    """Pump one admission on one worker thread until revoke or clean handoff.

    ``on_priming(admission, evidence)`` is called on the queue-owner thread
    while the ticket is still being prepared. It returns True only after it
    has successfully called the route coordinator's ``schedule_start``;
    False asks this owner to keep priming and retry when more evidence arrives.

    ``submit_block(block, can_submit)`` must enqueue the block without waiting
    for device output and return True only when that bounded handoff accepted
    it. It must call ``can_submit()`` immediately before its own handoff. The
    guard uses only local events, so it can also be checked by a device-side
    consumer without taking State.lock.
    """

    def __init__(self, admission, *, on_priming, submit_block,
                 startup_timeout_seconds, submit_ahead_ns=0,
                 pump_wait_seconds=0.005):
        if not isinstance(admission, TicketedPcmAdmission):
            raise ValueError('ticketed PCM admission required')
        if not callable(on_priming) or not callable(submit_block):
            raise ValueError('priming and PCM submission callbacks required')
        if (type(startup_timeout_seconds) not in (int, float) or
                not math.isfinite(startup_timeout_seconds) or
                startup_timeout_seconds <= 0):
            raise ValueError('explicit positive PCM startup timeout required')
        if (type(pump_wait_seconds) not in (int, float) or
                not math.isfinite(pump_wait_seconds) or
                not 0 < pump_wait_seconds <= 0.25):
            raise ValueError('PCM pump wait must be between zero and 250 ms')
        if type(submit_ahead_ns) is not int or submit_ahead_ns < 0:
            raise ValueError('explicit nonnegative PCM submit-ahead horizon required')

        self.admission = admission
        self.on_priming = on_priming
        self.submit_block = submit_block
        self.startup_timeout_seconds = float(startup_timeout_seconds)
        self.submit_ahead_ns = submit_ahead_ns
        self.pump_wait_seconds = float(pump_wait_seconds)
        self._lock = threading.Lock()
        self._thread = None
        self._started = False
        self._worker_started = False
        self._stop = threading.Event()
        self._done = threading.Event()
        self._failure_reason = None
        self._pcm_handoff_complete = False
        self._start_scheduled = False

    @property
    def failure_reason(self):
        with self._lock:
            return self._failure_reason

    @property
    def pcm_handoff_complete(self):
        with self._lock:
            return self._pcm_handoff_complete

    @property
    def done(self):
        return self._done.is_set()

    def start(self):
        with self._lock:
            if self._started:
                raise RuntimeError('PCM queue owner can only start once')
            self._started = True
            worker = threading.Thread(
                target=self._run,
                name=f'ticketed-pcm-owner-{self.admission.ticket.generation}',
                daemon=True)
            self._thread = worker
        try:
            worker.start()
            with self._lock:
                self._worker_started = True
        except Exception:
            self._set_failure('pcm_owner_start_failed')
            self.admission.request_revoke()
            try:
                self.admission.fail_on_owner('pcm_owner_start_failed')
            except Exception:
                self._set_failure('pcm_owner_teardown_failed')
            self._done.set()
            raise RuntimeError('ticketed PCM owner failed to start')
        return self

    def wait(self, timeout=None):
        if timeout is not None and (
                type(timeout) not in (int, float) or
                not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid PCM owner wait timeout')
        return self._done.wait(timeout)

    def stop(self, timeout=5.0):
        """Revoke this admission and wait boundedly for owner-thread cleanup."""
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or
                timeout < 0):
            raise ValueError('invalid PCM owner stop timeout')
        with self._lock:
            worker = self._thread
            started = self._started
            worker_started = self._worker_started
        if not started or worker is None:
            raise RuntimeError('PCM queue owner has not started')
        if threading.current_thread() is worker:
            raise RuntimeError('PCM queue owner cannot join itself')
        if not worker_started and self._done.is_set():
            return True
        self._stop.set()
        self.admission.request_revoke()
        if not worker_started:
            raise RuntimeError('PCM queue owner thread start is unresolved')
        worker.join(timeout)
        if worker.is_alive():
            raise TimeoutError('ticketed PCM queue owner did not stop')
        return True

    def _can_submit(self):
        admission = self.admission
        return (not self._stop.is_set() and not admission.revoked and
                admission.output_gate.allows(admission.ticket))

    def _set_failure(self, reason):
        with self._lock:
            self._failure_reason = reason

    def _fail_on_owner(self, reason):
        self._set_failure(reason)
        try:
            self.admission.fail_on_owner(reason)
        except Exception:
            self._set_failure('pcm_owner_teardown_failed')

    def _try_schedule(self, evidence):
        scheduled = self.on_priming(self.admission, evidence)
        if type(scheduled) is not bool:
            raise TypeError('PCM priming callback must return bool')
        if not scheduled:
            return False
        state = self.admission.state
        with state.lock:
            phase = state._live_start_ticket_ledger.phase(self.admission.ticket)
        if getattr(phase, 'name', None) not in ('SCHEDULED', 'RELEASED', 'CONSUMED'):
            raise RuntimeError('priming callback did not schedule the exact ticket')
        return True

    def _submit_ready_blocks(self):
        while self._can_submit():
            block = self.admission.pop_ready(
                submit_ahead_ns=self.submit_ahead_ns)
            if block is None:
                return
            if not self._can_submit():
                self.admission.request_revoke()
                return
            try:
                accepted = self.submit_block(block, self._can_submit)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning(
                    'Ticketed PCM submit raised exception: type=%s msg=%s sample_offset=%s count=%s deadline_ns=%s',
                    type(exc).__name__, exc,
                    getattr(block, 'sample_offset', None),
                    getattr(block, 'sample_count', None),
                    getattr(block, 'deadline_ns', None))
                self._fail_on_owner('pcm_submission_failed')
                return
            if accepted is not True:
                if not self._can_submit():
                    self.admission.request_revoke()
                    return
                import logging
                logging.getLogger(__name__).warning(
                    'Ticketed PCM submit rejected: accepted=%r sample_offset=%s count=%s deadline_ns=%s',
                    accepted,
                    getattr(block, 'sample_offset', None),
                    getattr(block, 'sample_count', None),
                    getattr(block, 'deadline_ns', None))
                self._fail_on_owner('pcm_submission_failed')
                return

    def _run(self):
        startup_deadline = time.monotonic() + self.startup_timeout_seconds
        try:
            while not self._stop.is_set():
                if self.admission.revoked:
                    self.admission.pump_one(timeout=0)
                    return

                if not self._start_scheduled:
                    evidence = self.admission.snapshot_priming_evidence()
                    if evidence is not None and self._try_schedule(evidence):
                        self._start_scheduled = True
                    elif time.monotonic() >= startup_deadline:
                        self._fail_on_owner('pcm_owner_failed')
                        return

                # This same worker hands deadline-sensitive PCM to the output
                # queue. Keep its blocking decoder wait comfortably below the
                # live route's lateness budget so an idle decoder cannot make
                # the owner miss the scheduled handoff window.
                self.admission.pump_one(timeout=self.pump_wait_seconds)
                if self._stop.is_set():
                    self.admission.request_revoke()
                    self.admission.pump_one(timeout=0)
                    return
                if self.admission.revoked:
                    self.admission.pump_one(timeout=0)
                    return

                self._submit_ready_blocks()
                if self.admission.revoked:
                    self.admission.pump_one(timeout=0)
                    return

                session_done = self.admission.session.state is DecodeSessionState.COMPLETED
                queue_empty = not self.admission.pcm_queue.pending
                if (session_done and queue_empty and
                        self.admission.output_gate.allows(self.admission.ticket)):
                    with self._lock:
                        self._pcm_handoff_complete = True
                    return
        except Exception:
            self._fail_on_owner('pcm_owner_failed')
        finally:
            self._done.set()


__all__ = ['TicketedPcmQueueOwner']
