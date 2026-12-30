"""Experimental session output. Never substitute silent-test mute assertions."""
from dataclasses import dataclass
import logging
import math
import threading
import time
from functools import partial

try:
    from .audio_timing import MAX_MONOTONIC_NS
    from .silent_session_quest_route import SilentSessionQuestRoute
    from .quest_audio_live_lab import _CommittedOutput
    from .quest_audio_receiver import StagedReceiver
    from .scheduled_live_ticket import (
        LiveStartClockPolicy,
        LiveStartPhase,
        LiveStartPipelinePolicy,
        LiveStartTicket,
    )
    from .ticketed_pcm_admission import (
        RouteOutputCommitLatch,
        TicketedPcmAdmission,
        create_ticketed_pcm_admission,
    )
    from .ticketed_pcm_owner import TicketedPcmQueueOwner
    from .ticketed_audio_diagnostics import ticketed_pcm_failure_detail
    from .ticketed_timestamped_receiver import TicketedTimestampedReceiverSink
except ImportError:
    from audio_timing import MAX_MONOTONIC_NS
    from silent_session_quest_route import SilentSessionQuestRoute
    from quest_audio_live_lab import _CommittedOutput
    from quest_audio_receiver import StagedReceiver
    from scheduled_live_ticket import (
        LiveStartClockPolicy,
        LiveStartPhase,
        LiveStartPipelinePolicy,
        LiveStartTicket,
    )
    from ticketed_pcm_admission import (
        RouteOutputCommitLatch,
        TicketedPcmAdmission,
        create_ticketed_pcm_admission,
    )
    from ticketed_pcm_owner import TicketedPcmQueueOwner
    from ticketed_audio_diagnostics import ticketed_pcm_failure_detail
    from ticketed_timestamped_receiver import TicketedTimestampedReceiverSink


@dataclass(frozen=True)
class TicketedLivePcmPipeline:
    """Explicit host collaborators required for the ticketed live route.

    ``admission_factory`` receives ``(route, state, ticket, output_gate,
    identity, origin_pts, time_base_num, time_base_den, on_failure)`` and must
    return a fresh exact-ticket ``TicketedPcmAdmission`` whose decoder worker
    has completed construction before the first encoded packet is admitted.
    It owns selection of a future PCM deadline and start sample.
    ``on_priming`` receives ``(route, admission, evidence)`` and returns True
    only after successfully scheduling the exact ticket. ``submit_block``
    is the bounded output handoff used by ``TicketedPcmQueueOwner``.
    ``drain_output`` must wait for accepted output to drain or observe cancel.
    None of these callbacks are supplied by default.
    """

    admission_factory: object
    on_priming: object
    submit_block: object
    drain_output: object
    startup_timeout_seconds: float
    drain_timeout_seconds: float
    submit_ahead_ns: int
    queue_owner_poll_seconds: float
    close_output: object = None

    def __post_init__(self):
        if any(not callable(value) for value in (
                self.admission_factory, self.on_priming,
                self.submit_block, self.drain_output)):
            raise ValueError('ticketed PCM route callbacks are required')
        if self.close_output is not None and not callable(self.close_output):
            raise ValueError('ticketed PCM output cleanup callback must be callable')
        for value in (self.startup_timeout_seconds, self.drain_timeout_seconds):
            if (type(value) not in (int, float) or not math.isfinite(value) or
                    value <= 0):
                raise ValueError('ticketed PCM route timeouts must be positive')
        if (type(self.queue_owner_poll_seconds) not in (int, float) or
                not math.isfinite(self.queue_owner_poll_seconds) or
                not 0 < self.queue_owner_poll_seconds <= 0.25):
            raise ValueError('ticketed PCM owner poll interval must be positive and bounded')
        if (type(self.submit_ahead_ns) is not int or
                not 0 <= self.submit_ahead_ns <= MAX_MONOTONIC_NS):
            raise ValueError('explicit nonnegative PCM submit-ahead horizon required')


