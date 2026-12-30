"""State-owned scheduled live-audio ticket lifecycle, without I/O or output.

The owner calls this ledger only while holding its State lock. It deliberately
does not create timers, touch transport/decoder/sink objects, or release a
device. A later route adapter must keep those effects outside State.lock.
"""

from dataclasses import dataclass, field
from enum import Enum, auto
import re
import threading

from audio_timing import MAX_MONOTONIC_NS, MappedPcmPrimingEvidence


@dataclass(frozen=True)
class LiveStartBinding:
    clock_domain_id: str
    route_epoch: int
    route_session: str
    state_revision: int
    media_id: str
    media_generation: int
    stream_index: int
    roster_generation: int
    participants: frozenset


@dataclass(frozen=True)
class LiveStartTicket:
    generation: int
    binding: LiveStartBinding
    _revoked_event: threading.Event = field(
        default_factory=threading.Event, compare=False, repr=False)

    @property
    def revoked(self):
        """Lock-free revocation publication for downstream admission fences."""
        return self._revoked_event.is_set()

    def _publish_revocation(self):
        self._revoked_event.set()


@dataclass(frozen=True)
class LiveStartClockPolicy:
    """Explicit caller policy for converting one server deadline to two clients."""

    max_sample_age_ns: int
    max_uncertainty_twice_ns: int
    max_offset_deviation_twice_ns: int
    max_total_uncertainty_twice_ns: int
    max_relative_drift_ppb: int
    max_pair_skew_ns: int
    minimum_lead_ns: int

    def __post_init__(self):
        values = (
            self.max_sample_age_ns,
            self.max_uncertainty_twice_ns,
            self.max_offset_deviation_twice_ns,
            self.max_total_uncertainty_twice_ns,
            self.max_relative_drift_ppb,
            self.max_pair_skew_ns,
            self.minimum_lead_ns,
        )
        if any(type(value) is not int or not 0 <= value <= MAX_MONOTONIC_NS
               for value in values):
            raise ValueError('invalid live start clock policy')


@dataclass(frozen=True)
class LiveStartClockQualification:
    """Immutable evidence for mapping one deadline into an exact two-client roster."""

    binding: LiveStartBinding
    policy: LiveStartClockPolicy
    server_clock_id: str
    deadline_ns: int
    clock_generation: int
    deadline_windows_ns: tuple
    selected_samples: tuple

    def __post_init__(self):
        if (not isinstance(self.binding, LiveStartBinding) or
                not isinstance(self.policy, LiveStartClockPolicy) or
                not isinstance(self.server_clock_id, str) or
                not re.fullmatch(r'[0-9a-f]{32}', self.server_clock_id) or
                self.server_clock_id != self.binding.clock_domain_id or
                type(self.deadline_ns) is not int or
                not 0 <= self.deadline_ns <= MAX_MONOTONIC_NS or
                type(self.clock_generation) is not int or
                not 0 <= self.clock_generation <= MAX_MONOTONIC_NS or
                not isinstance(self.deadline_windows_ns, tuple) or
                not isinstance(self.selected_samples, tuple)):
            raise ValueError('invalid live start clock qualification')
        windows = {}
        for item in self.deadline_windows_ns:
            if (not isinstance(item, tuple) or len(item) != 3 or
                    not isinstance(item[0], str) or not item[0] or
                    type(item[1]) is not int or type(item[2]) is not int or
                    not 0 <= item[1] <= MAX_MONOTONIC_NS or
                    not item[1] <= item[2] <= MAX_MONOTONIC_NS or
                    item[0] in windows):
                raise ValueError('invalid live start deadline window')
            windows[item[0]] = (item[1], item[2])
        samples = {}
        for item in self.selected_samples:
            if (not isinstance(item, tuple) or len(item) != 5 or
                    not isinstance(item[0], str) or not item[0] or
                    not isinstance(item[1], str) or not item[1] or
                    type(item[2]) is not int or
                    not 0 <= item[2] <= MAX_MONOTONIC_NS or
                    type(item[3]) is not int or
                    type(item[4]) is not int or
                    not 0 <= item[4] <= MAX_MONOTONIC_NS or
                    item[0] in samples):
                raise ValueError('invalid selected clock sample')
            samples[item[0]] = item[1:]
        participants = self.binding.participants
        if set(windows) != participants or set(samples) != participants:
            raise ValueError('clock qualification must cover the exact roster')
        client_clock_ids = {item[1] for item in self.selected_samples}
        if (len(client_clock_ids) != len(participants) or
                len(client_clock_ids) < 1 or
                any(not re.fullmatch(r'[0-9a-f]{32}', clock_id)
                    for clock_id in client_clock_ids)):
            raise ValueError('clock qualification requires one distinct clock epoch per participant')
        participant_list = sorted(participants)
        if len(participant_list) >= 2:
            # Each deadline window lives in its own participant's origin-relative
            # monotonic domain, both converted from the same server deadline_ns.
            # Worst-case inter-headset skew is the sum of the two half-widths.
            widths = [windows[p][1] - windows[p][0] for p in participant_list]
            widths.sort(reverse=True)
            worst_case_skew = (widths[0] + widths[1] + 1) // 2
            if worst_case_skew > self.policy.max_pair_skew_ns:
                raise ValueError('clock qualification exceeds pair skew policy')


