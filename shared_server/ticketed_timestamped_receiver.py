"""Typed TQA2 ingress for one ticket-bound timestamped decoder generation.

This adapter accepts compressed packets only through TicketedPcmAdmission.
It can prime a held mapped PCM queue before route commit, but it does not open
an endpoint or release samples. The receiver must separately bind this sink to
its exact route and use its cancellation/failure lifecycle.
"""

import math
import threading
import time

try:
    from .scheduled_live_ticket import LiveStartTicket
    from .ticketed_pcm_admission import TicketedPcmAdmission
    from .ticketed_audio_diagnostics import (
        decoder_worker_failure_detail,
        packet_admission_failure_detail,
        safe_ticketed_audio_failure_detail,
    )
    from .timestamped_decode_session import DecodeSessionState, DecoderGeneration
except ImportError:
    from scheduled_live_ticket import LiveStartTicket
    from ticketed_pcm_admission import TicketedPcmAdmission
    from ticketed_audio_diagnostics import (
        decoder_worker_failure_detail,
        packet_admission_failure_detail,
        safe_ticketed_audio_failure_detail,
    )
    from timestamped_decode_session import DecodeSessionState, DecoderGeneration


_FAILED_STATES = frozenset((DecodeSessionState.FAILED,
                            DecodeSessionState.QUARANTINED))