def build_ticketed_live_pcm_pipeline(
        *, clock_policy, pipeline_policy, presentation_lead_ns,
        arming_window_ns, start_sample_offset_provider,
        decoder_factory_provider, submit_block, drain_output,
        output_ready=None, close_output=None,
        startup_timeout_seconds, drain_timeout_seconds,
        submit_ahead_ns, queue_owner_poll_seconds,
        max_lateness_ns, pcm_capacity, pcm_byte_capacity,
        max_decoder_records, max_decoder_bytes,
        max_output_blocks, max_output_bytes, cleanup_timeout):
    """Build the standard ticketed admission/start callbacks from explicit policy.

    The caller still supplies the source-to-sample origin mapping, lazy decoder
    factory and bounded output/drain callbacks. Optional ``output_ready`` is
    called with ``(route, admission, evidence)`` and gates schedule_start until
    the caller's device-clock evidence is qualified. No runtime policy values
    or device backend are selected here.
    """
    if not isinstance(clock_policy, LiveStartClockPolicy):
        raise ValueError('live-start clock policy required')
    if not isinstance(pipeline_policy, LiveStartPipelinePolicy):
        raise ValueError('live-start PCM policy required')
    if (type(presentation_lead_ns) is not int or
            not 0 < presentation_lead_ns <= MAX_MONOTONIC_NS or
            type(arming_window_ns) is not int or
            not 0 < arming_window_ns <= MAX_MONOTONIC_NS or
            presentation_lead_ns < clock_policy.minimum_lead_ns + arming_window_ns):
        raise ValueError('presentation lead must cover minimum clock lead and arming window')
    if not callable(start_sample_offset_provider) or not callable(decoder_factory_provider):
        raise ValueError('source sample-origin and decoder factory providers required')
    if output_ready is not None and not callable(output_ready):
        raise ValueError('output clock readiness callback must be callable')
    if close_output is not None and not callable(close_output):
        raise ValueError('output cleanup callback must be callable')
    if (type(submit_ahead_ns) is not int or
            not 0 <= submit_ahead_ns <= MAX_MONOTONIC_NS):
        raise ValueError('explicit nonnegative PCM submit-ahead horizon required')
    if (type(queue_owner_poll_seconds) not in (int, float) or
            not math.isfinite(queue_owner_poll_seconds) or
            not 0 < queue_owner_poll_seconds <= 0.25):
        raise ValueError('explicit positive bounded PCM owner poll interval required')
    if (type(max_lateness_ns) is not int or
            not 0 <= max_lateness_ns <= MAX_MONOTONIC_NS):
        raise ValueError('explicit valid PCM lateness budget required')
    if (max_lateness_ns > 0 and
            queue_owner_poll_seconds * 1_000_000_000 >= max_lateness_ns):
        raise ValueError('PCM owner poll interval must be below the output lateness budget')

    def admission_factory(route, state, ticket, output_gate, identity,
                          origin_pts, time_base_num, time_base_den, on_failure):
        now_ns = state._live_start_clock_ns()
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS):
            raise RuntimeError('server monotonic clock unavailable')
        start_ns = now_ns + presentation_lead_ns
        if start_ns > MAX_MONOTONIC_NS:
            raise RuntimeError('scheduled PCM deadline exceeds signed 64-bit range')
        start_sample_offset = start_sample_offset_provider(
            route, state, ticket, identity, origin_pts,
            time_base_num, time_base_den)
        decoder_factory = decoder_factory_provider(identity)
        logging.getLogger(__name__).info(
            'Ticketed admission creating: origin_pts=%d tb=%d/%d start_sample_offset=%d lead_ns=%d',
            origin_pts, time_base_num, time_base_den, start_sample_offset, presentation_lead_ns)
        return create_ticketed_pcm_admission(
            state, ticket, output_gate, identity,
            origin_pts=origin_pts,
            time_base_num=time_base_num,
            time_base_den=time_base_den,
            start_sample_offset=start_sample_offset,
            start_ns=start_ns,
            decoder_factory=decoder_factory,
            decoder_startup_timeout_seconds=startup_timeout_seconds,
            on_failure=on_failure,
            max_lateness_ns=max_lateness_ns,
            pcm_capacity=pcm_capacity,
            pcm_byte_capacity=pcm_byte_capacity,
            max_decoder_records=max_decoder_records,
            max_decoder_bytes=max_decoder_bytes,
            max_output_blocks=max_output_blocks,
            max_output_bytes=max_output_bytes,
            cleanup_timeout=cleanup_timeout)

    _priming_log_state = [0.0, None]

    def on_priming(route, admission, evidence):
        now = time.monotonic()
        if output_ready is not None and output_ready(route, admission, evidence) is not True:
            if now - _priming_log_state[0] >= 0.5 or _priming_log_state[1] != 'output_not_ready':
                _priming_log_state[0], _priming_log_state[1] = now, 'output_not_ready'
                logging.getLogger(__name__).info('Ticketed priming waiting: reason=output_not_ready')
            return False
        arming_deadline_ns = admission.pcm_queue.start_ns - arming_window_ns
        try:
            route.schedule_start(
                admission, clock_policy, pipeline_policy,
                arming_deadline_ns=arming_deadline_ns)
        except RuntimeError as exc:
            if str(exc) in {
                    'scheduled start clock evidence unavailable',
                    'scheduled start preparation unavailable'}:
                reason = str(exc)
                if now - _priming_log_state[0] >= 0.5 or _priming_log_state[1] != reason:
                    _priming_log_state[0], _priming_log_state[1] = now, reason
                    logging.getLogger(__name__).info('Ticketed priming waiting: reason=%s', reason)
                return False
            raise
        _priming_log_state[0], _priming_log_state[1] = now, 'scheduled'
        return True

    return TicketedLivePcmPipeline(
        admission_factory=admission_factory,
        on_priming=on_priming,
        submit_block=submit_block,
        drain_output=drain_output,
        startup_timeout_seconds=startup_timeout_seconds,
        drain_timeout_seconds=drain_timeout_seconds,
        submit_ahead_ns=submit_ahead_ns,
        queue_owner_poll_seconds=queue_owner_poll_seconds,
        close_output=close_output)


