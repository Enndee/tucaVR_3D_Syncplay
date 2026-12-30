"""Ticket-bound bridge from decoded PCM into the mapped host scheduler.

This module does not create a decoder, receiver, output endpoint, or device
callback. A caller supplies the sticky commit latch for the exact route ticket.
It keeps one MappedPcmQueue on one owner thread and binds decoded blocks and
priming evidence to the exact State ticket. Blocks returned by pop_ready() have
left this queue and cannot be recalled; a downstream output path must still
perform its final route-cancellation check.
"""

import math
import threading

try:
    from .audio_timing import MappedPcmQueue
    from .ticketed_audio_diagnostics import mapped_pcm_admission_failure_detail
    from .scheduled_live_ticket import LiveStartPhase, LiveStartTicket
    from .timestamped_decode_session import (
        DecodeSessionState,
        DecoderGeneration,
        TimedAc3Packet,
        TimestampedDecodeSession,
    )
except ImportError:
    from audio_timing import MappedPcmQueue
    from ticketed_audio_diagnostics import mapped_pcm_admission_failure_detail
    from scheduled_live_ticket import LiveStartPhase, LiveStartTicket
    from timestamped_decode_session import (
        DecodeSessionState,
        DecoderGeneration,
        TimedAc3Packet,
        TimestampedDecodeSession,
    )


_BAD_DECODE_STATES = frozenset((
    DecodeSessionState.CANCELLING,
    DecodeSessionState.CANCELLED,
    DecodeSessionState.FAILED,
    DecodeSessionState.QUARANTINED,
))


class RouteOutputCommitLatch:
    """Sticky exact-ticket commit bit; clean receiver EOF does not revoke it."""

    def __init__(self, ticket):
        if not isinstance(ticket, LiveStartTicket):
            raise ValueError('live start ticket required')
        self.ticket = ticket
        self._committed = threading.Event()
        self._revoked = threading.Event()

    def commit(self, ticket):
        if ticket is not self.ticket or self.revoked:
            return False
        self._committed.set()
        return True

    def revoke(self, ticket):
        if ticket is not self.ticket:
            return False
        self._revoked.set()
        return True

    def allows(self, ticket):
        return (ticket is self.ticket and self._committed.is_set() and
                not self.revoked)

    @property
    def revoked(self):
        return self._revoked.is_set() or self.ticket.revoked