class TicketedTimestampedReceiverSink:
    """Admit exact route packets and fence decoder teardown to receiver END."""

    def __init__(self, admission=None, *, admission_factory=None,
                 route_epoch, generation, close_timeout=5.0,
                 on_clean_end=None, source_identity_validator=None):
        if ((admission is None) == (admission_factory is None) or
                (admission is not None and not isinstance(admission, TicketedPcmAdmission)) or
                (admission_factory is not None and not callable(admission_factory))):
            raise ValueError('provide one ticketed PCM admission or factory')
        if (type(route_epoch) is not int or route_epoch <= 0 or
                type(generation) is not int or generation <= 0):
            raise ValueError('invalid receiver route/generation identity')
        if (type(close_timeout) not in (int, float) or
                not math.isfinite(close_timeout) or close_timeout <= 0):
            raise ValueError('invalid decoder close timeout')
        if on_clean_end is not None and not callable(on_clean_end):
            raise ValueError('clean-END drain callback must be callable')
        if not callable(source_identity_validator):
            raise ValueError('ticketed source identity validator required')

        self.admission = None
        self._admission_factory = admission_factory
        self._admission_lock = threading.Lock()
        self.route_epoch = route_epoch
        self.generation = generation
        self.close_timeout = float(close_timeout)
        self.on_clean_end = on_clean_end
        self.source_identity_validator = source_identity_validator
        self.failure_event = threading.Event()
        self._failure_detail_lock = threading.Lock()
        self._failure_detail = None
        self.cancel_observed = threading.Event()
        self._closed = threading.Event()
        self._poisoned = threading.Event()
        self._clean_completion = False
        self._monitor = None
        if admission is not None:
            self._bind_admission(admission, None, None, None)

    def validate_source_identity(self, stream_config):
        """Reject a sender before READY unless it names the exact host source."""
        if not isinstance(stream_config, dict):
            raise ValueError('invalid ticketed source identity')
        identity = {key: stream_config[key]
                    for key in ('media_id', 'media_generation', 'stream_index')}
        self.source_identity_validator(identity)

    @property
    def session(self):
        admission = self.admission
        return None if admission is None else admission.session

    @property
    def failure_detail(self):
        with self._failure_detail_lock:
            return self._failure_detail

    def _set_failure_detail(self, detail):
        detail = safe_ticketed_audio_failure_detail(detail)
        if detail is None:
            return
        with self._failure_detail_lock:
            if self._failure_detail is None:
                self._failure_detail = detail

    def _bind_admission(self, admission, origin_pts, time_base_num, time_base_den,
                        *, start_monitor=True):
        ticket = admission.ticket
        session = admission.session
        identity = getattr(session, 'identity', None)
        if not isinstance(ticket, LiveStartTicket):
            raise ValueError('receiver identity does not match ticketed decoder')
        if ticket.binding.route_epoch != self.route_epoch:
            # The factory may have returned an admission owned by a different
            # route. Do not revoke that unrelated route while rejecting it.
            raise ValueError('receiver identity does not match ticketed decoder')
        if (getattr(identity, 'route_epoch', None) != self.route_epoch or
                getattr(identity, 'generation', None) != self.generation):
            self._discard_admission(admission)
            raise ValueError('receiver identity does not match ticketed decoder')
        if origin_pts is not None and (
                getattr(session, 'origin_pts', None) != origin_pts or
                getattr(session, 'time_base_num', None) != time_base_num or
                getattr(session, 'time_base_den', None) != time_base_den):
            self._discard_admission(admission)
            raise ValueError('decoder origin does not match first packet')
        if session.state is not DecodeSessionState.RUNNING:
            self._discard_admission(admission)
            raise ValueError('ticketed decoder session must already be running')
        self.admission = admission
        if start_monitor:
            self._monitor = threading.Thread(
                target=self._watch_decoder,
                name=f'ticketed-pcm-watch-{self.route_epoch}-{self.generation}',
                daemon=True)
            self._monitor.start()

    def _discard_admission(self, admission):
        """Revoke and join only an admission that belongs to this route."""
        ticket = getattr(admission, 'ticket', None)
        if (not isinstance(ticket, LiveStartTicket) or
                ticket.binding.route_epoch != self.route_epoch):
            return
        try:
            admission.request_revoke()
        finally:
            session = admission.session
            session.cancel()
            if not session.join(self.close_timeout):
                raise TimeoutError('rejected ticketed decoder did not stop')

    def _admission_for_packet(self, pts, time_base_num, time_base_den):
        if self._poisoned.is_set():
            raise RuntimeError('ticketed receiver sink is invalidated')
        admission = self.admission
        if admission is not None:
            return admission
        with self._admission_lock:
            admission = self.admission
            if admission is None:
                if self._admission_factory is None:
                    raise RuntimeError('ticketed PCM admission is unavailable')
                identity = DecoderGeneration(self.route_epoch, self.generation)
                admission = self._admission_factory(
                    identity, pts, time_base_num, time_base_den)
                if not isinstance(admission, TicketedPcmAdmission):
                    raise TypeError('ticketed PCM admission factory returned an invalid object')
                self._bind_admission(
                    admission, pts, time_base_num, time_base_den)
            return admission

    def write(self, data):
        raise RuntimeError('ticketed timestamped decoder requires packet metadata')

    def write_packet(self, data, *, route_epoch, generation, pts, dts,
                     time_base_num, time_base_den):
        if self._closed.is_set():
            raise RuntimeError('ticketed receiver sink is closed')
        if (type(route_epoch) is not int or type(generation) is not int or
                route_epoch != self.route_epoch or generation != self.generation):
            self._poisoned.set()
            self._set_failure_detail('ticketed_packet_identity_mismatch')
            admission = self.admission
            if (admission is not None and
                    admission.ticket.binding.route_epoch == self.route_epoch):
                admission.request_revoke()
            raise ValueError('packet belongs to a different ticketed route')
        try:
            admission = self._admission_for_packet(pts, time_base_num, time_base_den)
            return admission.admit_packet(
                data, route_epoch=route_epoch, generation=generation,
                pts=pts, dts=dts, time_base_num=time_base_num,
                time_base_den=time_base_den)
        except Exception as exc:
            self._set_failure_detail(packet_admission_failure_detail(exc))
            raise

    def admit_precommit_packet(self, data, *, route_epoch, generation, pts, dts,
                               time_base_num, time_base_den):
        """Decode a record admitted before receiver commit; output stays fenced."""
        return self.write_packet(
            data, route_epoch=route_epoch, generation=generation,
            pts=pts, dts=dts, time_base_num=time_base_num,
            time_base_den=time_base_den)

    def drain(self):
        self.drain_with_cancel(threading.Event())

    def drain_with_cancel(self, cancel):
        """Flush only on explicit receiver END; cancellation discards the generation."""
        if not isinstance(cancel, threading.Event):
            raise ValueError('receiver cancellation event is required')
        session = self.session
        if session is None:
            raise RuntimeError('ticketed receiver ended before decoder admission')
        if cancel.is_set():
            self.cancel_observed.set()
            self._cancel_and_join()
            return
        session.finish_input()
        deadline = time.monotonic() + self.close_timeout
        while not session.wait_worker_done(min(0.05, max(0.0, deadline - time.monotonic()))):
            if cancel.is_set():
                self.cancel_observed.set()
                self._cancel_and_join()
                return
            if time.monotonic() >= deadline:
                session.join(0)
                raise TimeoutError('ticketed decoder did not finish before END deadline')
        if cancel.is_set():
            self.cancel_observed.set()
            self._cancel_and_join()
            return
        if session.state is not DecodeSessionState.COMPLETED:
            raise RuntimeError('ticketed decoder did not complete cleanly')
        if self.on_clean_end is not None:
            self.on_clean_end(cancel)
            if cancel.is_set():
                self.cancel_observed.set()
                self._cancel_and_join()
                return
        self._clean_completion = True

    def _cancel_and_join(self):
        admission = self.admission
        if admission is None:
            return
        admission.request_revoke()
        admission.session.cancel()
        if not admission.session.join(self.close_timeout):
            raise TimeoutError('cancelled ticketed decoder did not stop')

    def _watch_decoder(self):
        while not self._closed.is_set():
            session = self.session
            if session is None:
                return
            if session.wait_worker_done(0.05):
                if session.state in _FAILED_STATES and not self._closed.is_set():
                    self._set_failure_detail(
                        decoder_worker_failure_detail(session.failure))
                    self.failure_event.set()
                return

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        if not self._clean_completion:
            self._cancel_and_join()
        if self._monitor is not None:
            self._monitor.join(min(self.close_timeout, 0.1))


__all__ = ['TicketedTimestampedReceiverSink']