class LiveSessionQuestRoute(SilentSessionQuestRoute):
    mode = 'live_pcm_51_v1'
    mute_lease_seconds = 4.0

    def __init__(self, *, endpoint, device_index, confirm_audible=False,
                 bind_host='127.0.0.1', sink_factory=None,
                 ticketed_pcm_pipeline=None, initial_epoch=0, epoch_limit=None):
        if confirm_audible is not True:
            raise ValueError('explicit audible output confirmation required')
        if not isinstance(endpoint, str) or not endpoint.strip() or type(device_index) is not int or device_index < 0:
            raise ValueError('explicit endpoint and WASAPI device index required')
        if (ticketed_pcm_pipeline is not None and
                not isinstance(ticketed_pcm_pipeline, TicketedLivePcmPipeline)):
            raise ValueError('explicit ticketed live PCM pipeline required')
        if ticketed_pcm_pipeline is not None and sink_factory is not None:
            raise ValueError('ticketed PCM and raw AC-3 sink factories are mutually exclusive')
        self._ticketed_pcm_pipeline = ticketed_pcm_pipeline
        self._ticketed_owner_lock = threading.Lock()
        self._ticket_pcm_owner = None
        self._ticket_output_gate = None
        self._ticket_admission = None
        self._pending_live_start_teardown_ticket = None
        default_sink = sink_factory is None and ticketed_pcm_pipeline is None
        if default_sink:
            from live_51_sink import LiveAc3Sink
            sink_factory = LiveAc3Sink
        super().__init__(
            bind_host=bind_host,
            receiver_factory=(self._new_ticketed_receiver
                             if ticketed_pcm_pipeline is not None else None),
            initial_epoch=initial_epoch, epoch_limit=epoch_limit)
        self.control.set_teardown_complete_hook(
            self._acknowledge_live_start_ticket_after_teardown)
        self._rebootstrap_epoch = None
        self._mute_deadlines = {}
        self._armed_deadlines = {}
        self._mute_grace = None
        if ticketed_pcm_pipeline is not None:
            self.control._route.set_teardown_hook(self._stop_ticketed_pcm_owner)
        else:
            def committed_output():
                receiver = self._silent_receiver
                cancel, epoch = receiver.cancel, receiver.epoch
                factory = partial(sink_factory, route_cancel=cancel) if default_sink else sink_factory
                committed = partial(receiver.output_committed, epoch, cancel)
                return _CommittedOutput(self._new_capture(), endpoint, device_index, factory,
                                        route_cancel=cancel, route_epoch=epoch, output_committed=committed)

            self._silent_receiver.factory = committed_output

    def _new_ticketed_receiver(self):
        return StagedReceiver(
            '0' * 64, self._new_ticketed_sink,
            lambda epoch: self._receiver_failed(epoch),
            test_only=False, fence_inflight=True, drain_on_eos=True,
            ticketed_priming=True)

    def _new_ticketed_sink(self):
        receiver = self._silent_receiver
        return TicketedTimestampedReceiverSink(
            route_epoch=receiver.epoch,
            generation=1,
            admission_factory=self._new_ticketed_admission,
            on_clean_end=self._drain_ticketed_output,
            source_identity_validator=self._validate_ticketed_source_identity)

    def _validate_ticketed_source_identity(self, identity):
        state = self.state
        if state is None:
            raise RuntimeError('live session is unavailable')
        if not state.selected_audio_source_is_current():
            raise ValueError('host source changed after audio stream selection')
        with state.lock:
            ticket = state._live_start_ticket
            if (ticket is None or ticket.revoked or
                    state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING or
                    ticket.binding.route_epoch != self._silent_receiver.epoch):
                raise RuntimeError('exact preparing live ticket is unavailable')
            binding = ticket.binding
            expected = (binding.media_id, binding.media_generation, binding.stream_index)
            actual = (identity.get('media_id'), identity.get('media_generation'),
                      identity.get('stream_index'))
            if actual != expected:
                raise ValueError('sender source does not match live-start ticket')

    def _new_ticketed_admission(self, identity, origin_pts,
                                time_base_num, time_base_den):
        state = self.state
        if state is None:
            raise RuntimeError('live session is unavailable')
        with state.lock:
            ticket = state._live_start_ticket
            bound_gate = self._ticket_output_gate
            if (ticket is None or bound_gate is None or
                    bound_gate[0] is not ticket or
                    state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING or
                    identity.route_epoch != ticket.binding.route_epoch):
                raise RuntimeError('exact preparing live ticket is unavailable')
            output_gate = bound_gate[1]

        admission = self._ticketed_pcm_pipeline.admission_factory(
            self, state, ticket, output_gate, identity, origin_pts,
            time_base_num, time_base_den, self._ticketed_pcm_failed)
        if not isinstance(admission, TicketedPcmAdmission):
            raise TypeError('ticketed PCM factory returned an invalid admission')
        if (admission.state is not state or admission.ticket is not ticket or
                admission.output_gate is not output_gate or
                admission.session.identity != identity):
            if (admission.ticket is ticket and
                    admission.ticket.binding.route_epoch == identity.route_epoch):
                admission.request_revoke()
                admission.session.cancel()
                if not admission.session.join(5.0):
                    raise TimeoutError('rejected ticketed decoder did not stop')
            raise ValueError('ticketed PCM factory returned a stale admission')

        pipeline = self._ticketed_pcm_pipeline
        owner = TicketedPcmQueueOwner(
            admission,
            on_priming=lambda current, evidence: pipeline.on_priming(
                self, current, evidence),
            submit_block=pipeline.submit_block,
            startup_timeout_seconds=pipeline.startup_timeout_seconds,
            submit_ahead_ns=pipeline.submit_ahead_ns,
            pump_wait_seconds=pipeline.queue_owner_poll_seconds)
        with self._ticketed_owner_lock:
            with state.lock:
                stale = (state._live_start_ticket is not ticket or
                         self._ticket_output_gate != (ticket, output_gate) or
                         state._live_start_ticket_ledger.phase(ticket) is not
                         LiveStartPhase.PREPARING)
                occupied = (self._ticket_pcm_owner is not None and
                            not self._ticket_pcm_owner.done)
                if not stale and not occupied:
                    self._ticket_admission = admission
                    self._ticket_pcm_owner = owner
            if not stale and not occupied:
                # Serialize start against the route teardown hook. Otherwise
                # teardown could observe a registered but not-yet-started owner.
                owner.start()
        if stale or occupied:
            admission.request_revoke()
            admission.session.cancel()
            if not admission.session.join(5.0):
                raise TimeoutError('unbound ticketed decoder did not stop')
            if stale:
                raise RuntimeError('live ticket changed during PCM pipeline creation')
            raise RuntimeError('ticketed PCM owner already exists')
        return admission

    def _ticketed_pcm_failed(self, epoch, reason):
        # Admission has already revoked the ticket and cleared its queue. Keep
        # the log useful without exposing exception text or media/session data.
        detail = ticketed_pcm_failure_detail(reason)
        logging.getLogger(__name__).warning(
            'Quest ticketed PCM failed: detail=%s', detail)
        self._diagnostic('ticketed_pcm_failed', detail)
        # Route pause/invalidation remains owned by the shared session lifecycle.
        return self._receiver_failed(epoch)

    def _drain_ticketed_output(self, cancel):
        pipeline = self._ticketed_pcm_pipeline
        with self._ticketed_owner_lock:
            owner = self._ticket_pcm_owner
            admission = self._ticket_admission
        if owner is None or admission is None:
            raise RuntimeError('ticketed PCM owner is unavailable at clean END')
        deadline = time.monotonic() + pipeline.drain_timeout_seconds
        while not owner.done:
            if cancel.is_set():
                admission.request_revoke()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                admission.request_revoke()
                raise TimeoutError('ticketed PCM handoff did not drain before END')
            owner.wait(min(0.05, remaining))
        if cancel.is_set():
            admission.request_revoke()
            return
        if owner.failure_reason is not None or not owner.pcm_handoff_complete:
            raise RuntimeError('ticketed PCM handoff did not complete cleanly')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('ticketed output drain deadline expired')
        drained = pipeline.drain_output(admission, cancel, remaining)
        if cancel.is_set():
            admission.request_revoke()
            return
        if drained is not True:
            raise RuntimeError('ticketed output did not drain cleanly')

    def _stop_ticketed_pcm_owner(self):
        with self._ticketed_owner_lock:
            owner, self._ticket_pcm_owner = self._ticket_pcm_owner, None
            admission, self._ticket_admission = self._ticket_admission, None
        try:
            if owner is not None:
                owner.stop(timeout=self.control._route._timeout)
        finally:
            close_output = self._ticketed_pcm_pipeline.close_output
            if admission is not None and close_output is not None:
                close_output(admission)

    def _acknowledge_live_start_ticket_after_teardown(self):
        """Forget a revoked ticket only after the route coordinator confirms cleanup."""
        state = self.state
        if state is None:
            return
        with state.lock:
            ticket = self._pending_live_start_teardown_ticket
            self._pending_live_start_teardown_ticket = None
            if ticket is None or state._live_start_ticket is not ticket:
                return
            phase = state._live_start_ticket_ledger.phase(ticket)
            if phase is not LiveStartPhase.REVOKING:
                if phase is None:
                    return
                raise RuntimeError('live start ticket was not revoked before teardown completion')
            if not state._acknowledge_live_start_teardown(ticket):
                raise RuntimeError('live start ticket teardown acknowledgement rejected')

    def _auto_commit(self, principal, epoch, session):
        # Unlike the silent lab, a real route must never fabricate mute ACKs.
        return

    def test_commit(self, principal, epoch, session):
        raise RuntimeError('silent test commit unavailable for live output')

    def armed(self, principal, epoch, session):
        with self.state.lock:
            if self.binding is None:
                raise RuntimeError('stale route')
            self._check(self.binding[1], epoch, session)
            if (self.phase not in ('await_attach', 'playing') or
                    principal not in self._participants or not self.state.authorized(principal) or
                    frozenset(self.state.tokens - self.state.control_tokens) != self._participants):
                self._diagnostic('armed_ack', 'rejected')
                raise RuntimeError('stale or unauthorized participant')
            now = time.monotonic()
            if self.phase == 'playing' and self._armed_expired(now):
                self.revoke_and_pause(epoch)
                self._diagnostic('armed_ack', 'rejected')
                raise RuntimeError('armed lease expired')
            ticket = self.state._live_start_ticket
            if (ticket is not None and
                    self.state._live_start_ticket_ledger.phase(ticket) is LiveStartPhase.PREPARING and
                    not self.state._acknowledge_live_start_ticket(ticket, 'armed', principal)):
                self._diagnostic('armed_ack', 'rejected')
                raise RuntimeError('scheduled live ticket rejected armed acknowledgement')
            self._armed_deadlines[principal] = now + self.mute_lease_seconds
            self._diagnostic('armed_ack', 'accepted')

    def _armed_expired(self, now):
        return any(self._armed_deadlines.get(p, 0) <= now for p in self._participants)

    def bootstrap_landed(self, barrier):
        state = self.state
        epoch = self.binding[0] if self.binding is not None else None
        if state is None or epoch is None:
            raise RuntimeError('stale bootstrap')
        with state.lock:
            rebootstrap = state.live_audio_rebootstrap_required
            if (rebootstrap and
                    (barrier is not state.seek_barrier or
                     not barrier.get('silent_bootstrap'))):
                raise RuntimeError('live audio rebootstrap required')
            result = super().bootstrap_landed(barrier)
            self._rebootstrap_epoch = epoch if rebootstrap else None
            return result

    def attached(self, principal, epoch, session, *, ticket_generation=None):
        with self.state.lock:
            self._check(principal, epoch, session)
            ticket = self.state._live_start_ticket
            if ticket is not None:
                if ticket_generation != ticket.generation:
                    raise RuntimeError('scheduled live ticket generation is stale')
                ledger = self.state._live_start_ticket_ledger
                if (ledger.arming_deadline(ticket) is not None and
                        ledger.phase(ticket) is LiveStartPhase.CONSUMED and
                        self._ticket_output_gate is not None and
                        self._ticket_output_gate[1].allows(ticket) and
                        self.state._live_start_ticket_authorizes_admission(ticket)):
                    return self.state.snapshot()
                if self.state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.RELEASED:
                    raise RuntimeError('scheduled live start has not been released')
                return self.consume_scheduled_start(principal, epoch, session, ticket)
            if ticket_generation is not None:
                raise RuntimeError('scheduled live ticket is no longer current')
            if (self.state.live_audio_rebootstrap_required and
                    self._rebootstrap_epoch != epoch):
                self.revoke_and_pause(epoch)
                raise RuntimeError('live audio rebootstrap required')
            if self._armed_expired(time.monotonic()):
                raise RuntimeError('all participants must arm mute before playback')
            # Clock samples are diagnostic only. Invalidate anything collected
            # before this route became commit-capable; future late t4 receipts
            # are independently rejected while phase == playing.
            self.state.clear_clock_measurements()
            result = super().attached(principal, epoch, session)
            if self._rebootstrap_epoch == epoch:
                self._rebootstrap_epoch = None
            self._mute_grace = time.monotonic() + self.mute_lease_seconds
            threading.Thread(target=self._watch_mutes, args=(epoch, session), daemon=True).start()
            return result

    def consume_scheduled_start(self, principal, epoch, session, ticket):
        """Consume only the released State ticket for this exact live route.

        This host seam changes the session/route phase but does not prepare a
        decoder, commit a sink, or claim that endpoint output is scheduled.
        """
        state = self.state
        with state.lock:
            self._check(principal, epoch, session)
            now = time.monotonic()
            if (self.phase != 'await_attach' or state.playing or
                    not isinstance(ticket, LiveStartTicket) or
                    ticket.binding.route_epoch != epoch or
                    ticket.binding.route_session != session or
                    self._armed_expired(now) or self._expired(now)):
                state._request_live_start_ticket_revoke(ticket, 'route_failed')
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled live route is not prepared')
            if not self._silent_receiver.wait_ready(epoch, 0):
                state._request_live_start_ticket_revoke(ticket, 'route_failed')
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled live receiver is not ready')
            if not state._consume_live_start_ticket(ticket):
                state._request_live_start_ticket_revoke(ticket, 'route_failed')
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled live ticket is stale or late')
            if self._rebootstrap_epoch == epoch:
                self._rebootstrap_epoch = None
            self._mute_grace = time.monotonic() + self.mute_lease_seconds
            result = state.snapshot()
        threading.Thread(target=self._watch_mutes,
                         args=(epoch, session), daemon=True).start()
        return result

    def bind_ticket_output_gate(self, ticket, output_gate):
        """Bind a closed PCM-output latch to this route's exact preparing ticket."""
        state = self.state
        with state.lock:
            if (not isinstance(ticket, LiveStartTicket) or
                    not isinstance(output_gate, RouteOutputCommitLatch) or
                    output_gate.ticket is not ticket or output_gate.revoked or
                    output_gate.allows(ticket) or
                    state._live_start_ticket is not ticket or
                    state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING or
                    self.binding is None or
                    self.binding[0] != ticket.binding.route_epoch or
                    self.binding[2] != ticket.binding.route_session):
                raise RuntimeError('exact preparing route ticket and closed output gate required')
            if self._ticket_output_gate is not None:
                if (self._ticket_output_gate[0] is ticket and
                        self._ticket_output_gate[1] is output_gate):
                    return True
                raise RuntimeError('route already has a ticket output gate')
            self._ticket_output_gate = (ticket, output_gate)
            return True

    def reserve_scheduled_start(self, principal=None, epoch=None, session=None):
        """Reserve the exact bootstrapped two-viewer route for host scheduling.

        Both clients' landing is inherited only from the route's completed
        seek barrier. The returned output gate is closed; readiness does not
        release State or authorize endpoint output.
        """
        state = self.state
        with state.lock:
            if principal is not None or epoch is not None or session is not None:
                if (principal is None or type(epoch) is not int or
                        not isinstance(session, str)):
                    raise ValueError('complete live route identity required')
                self._check(principal, epoch, session)
                if self.binding is None or principal != self.binding[1]:
                    raise RuntimeError('live start reservation requires the route leader')
            participants = frozenset(state.tokens - state.control_tokens)
            now = time.monotonic()
            if self.binding is None:
                raise RuntimeError('live start reservation binding missing')
            if self.phase != 'await_attach':
                raise RuntimeError('live start reservation phase invalid')
            if state.playing:
                raise RuntimeError('live start reservation session playing')
            if state.seek_barrier is not None:
                raise RuntimeError('live start reservation seek barrier active')
            if not state.preload_required:
                raise RuntimeError('live start reservation preload disabled')
            if not state._preload_ready():
                raise RuntimeError('live start reservation preload incomplete')
            if frozenset(state.preload_clients) != participants:
                raise RuntimeError('live start reservation preload roster mismatch')
            if self._landed_roster != participants:
                raise RuntimeError('live start reservation landed roster mismatch')
            if any(state.readiness_clients.get(token, 0) <= now or token not in state.tokens
                   for token in participants):
                raise RuntimeError('live start reservation readiness lease expired')
            ticket = state._live_start_ticket
            if ticket is not None:
                if (state._live_start_ticket_ledger.phase(ticket) is LiveStartPhase.PREPARING and
                        ticket.binding == state._live_start_binding_locked() and
                        self._ticket_output_gate is not None and
                        self._ticket_output_gate[0] is ticket):
                    return ticket, self._ticket_output_gate[1]
                raise RuntimeError('live start reservation still owned')
            ticket = state._reserve_live_start_ticket()
            output_gate = RouteOutputCommitLatch(ticket)
            try:
                for participant in participants:
                    if not state._acknowledge_live_start_ticket(ticket, 'ready', participant):
                        raise RuntimeError('scheduled live ticket rejected readiness evidence')
                for participant, expiry in self._armed_deadlines.items():
                    if participant in participants and expiry > now:
                        if not state._acknowledge_live_start_ticket(ticket, 'armed', participant):
                            raise RuntimeError('scheduled live ticket rejected armed evidence')
                self.bind_ticket_output_gate(ticket, output_gate)
            except Exception:
                state._request_live_start_ticket_revoke(ticket, 'route_failed')
                raise
            return ticket, output_gate

    def schedule_start(self, admission, clock_policy, pipeline_policy, *, arming_deadline_ns):
        """Schedule on the PCM queue owner after decoder priming.

        The earlier arming deadline gathers both client plan receipts. PCM
        remains timed to the later presentation deadline in the bound queue.
        """
        state = self.state
        with state.lock:
            if (type(arming_deadline_ns) is not int or
                    not isinstance(admission, TicketedPcmAdmission) or admission.state is not state or
                    self._ticket_output_gate != (admission.ticket, admission.output_gate) or
                    getattr(self._silent_receiver.sink, 'session', None) is not admission.session):
                raise RuntimeError('scheduled start requires the route timestamped PCM pipeline')
        qualification = state._qualify_live_start_clocks(
            admission.ticket, admission.pcm_queue.start_ns, clock_policy)
        if qualification is None:
            raise RuntimeError('scheduled start clock evidence unavailable')
        pipeline = admission.qualify_pipeline(qualification, pipeline_policy)
        with state.lock:
            if (admission.revoked or admission.output_gate.revoked or
                    getattr(self._silent_receiver.sink, 'session', None) is not admission.session or
                    not state._schedule_live_start_ticket(
                        admission.ticket, qualification, pipeline,
                        arming_deadline_ns=arming_deadline_ns)):
                raise RuntimeError('scheduled start preparation unavailable')
            self._ticket_admission = admission
            return self.live_start_status()

    def complete_scheduled_start(self, ticket):
        """Server-owned completion after both receipts, ahead of presentation."""
        state = self.state
        with state.lock:
            if (state._live_start_ticket is not ticket or ticket.revoked or
                    self.binding is None or self._ticket_admission is None or
                    self._ticket_admission.ticket is not ticket or
                    state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.RELEASED):
                return False
            epoch, principal, session = self.binding[:3]
            try:
                self.consume_scheduled_start(principal, epoch, session, ticket)
                self.commit(principal, epoch, session)
                return True
            except Exception:
                state._request_live_start_ticket_revoke(ticket, 'route_failed')
                self.revoke_and_pause(epoch)
                state.barrier_error = 'live_start_commit_failed'
                return False

    def start_ready(self, principal, epoch, session, ticket_generation, *,
                    client_clock_id, arming_deadline_ns, presentation_ns):
        """Accept only a participant's receipt for the exact installed plan."""
        state = self.state
        with state.lock:
            if self.binding is None:
                raise RuntimeError('stale route')
            self._check(self.binding[1], epoch, session)
            ticket = state._live_start_ticket
            if (principal not in self._participants or not state.authorized(principal) or
                    ticket is None or ticket.generation != ticket_generation or
                    self._armed_expired(time.monotonic()) or self._expired(time.monotonic()) or
                    not state._acknowledge_live_start_plan(
                        ticket, principal, client_clock_id, arming_deadline_ns, presentation_ns)):
                raise RuntimeError('scheduled start receipt is stale or unavailable')
            return self.live_start_status()

    def live_start_status(self):
        """Return the non-secret ticket generation and timing state for session polling."""
        state = self.state
        with state.lock:
            ticket = state._live_start_ticket
            if ticket is None:
                return None
            phase = state._live_start_ticket_ledger.phase(ticket)
            if (phase is None or self.binding is None or
                    ticket.binding.route_epoch != self.binding[0] or
                    ticket.binding.route_session != self.binding[2]):
                state._request_live_start_ticket_revoke(ticket, 'stale_binding')
                return None
            return {
                'route_epoch': ticket.binding.route_epoch,
                'route_session': ticket.binding.route_session,
                'generation': ticket.generation,
                'phase': phase.name.lower(),
                'clock_domain_id': ticket.binding.clock_domain_id,
                'deadline_monotonic_ns': state._live_start_ticket_ledger.deadline(ticket),
                'arming_deadline_monotonic_ns': state._live_start_ticket_ledger.arming_deadline(ticket),
                'output_committed': (self._ticket_output_gate is not None and
                                     self._ticket_output_gate[0] is ticket and
                                     self._ticket_output_gate[1].allows(ticket)),
            }

    def muted(self, principal, epoch, session):
        with self.state.lock:
            now = time.monotonic()
            ticket = self.state._live_start_ticket
            ticket_phase = (self.state._live_start_ticket_ledger.phase(ticket)
                            if ticket is not None else None)
            preparing = (self.phase == 'await_attach' and not self.state.playing and
                         ticket_phase in (LiveStartPhase.PREPARING, LiveStartPhase.SCHEDULED) and
                         self._armed_deadlines.get(principal, 0) > now and
                         (ticket_phase is LiveStartPhase.PREPARING or principal in self._muted))
            if (not preparing and
                    (self.phase != 'playing' or self._armed_expired(now))):
                self._diagnostic('mute_ack', 'rejected')
                raise RuntimeError('live playback requires fresh armed participants')
            if (self.phase == 'playing' and self.control.snapshot()['owner'] == 'quest' and
                    self._expired(now)):
                self.revoke_and_pause(epoch)
                self._diagnostic('mute_ack', 'rejected')
                raise RuntimeError('mute lease expired')
            super().muted(principal, epoch, session)
            if (preparing and ticket_phase is LiveStartPhase.PREPARING and
                    not self.state._acknowledge_live_start_ticket(ticket, 'muted', principal)):
                self._diagnostic('mute_ack', 'rejected')
                raise RuntimeError('scheduled live ticket rejected mute acknowledgement')
            self._mute_deadlines[principal] = now + self.mute_lease_seconds
            self._diagnostic('mute_ack', 'accepted')

    def _expired(self, now):
        return any(self._mute_deadlines.get(p, 0) <= now for p in self._participants)

    def commit_live(self, principal, epoch, session):
        return self.commit(principal, epoch, session)

    def commit(self, principal, epoch, session):
        with self.state.lock:
            self._check(principal, epoch, session)
            now = time.monotonic()
            if self._armed_expired(now):
                raise RuntimeError('fresh participant armed acknowledgements required')
            if self._expired(now):
                raise RuntimeError('fresh participant mute acknowledgements required')
            ticket = self.state._live_start_ticket
            if (ticket is not None and
                    (self.state._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.CONSUMED or
                     not self.state._live_start_ticket_authorizes_admission(ticket))):
                raise RuntimeError('scheduled live admission is unavailable')
            bound_gate = self._ticket_output_gate
            if ticket is not None:
                if bound_gate is None:
                    raise RuntimeError('scheduled output gate is unavailable')
                bound_ticket, output_gate = bound_gate
                if bound_ticket is not ticket or output_gate.revoked:
                    raise RuntimeError('scheduled output gate is unavailable')
            if (ticket is not None and
                    self.state._live_start_ticket_ledger.arming_deadline(ticket) is not None):
                admission = self._ticket_admission
                if (admission is None or admission.ticket is not ticket or admission.revoked or
                        getattr(self._silent_receiver.sink, 'session', None) is not admission.session):
                    raise RuntimeError('scheduled start requires the route timestamped PCM pipeline')
                if not admission.allows_route_commit():
                    self.revoke_and_pause(epoch)
                    raise RuntimeError('scheduled decoder admission is unavailable')
                # Retry a successful commit without moving its anchor or opening
                # another sink. The first commit must finish inside the window.
                if (not output_gate.allows(ticket) and
                        self.state._live_start_ticket_ledger.commit_expired(
                            ticket, self.state._live_start_clock_ns())):
                    self.revoke_and_pause(epoch)
                    raise RuntimeError('scheduled route commit missed its deadline')
                if output_gate.allows(ticket):
                    return
            result = super().commit(principal, epoch, session)
            if (self._ticket_admission is not None and
                    not self._ticket_admission.allows_route_commit()):
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled decoder admission is unavailable')
            if (ticket is not None and not output_gate.allows(ticket) and
                    self.state._live_start_ticket_ledger.commit_expired(
                        ticket, self.state._live_start_clock_ns())):
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled route commit missed its deadline')
            if bound_gate is not None and not output_gate.commit(ticket):
                self.revoke_and_pause(epoch)
                raise RuntimeError('scheduled output gate was revoked during route commit')
            if ticket is not None:
                self.state._cancel_live_start_deadline_locked()
            return result

    def _watch_mutes(self, epoch, session):
        while True:
            time.sleep(.1)
            with self.state.lock:
                if not self.binding or self.binding[0] != epoch or self.binding[2] != session:
                    return
                now = time.monotonic()
                if (self._armed_expired(now) or
                        (self._mute_grace is not None and now >= self._mute_grace and self._expired(now))):
                    self.revoke_and_pause(epoch)
                    return

    def invalidate(self, epoch=None):
        state = self.state
        if state is not None:
            with state.lock:
                ticket = state._live_start_ticket
                current_binding = self.binding
                exact_route_ticket = (
                    ticket is not None and
                    isinstance(current_binding, tuple) and len(current_binding) == 5 and
                    ticket.binding.route_epoch == current_binding[0] and
                    ticket.binding.route_session == current_binding[2] and
                    (epoch is None or ticket.binding.route_epoch == epoch)
                )
                if exact_route_ticket:
                    self._pending_live_start_teardown_ticket = ticket
                    state._request_live_start_ticket_revoke(ticket, 'cancelled')
        bound_gate = self._ticket_output_gate
        if (bound_gate is not None and
                (epoch is None or bound_gate[0].binding.route_epoch == epoch)):
            bound_gate[1].revoke(bound_gate[0])
            self._ticket_output_gate = None
            # Keep the admission until the teardown hook stops its queue owner
            # and closes the matching generation's output. Clearing this here
            # loses the identity required by close_output and can leak a stream.
        result = super().invalidate(epoch)
        if result:
            self._rebootstrap_epoch = None
            self._mute_deadlines.clear()
            self._armed_deadlines.clear()
            self._mute_grace = None
        return result
