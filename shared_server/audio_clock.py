"""Pure validation for caller-supplied endpoint clock observations.

No clock is queried here. Observations retain their source identity, generation,
sample time, position, and uncertainty; this module does not extrapolate position
or choose freshness/uncertainty thresholds for scheduling.
"""

from dataclasses import dataclass


class AudioClockObservationError(ValueError):
    """A clock observation is malformed or violates its generation fence."""


@dataclass(frozen=True)
class AudioClockObservation:
    generation: int
    source_id: str
    sample_time_ns: int
    position_ns: int
    uncertainty_ns: int

    def __post_init__(self):
        if type(self.generation) is not int or self.generation <= 0:
            raise AudioClockObservationError('invalid clock generation')
        if (not isinstance(self.source_id, str) or not self.source_id
                or len(self.source_id) > 256 or self.source_id != self.source_id.strip()
                or not self.source_id.isprintable()):
            raise AudioClockObservationError('invalid clock source')
        for value, field in ((self.sample_time_ns, 'sample time'),
                             (self.position_ns, 'clock position'),
                             (self.uncertainty_ns, 'clock uncertainty')):
            if type(value) is not int or value < 0:
                raise AudioClockObservationError('invalid ' + field)


class AudioClockFence:
    """Accept ordered observations from one explicitly bound clock generation."""

    def __init__(self, generation, source_id):
        if type(generation) is not int or generation <= 0:
            raise AudioClockObservationError('invalid clock generation')
        if (not isinstance(source_id, str) or not source_id
                or len(source_id) > 256 or source_id != source_id.strip()
                or not source_id.isprintable()):
            raise AudioClockObservationError('invalid clock source')
        self.generation = generation
        self.source_id = source_id
        self.last_sample = None
        self.revoked = False

    def observe(self, sample):
        """Accept an ordered sample; reject stale epochs and revoke on source/time jumps."""
        if self.revoked:
            return False
        if not isinstance(sample, AudioClockObservation):
            self.revoke()
            return False
        if type(sample.generation) is not int:
            self.revoke()
            return False
        if sample.generation != self.generation:
            return False
        if sample.source_id != self.source_id:
            self.revoke()
            return False
        previous = self.last_sample
        if previous is not None and (
                sample.sample_time_ns < previous.sample_time_ns
                or sample.position_ns < previous.position_ns):
            self.revoke()
            return False
        self.last_sample = sample
        return True

    def is_usable(self, now_ns, max_age_ns, max_uncertainty_ns):
        """Check freshness/uncertainty against explicit caller-supplied bounds."""
        if any(type(value) is not int or value < 0
               for value in (now_ns, max_age_ns, max_uncertainty_ns)):
            raise AudioClockObservationError('invalid clock quality bound')
        sample = self.last_sample
        if self.revoked or sample is None or now_ns < sample.sample_time_ns:
            return False
        return (now_ns - sample.sample_time_ns <= max_age_ns
                and sample.uncertainty_ns <= max_uncertainty_ns)

    def revoke(self):
        self.revoked = True
        self.last_sample = None