class TicketedPcmAdmission:
    """Admit one decoder generation into a ticket-bound mapped PCM queue.

    Queue access is deliberately single-owner. State changes and queue
    admission are ordered under State.lock; decoder waits and cancellation
    never run under that lock. The opt-in live route creates this admission
    after the ticketed receiver's first packet and starts a dedicated queue
    owner for it. This software handoff does not qualify endpoint output or
    acoustic playback. A required failure callback
    gives the route owner a chance to pause/tear down the matching epoch; it is
    called only after ticket revocation and queue clearing, outside State.lock.
    """

    def __init__(self, state, ticket, session, pcm_queue, *, on_failure,
                 output_gate):
        if not isinstance(ticket, LiveStartTicket):
            raise ValueError('live start ticket required')
        if not isinstance(pcm_queue, MappedPcmQueue):
            raise ValueError('mapped PCM queue required')
        if (getattr(session, 'identity', None) != pcm_queue.identity or
                pcm_queue.identity.route_epoch != ticket.binding.route_epoch or
                pcm_queue.pipeline_binding != ticket.binding or
                pcm_queue.revoked or pcm_queue.pending or pcm_queue.pending_bytes):
            raise ValueError('decoder and PCM queue must match the fresh ticket binding')
        if not callable(getattr(session, 'take_output', None)) or not callable(
                getattr(session, 'cancel', None)):
            raise ValueError('timestamped decoder session required')
        if not callable(on_failure):
            raise ValueError('route failure callback required')
        if (not isinstance(output_gate, RouteOutputCommitLatch) or
                output_gate.ticket is not ticket):
            raise ValueError('exact route output-commit latch required')
        if not hasattr(state, 'lock') or not hasattr(state, '_live_start_ticket_ledger'):
            raise ValueError('live State ticket owner required')

        self.state = state
        self.ticket = ticket
        self.session = session
        self.pcm_queue = pcm_queue
        self.on_failure = on_failure
        self.output_gate = output_gate
        self._owner_thread_id = None
        self._owner_lock = threading.Lock()
        self._gate_lock = threading.Lock()
        self._revocation_requested = threading.Event()
        self._cleaned = False
        self._failure_notified = False
        self._failure_callback_failed = False
        self._failure_reason = None

        with state.lock:
            if (state._live_start_ticket is not ticket or
                    state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING or
                    state._live_start_binding_locked() != ticket.binding):
                raise ValueError('ticket must be the current preparing route binding')

    @property
    def revoked(self):
        return self._revocation_requested.is_set()

    @property
    def failure_reason(self):
        return self._failure_reason

    def _claim_owner(self):
        ident = threading.get_ident()
        with self._owner_lock:
            if self._owner_thread_id is None:
                self._owner_thread_id = ident
            elif self._owner_thread_id != ident:
                raise RuntimeError('mapped PCM queue accessed from a non-owner thread')

    def _session_healthy(self):
        state = self.session.state
        return isinstance(state, DecodeSessionState) and state not in _BAD_DECODE_STATES

    def _session_failed(self):
        return self.session.state in (DecodeSessionState.FAILED,
                                      DecodeSessionState.QUARANTINED)

    def _state_allows_queue_locked(self, *, require_released=False):
        state = self.state
        if (self._revocation_requested.is_set() or
                self.output_gate.revoked or
                state._live_start_ticket is not self.ticket or
                self.pcm_queue.pipeline_binding != self.ticket.binding or
                self.pcm_queue.identity.route_epoch != self.ticket.binding.route_epoch):
            return False
        ledger = state._live_start_ticket_ledger
        phase = ledger.phase(self.ticket)
        if phase not in (LiveStartPhase.PREPARING, LiveStartPhase.SCHEDULED,
                         LiveStartPhase.RELEASED, LiveStartPhase.CONSUMED):
            return False
        try:
            binding = state._live_start_binding_locked()
        except RuntimeError:
            return False
        expected = ledger.admission_binding(self.ticket)
        if expected is None or binding != expected:
            return False

        if phase in (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED,
                     LiveStartPhase.CONSUMED):
            clock_qualification = ledger.clock_qualification(self.ticket)
            pipeline_qualification = ledger.pipeline_qualification(self.ticket)
            evidence = (None if pipeline_qualification is None else
                        pipeline_qualification.evidence)
            if (clock_qualification is None or pipeline_qualification is None or
                    clock_qualification.binding != self.ticket.binding or
                    pipeline_qualification.binding != self.ticket.binding or
                    clock_qualification.deadline_ns != self.pcm_queue.start_ns or
                    pipeline_qualification.deadline_ns != self.pcm_queue.start_ns or
                    evidence is None or
                    evidence.pipeline_binding != self.ticket.binding or
                    evidence.decoder_identity != self.pcm_queue.identity or
                    evidence.start_ns != self.pcm_queue.start_ns):
                return False

        if require_released:
            return (phase in (LiveStartPhase.RELEASED, LiveStartPhase.CONSUMED) and
                    state._live_start_ticket_authorizes_admission(self.ticket))
        return True

    def _revoke_state(self):
        self.output_gate.revoke(self.ticket)
        with self.state.lock, self._gate_lock:
            self._revocation_requested.set()
            try:
                self.state._request_live_start_ticket_revoke(self.ticket, 'route_failed')
            except Exception:
                # The local event still prevents future queue admission if State
                # is already closing or its ticket has been superseded.
                pass
        try:
            self.session.cancel()
        except Exception:
            pass

    def request_revoke(self):
        """Fence new admission from any thread; queue clearing stays owner-only."""
        self._revoke_state()

    def admit_packet(self, data, *, route_epoch, generation, pts, dts,
                     time_base_num, time_base_den):
        """Admit one validated TQA2 packet to this ticket's bounded decoder.

        This is the encoded-input side of the production priming boundary. It
        does not touch the mapped PCM queue or output latch. The receiver may
        call it before route commit only after it has selected this exact typed
        admission for the packet's route; a stale identity revokes the ticket.
        """
        identity = self.session.identity
        if (type(route_epoch) is not int or type(generation) is not int or
                route_epoch != self.ticket.binding.route_epoch or
                route_epoch != identity.route_epoch or
                generation != identity.generation):
            self.request_revoke()
            raise ValueError('encoded packet belongs to a different ticketed route')
        packet = TimedAc3Packet(
            data=data,
            identity=identity,
            pts=pts,
            dts=dts,
            time_base_num=time_base_num,
            time_base_den=time_base_den,
        )
        try:
            with self.state.lock, self._gate_lock:
                allowed = (self._state_allows_queue_locked() and
                           not self._revocation_requested.is_set() and
                           self._session_healthy())
                if allowed:
                    # Session admission validates frame structure, timestamps,
                    # and bounded capacity without waiting for decoder work.
                    self.session.admit(packet)
        except Exception:
            self.request_revoke()
            raise
        if not allowed:
            self.request_revoke()
            raise RuntimeError('ticketed decoder input is no longer admissible')
        return True

    def _clear_on_owner(self, reason, *, route_failure=False):
        self._revoke_state()
        self._failure_reason = reason
        if not self._cleaned:
            self.pcm_queue.clear()
            self._cleaned = True
        if route_failure and not self._failure_notified:
            self._failure_notified = True
            try:
                # The callback owns route-level pause/teardown and must run
                # outside State.lock, the admission gate, and queue operations.
                self.on_failure(self.ticket.binding.route_epoch, reason)
            except Exception as exc:
                # Ticket/PCM admission is already fenced; make a failed route
                # teardown visible so the caller can quarantine the route.
                self._failure_callback_failed = True
                raise RuntimeError(
                    'route failure callback failed after PCM admission was fenced') from exc
        elif route_failure and self._failure_callback_failed:
            raise RuntimeError('route failure callback previously failed after admission was fenced')

    def fail_on_owner(self, reason):
        """Fence and clear this pipeline after an owner-side failure."""
        if reason not in ('pcm_owner_failed', 'pcm_owner_start_failed',
                          'pcm_submission_failed'):
            raise ValueError('invalid PCM owner failure category')
        self._claim_owner()
        self._clear_on_owner(reason, route_failure=True)

    def pump_one(self, timeout=0.0):
        """Transfer at most one validated decoder block into the exact queue."""
        self._claim_owner()
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or
                not 0 <= timeout <= 0.25):
            raise ValueError('decoder handoff wait must be between zero and 250 ms')
        with self.state.lock, self._gate_lock:
            allowed = self._state_allows_queue_locked()
        if not allowed or not self._session_healthy():
            self._clear_on_owner(
                'ticket or decoder generation is no longer admissible',
                route_failure=self._session_failed())
            return False

        # This wait is outside State.lock so decoder progress and cancellation
        # cannot stall State mutations or route revocation.
        block = self.session.take_output(timeout=timeout)
        if block is None:
            if not self._session_healthy():
                self._clear_on_owner(
                    'timestamped decoder generation failed',
                    route_failure=self._session_failed())
            return False

        failure_detail = None
        try:
            with self.state.lock, self._gate_lock:
                if (not self._state_allows_queue_locked() or
                        not self._session_healthy() or
                        self._revocation_requested.is_set()):
                    allowed = False
                else:
                    try:
                        arrival_ns = self.state._live_start_clock_ns()
                    except Exception:
                        failure_detail = 'mapped_pcm_clock_read_failed'
                        raise
                    self.pcm_queue.submit(block, arrival_ns)
                    allowed = True
        except Exception as exc:
            self._clear_on_owner(
                failure_detail or mapped_pcm_admission_failure_detail(exc),
                route_failure=True)
            raise
        if not allowed:
            self._clear_on_owner(
                'ticket or decoder generation changed during handoff',
                route_failure=self._session_failed())
            return False
        return True

    def snapshot_priming_evidence(self, observed_ns=None):
        """Return exact pre-deadline queue evidence while the ticket is preparing."""
        self._claim_owner()
        try:
            with self.state.lock, self._gate_lock:
                ledger = self.state._live_start_ticket_ledger
                phase = ledger.phase(self.ticket)
                if phase is not LiveStartPhase.PREPARING:
                    allowed = phase in (LiveStartPhase.SCHEDULED,
                                        LiveStartPhase.RELEASED,
                                        LiveStartPhase.CONSUMED)
                    evidence = None
                elif (not self._state_allows_queue_locked() or
                        not self._session_healthy() or
                        self._revocation_requested.is_set()):
                    allowed = False
                    evidence = None
                else:
                    allowed = True
                    when = (self.state._live_start_clock_ns()
                            if observed_ns is None else observed_ns)
                    evidence = self.pcm_queue.priming_evidence(when)
        except Exception:
            self._clear_on_owner(
                'PCM priming evidence validation failed', route_failure=True)
            raise
        if not allowed:
            self._clear_on_owner(
                'ticket or decoder generation is no longer priming',
                route_failure=self._session_failed())
        return evidence

    def qualify_pipeline(self, clock_qualification, policy):
        """Ask State to qualify this queue snapshot against its clock deadline."""
        evidence = self.snapshot_priming_evidence()
        if evidence is None:
            return None
        return self.state._qualify_live_start_pipeline(
            self.ticket, clock_qualification, evidence, policy)

    def allows_route_commit(self):
        """Recheck decoder and ticket health from the route completion thread.

        PCM remains on its queue owner. This only inspects the admission fence
        and cannot remove samples or authorize an endpoint callback.
        """
        with self.state.lock, self._gate_lock:
            return (self._state_allows_queue_locked(require_released=True) and
                    self._session_healthy() and not self.pcm_queue.revoked)

    def pop_due(self):
        """Yield only a block whose playback deadline has arrived."""
        return self.pop_ready()

    def pop_ready(self, *, submit_ahead_ns=0):
        """Yield a scheduled block inside an explicit output handoff horizon.

        The returned block is irrevocably handed downstream. Its consumer must
        apply the route cancellation fence immediately before output admission.
        A positive ``submit_ahead_ns`` lets a bounded device consumer receive
        blocks before their DAC deadlines; it does not change those deadlines.
        """
        if type(submit_ahead_ns) is not int or submit_ahead_ns < 0:
            raise ValueError('invalid PCM consumer handoff horizon')
        self._claim_owner()
        if self._revocation_requested.is_set() or not self._session_healthy():
            self._clear_on_owner(
                'ticket or decoder generation was revoked',
                route_failure=self._session_failed())
            return None
        with self.state.lock, self._gate_lock:
            phase = self.state._live_start_ticket_ledger.phase(self.ticket)
            if phase in (LiveStartPhase.PREPARING, LiveStartPhase.SCHEDULED,
                         LiveStartPhase.RELEASED):
                waiting_for_route = True
                valid = True
            else:
                waiting_for_route = False
                valid = (phase is LiveStartPhase.CONSUMED and
                         self._state_allows_queue_locked(require_released=True))
        if waiting_for_route:
            return None
        if not valid:
            self._clear_on_owner('scheduled PCM admission authorization was revoked')
            return None
        if not self.output_gate.allows(self.ticket):
            if self.output_gate.revoked:
                self._clear_on_owner('route output commit was revoked')
            return None
        try:
            with self.state.lock, self._gate_lock:
                phase = self.state._live_start_ticket_ledger.phase(self.ticket)
                if (phase is not LiveStartPhase.CONSUMED or
                        not self._state_allows_queue_locked(require_released=True) or
                        not self._session_healthy() or
                        not self.output_gate.allows(self.ticket) or
                        self._revocation_requested.is_set()):
                    allowed = False
                    block = None
                else:
                    allowed = True
                    now_ns = self.state._live_start_clock_ns()
                    block = self.pcm_queue.pop_ready(
                        now_ns, submit_ahead_ns=submit_ahead_ns)
        except Exception:
            self._clear_on_owner(
                'scheduled PCM queue validation failed', route_failure=True)
            raise
        if (not allowed or self._revocation_requested.is_set() or
                not self.output_gate.allows(self.ticket)):
            self._clear_on_owner(
                'scheduled PCM admission authorization was revoked',
                route_failure=self._session_failed())
            return None
        return block