@dataclass(frozen=True)
class LiveStartPipelinePolicy:
    """Explicit minimum queued PCM depth and evidence freshness for scheduling."""

    minimum_queued_samples: int
    maximum_evidence_age_ns: int

    def __post_init__(self):
        if (type(self.minimum_queued_samples) is not int or
                self.minimum_queued_samples <= 0 or
                type(self.maximum_evidence_age_ns) is not int or
                not 0 <= self.maximum_evidence_age_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid live start pipeline policy')


@dataclass(frozen=True)
class LiveStartPipelineQualification:
    """Exact ticket-bound queue evidence accepted for one scheduled deadline."""

    binding: LiveStartBinding
    policy: LiveStartPipelinePolicy
    deadline_ns: int
    evidence: MappedPcmPrimingEvidence

    def __post_init__(self):
        if (not isinstance(self.binding, LiveStartBinding) or
                not isinstance(self.policy, LiveStartPipelinePolicy) or
                not isinstance(self.evidence, MappedPcmPrimingEvidence) or
                type(self.deadline_ns) is not int or
                not 0 < self.deadline_ns <= MAX_MONOTONIC_NS or
                self.evidence.pipeline_binding != self.binding or
                self.evidence.decoder_identity.route_epoch != self.binding.route_epoch or
                self.evidence.start_ns != self.deadline_ns or
                self.evidence.observed_ns >= self.deadline_ns or
                self.evidence.queued_samples < self.policy.minimum_queued_samples):
            raise ValueError('invalid live start pipeline qualification')


class LiveStartPhase(Enum):
    PREPARING = auto()
    SCHEDULED = auto()
    RELEASED = auto()
    CONSUMED = auto()
    REVOKING = auto()
    REVOKED = auto()
    QUARANTINED = auto()


@dataclass
class _Record:
    ticket: LiveStartTicket
    phase: LiveStartPhase = LiveStartPhase.PREPARING
    target_monotonic_ns: int | None = None
    arming_deadline_ns: int | None = None
    last_observed_ns: int | None = None
    released_ns: int | None = None
    clock_qualification: LiveStartClockQualification | None = None
    pipeline_qualification: LiveStartPipelineQualification | None = None
    consumed_binding: LiveStartBinding | None = None
    ready: set | None = None
    armed: set | None = None
    muted: set | None = None
    start_ready: set | None = None
    reason: str | None = None

    def __post_init__(self):
        self.ready = set()
        self.armed = set()
        self.muted = set()
        self.start_ready = set()


class StateLiveStartTicketLedger:
    """Single-current-ticket lifecycle; caller serializes access with State.lock."""

    _REASONS = frozenset({
        'state_changed', 'participant_lost', 'route_failed', 'cancelled',
        'missed_deadline', 'stale_binding', 'clock_regression',
        'teardown_failed', 'closed',
    })

    def __init__(self, *, max_lateness_ns=50_000_000, allow_dynamic_roster=False):
        if (type(max_lateness_ns) is not int or
                not 0 <= max_lateness_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid live ticket lateness bound')
        self.max_lateness_ns = max_lateness_ns
        self.allow_dynamic_roster = bool(allow_dynamic_roster)
        self._next_generation = 1
        self._current = None

    def _validate_binding(self, binding):
        if not isinstance(binding, LiveStartBinding):
            raise ValueError('invalid live start binding')
        roster_ok = (
            len(binding.participants) >= 1
            if self.allow_dynamic_roster
            else len(binding.participants) == 2
        )
        if (not isinstance(binding.clock_domain_id, str) or
                not re.fullmatch(r'[0-9a-f]{32}', binding.clock_domain_id) or
                type(binding.route_epoch) is not int or binding.route_epoch <= 0 or
                not isinstance(binding.route_session, str) or not binding.route_session or
                type(binding.state_revision) is not int or binding.state_revision <= 0 or
                not isinstance(binding.media_id, str) or not binding.media_id or
                type(binding.media_generation) is not int or binding.media_generation < 0 or
                type(binding.stream_index) is not int or binding.stream_index < 0 or
                type(binding.roster_generation) is not int or binding.roster_generation < 0 or
                not isinstance(binding.participants, frozenset) or
                not roster_ok or
                any(not isinstance(item, str) or not item for item in binding.participants)):
            raise ValueError('invalid live start binding')

    def reserve(self, binding):
        self._validate_binding(binding)
        if self._current is not None:
            raise RuntimeError('live start reservation still owned')
        ticket = LiveStartTicket(self._next_generation, binding)
        self._next_generation += 1
        self._current = _Record(ticket)
        return ticket

    def _record(self, ticket):
        record = self._current
        if record is None or record.ticket is not ticket:
            return None
        return record

    def acknowledge(self, ticket, kind, participant):
        record = self._record(ticket)
        if record is None or record.phase is not LiveStartPhase.PREPARING:
            return False
        if (kind not in ('ready', 'armed', 'muted') or
                not isinstance(participant, str) or not participant or
                participant not in ticket.binding.participants):
            return False
        getattr(record, kind).add(participant)
        return True

    def schedule(self, ticket, clock_qualification, pipeline_qualification, now_ns,
                 *, arming_deadline_ns=None):
        record = self._record(ticket)
        if record is None or record.phase is not LiveStartPhase.PREPARING:
            return False
        participants = ticket.binding.participants
        if (not isinstance(clock_qualification, LiveStartClockQualification) or
                clock_qualification.binding != ticket.binding or
                clock_qualification.server_clock_id != ticket.binding.clock_domain_id or
                not isinstance(pipeline_qualification, LiveStartPipelineQualification) or
                pipeline_qualification.binding != ticket.binding or
                pipeline_qualification.deadline_ns != clock_qualification.deadline_ns):
            return False
        target_monotonic_ns = clock_qualification.deadline_ns
        if (record.ready != participants or record.armed != participants or
                record.muted != participants or
                type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                now_ns < pipeline_qualification.evidence.observed_ns or
                now_ns - pipeline_qualification.evidence.observed_ns >
                pipeline_qualification.policy.maximum_evidence_age_ns or
                target_monotonic_ns - now_ns < clock_qualification.policy.minimum_lead_ns):
            return False
        if (type(target_monotonic_ns) is not int or
                not 0 <= target_monotonic_ns <= MAX_MONOTONIC_NS or
                type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                target_monotonic_ns <= now_ns):
            return False
        # A coordinated start needs time to consume and commit after both
        # viewers acknowledge the plan. Preserve the old single-deadline seam
        # for existing callers; the new protocol explicitly supplies the cutoff.
        if arming_deadline_ns is not None and (
                type(arming_deadline_ns) is not int or
                not 0 <= arming_deadline_ns <= MAX_MONOTONIC_NS or
                arming_deadline_ns <= now_ns or
                target_monotonic_ns - arming_deadline_ns <= self.max_lateness_ns):
            return False
        record.target_monotonic_ns = target_monotonic_ns
        record.arming_deadline_ns = arming_deadline_ns
        record.last_observed_ns = now_ns
        record.clock_qualification = clock_qualification
        record.pipeline_qualification = pipeline_qualification
        record.phase = LiveStartPhase.SCHEDULED
        return True

    def acknowledge_start(self, ticket, participant, now_ns, *, arming_deadline_ns,
                          presentation_ns):
        """Record installation of this immutable plan by one exact viewer."""
        record = self._record(ticket)
        if (record is None or record.arming_deadline_ns is None or
                record.phase not in (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED,
                                     LiveStartPhase.CONSUMED) or
                participant not in ticket.binding.participants or
                type(arming_deadline_ns) is not int or
                not 0 <= arming_deadline_ns <= MAX_MONOTONIC_NS or
                type(presentation_ns) is not int or
                not 0 <= presentation_ns <= MAX_MONOTONIC_NS or
                arming_deadline_ns != record.arming_deadline_ns or
                presentation_ns != record.target_monotonic_ns):
            return False
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                now_ns < record.last_observed_ns):
            self._begin_revoke(record, 'clock_regression')
            return False
        record.last_observed_ns = now_ns
        # A retried receipt can report success without extending any deadline.
        if participant in record.start_ready:
            return True
        if record.phase is not LiveStartPhase.SCHEDULED or now_ns >= arming_deadline_ns:
            return False
        record.start_ready.add(participant)
        return True

    def release(self, ticket, now_ns, current_binding):
        record = self._record(ticket)
        if record is None or record.phase is not LiveStartPhase.SCHEDULED:
            return False
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid release clock')
        if record.last_observed_ns is not None and now_ns < record.last_observed_ns:
            self._begin_revoke(record, 'clock_regression')
            return False
        record.last_observed_ns = now_ns
        if current_binding != ticket.binding:
            self._begin_revoke(record, 'stale_binding')
            return False
        release_ns = (record.arming_deadline_ns if record.arming_deadline_ns is not None
                      else record.target_monotonic_ns)
        if now_ns < release_ns:
            return False
        if now_ns - release_ns > self.max_lateness_ns:
            self._begin_revoke(record, 'missed_deadline')
            return False
        if (record.arming_deadline_ns is not None and
                record.start_ready != ticket.binding.participants):
            self._begin_revoke(record, 'participant_lost')
            return False
        record.released_ns = now_ns
        record.phase = LiveStartPhase.RELEASED
        return True

    def consume(self, ticket, now_ns, current_binding, consumed_binding):
        record = self._record(ticket)
        if (record is None or record.phase is not LiveStartPhase.RELEASED or
                current_binding != ticket.binding or
                not isinstance(consumed_binding, LiveStartBinding)):
            return False
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS):
            self._begin_revoke(record, 'missed_deadline')
            return False
        if record.last_observed_ns is not None and now_ns < record.last_observed_ns:
            self._begin_revoke(record, 'clock_regression')
            return False
        release_ns = (record.arming_deadline_ns if record.arming_deadline_ns is not None
                      else record.target_monotonic_ns)
        if (release_ns is None or now_ns < release_ns or
                now_ns - release_ns > self.max_lateness_ns):
            self._begin_revoke(record, 'missed_deadline')
            return False
        expected = ticket.binding
        if (consumed_binding.clock_domain_id != expected.clock_domain_id or
                consumed_binding.route_epoch != expected.route_epoch or
                consumed_binding.route_session != expected.route_session or
                consumed_binding.state_revision != expected.state_revision + 1 or
                consumed_binding.media_id != expected.media_id or
                consumed_binding.media_generation != expected.media_generation or
                consumed_binding.stream_index != expected.stream_index or
                consumed_binding.roster_generation != expected.roster_generation or
                consumed_binding.participants != expected.participants):
            return False
        try:
            self._validate_binding(consumed_binding)
        except ValueError:
            return False
        record.last_observed_ns = now_ns
        record.consumed_binding = consumed_binding
        record.phase = LiveStartPhase.CONSUMED
        return True

    def authorizes_admission(self, ticket, current_binding):
        record = self._record(ticket)
        return (record is not None and
                ((record.phase is LiveStartPhase.RELEASED and
                  current_binding == ticket.binding) or
                 (record.phase is LiveStartPhase.CONSUMED and
                  current_binding == record.consumed_binding)))

    def _begin_revoke(self, record, reason):
        if reason not in self._REASONS:
            reason = 'route_failed'
        record.ticket._publish_revocation()
        record.phase = LiveStartPhase.REVOKING
        record.reason = reason
        record.ready.clear()
        record.armed.clear()
        record.muted.clear()
        record.start_ready.clear()

    def revoke(self, ticket, reason):
        record = self._record(ticket)
        if record is None or record.phase in (
                LiveStartPhase.REVOKING, LiveStartPhase.REVOKED,
                LiveStartPhase.QUARANTINED):
            return False
        self._begin_revoke(record, reason)
        return True

    def quarantine(self, ticket, reason='teardown_failed'):
        record = self._record(ticket)
        if record is None:
            return False
        record.ticket._publish_revocation()
        record.phase = LiveStartPhase.QUARANTINED
        record.reason = reason if reason in self._REASONS else 'teardown_failed'
        record.ready.clear()
        record.armed.clear()
        record.muted.clear()
        record.start_ready.clear()
        return True

    def acknowledge_teardown(self, ticket):
        record = self._record(ticket)
        if record is None or record.phase is not LiveStartPhase.REVOKING:
            return False
        record.phase = LiveStartPhase.REVOKED
        self._current = None
        return True

    def resolve_quarantine(self, ticket, *, teardown_confirmed):
        record = self._record(ticket)
        if (record is None or record.phase is not LiveStartPhase.QUARANTINED or
                teardown_confirmed is not True):
            return False
        record.phase = LiveStartPhase.REVOKED
        self._current = None
        return True

    def phase(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.phase

    def deadline(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.target_monotonic_ns

    def arming_deadline(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.arming_deadline_ns

    def release_deadline(self, ticket):
        cutoff = self.arming_deadline(ticket)
        return self.deadline(ticket) if cutoff is None else cutoff

    def commit_expired(self, ticket, now_ns):
        """Fail a coordinated start whose downstream commit missed its window."""
        record = self._record(ticket)
        if record is None or record.arming_deadline_ns is None:
            return False
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                now_ns < record.last_observed_ns):
            self._begin_revoke(record, 'clock_regression')
            return True
        if now_ns - record.arming_deadline_ns > self.max_lateness_ns:
            self._begin_revoke(record, 'missed_deadline')
            return True
        record.last_observed_ns = now_ns
        return False

    def clock_qualification(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.clock_qualification

    def pipeline_qualification(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.pipeline_qualification

    def admission_binding(self, ticket):
        record = self._record(ticket)
        if record is None:
            return None
        if record.phase is LiveStartPhase.CONSUMED:
            return record.consumed_binding
        return ticket.binding

    def reason(self, ticket):
        record = self._record(ticket)
        return None if record is None else record.reason