def create_ticketed_pcm_admission(
        state, ticket, output_gate, identity, *, origin_pts,
        time_base_num, time_base_den, start_sample_offset, start_ns,
        decoder_factory, decoder_startup_timeout_seconds, on_failure,
        max_lateness_ns, pcm_capacity,
        pcm_byte_capacity, max_decoder_records, max_decoder_bytes,
        max_output_blocks, max_output_bytes, cleanup_timeout):
    """Create the exact decoder/queue/admission graph from an explicit anchor.

    The caller selects the source sample origin, future server presentation
    deadline, decoder factory and all capacities. This helper starts the
    generation-owned decoder worker and waits for construction to finish before
    it returns, so a receiver cannot admit the sender's initial burst into an
    unserviced queue. It then constructs a fresh ticket-bound mapped queue. Any
    failure cancels and joins that worker.
    """
    if not isinstance(ticket, LiveStartTicket):
        raise ValueError('live start ticket required')
    if (not isinstance(identity, DecoderGeneration) or
            identity.route_epoch != ticket.binding.route_epoch):
        raise ValueError('decoder identity does not match live ticket')
    if not callable(decoder_factory) or not callable(on_failure):
        raise ValueError('decoder factory and route failure callback required')
    if (type(decoder_startup_timeout_seconds) not in (int, float) or
            not math.isfinite(decoder_startup_timeout_seconds) or
            decoder_startup_timeout_seconds <= 0):
        raise ValueError('positive decoder startup timeout required')
    if (type(cleanup_timeout) not in (int, float) or
            not math.isfinite(cleanup_timeout) or cleanup_timeout <= 0):
        raise ValueError('positive decoder cleanup timeout required')

    session = TimestampedDecodeSession(
        identity,
        origin_pts=origin_pts,
        time_base_num=time_base_num,
        time_base_den=time_base_den,
        decoder_factory=decoder_factory,
        max_queue_records=max_decoder_records,
        max_queue_bytes=max_decoder_bytes,
        max_output_blocks=max_output_blocks,
        max_output_bytes=max_output_bytes)
    try:
        session.start()
        if not session.wait_ready(timeout=decoder_startup_timeout_seconds):
            failure = session.failure
            if failure is not None:
                raise RuntimeError('timestamped decoder failed during startup') from failure
            raise TimeoutError('timestamped decoder did not become ready before startup deadline')
        pcm_queue = MappedPcmQueue(
            identity,
            start_sample_offset=start_sample_offset,
            start_ns=start_ns,
            pipeline_binding=ticket.binding,
            max_lateness_ns=max_lateness_ns,
            capacity=pcm_capacity,
            byte_capacity=pcm_byte_capacity)
        return TicketedPcmAdmission(
            state, ticket, session, pcm_queue,
            on_failure=on_failure,
            output_gate=output_gate)
    except BaseException:
        session.cancel()
        if not session.join(cleanup_timeout):
            raise TimeoutError('partially created ticketed decoder did not stop')
        raise


__all__ = [
    'RouteOutputCommitLatch',
    'TicketedPcmAdmission',
    'create_ticketed_pcm_admission',
]
