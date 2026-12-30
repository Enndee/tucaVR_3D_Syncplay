"""Pure endpoint identity/format binding for a future shared-session sink.

This module performs no device enumeration or I/O. A caller must provide the
explicitly selected stable endpoint ID and the complete format it intends to
use. The profile is then immutable for that stream generation; a missing or
changed negotiated profile fails closed instead of selecting a fallback.
"""

from dataclasses import dataclass


class AudioEndpointProfileError(ValueError):
    """An endpoint identity or negotiated format is missing or incompatible."""


@dataclass(frozen=True)
class AudioEndpointProfile:
    endpoint_id: str
    sample_format: str
    sample_rate: int
    channels: int
    channel_layout: str

    def __post_init__(self):
        for value, field, limit in (
                (self.endpoint_id, 'endpoint ID', 256),
                (self.sample_format, 'sample format', 64),
                (self.channel_layout, 'channel layout', 64)):
            if (not isinstance(value, str) or not value or len(value) > limit
                    or value != value.strip() or not value.isprintable()):
                raise AudioEndpointProfileError('invalid ' + field)
        if type(self.sample_rate) is not int or not 1 <= self.sample_rate <= 768_000:
            raise AudioEndpointProfileError('invalid sample rate')
        if type(self.channels) is not int or not 1 <= self.channels <= 64:
            raise AudioEndpointProfileError('invalid channel count')


class AudioEndpointFence:
    """Bind one explicit profile for one stream generation; no fallback allowed."""

    def __init__(self, generation, expected_profile):
        if type(generation) is not int or generation <= 0:
            raise AudioEndpointProfileError('invalid stream generation')
        if not isinstance(expected_profile, AudioEndpointProfile):
            raise AudioEndpointProfileError('explicit endpoint profile required')
        self.generation = generation
        self.expected = expected_profile
        self.negotiated = None
        self.revoked = False

    def arm(self, generation, negotiated_profile):
        """Accept the exact selected profile once for this generation."""
        if self.revoked:
            return False
        if type(generation) is not int or generation != self.generation:
            return False
        if self.negotiated is not None:
            if negotiated_profile == self.negotiated:
                return True
            self.revoke()
            return False
        if not isinstance(negotiated_profile, AudioEndpointProfile):
            self.revoke()
            return False
        if negotiated_profile != self.expected:
            self.revoke()
            return False
        self.negotiated = negotiated_profile
        return True

    def validate(self, generation, current_profile):
        """Confirm identity/format still match; mismatch permanently revokes."""
        if self.revoked or type(generation) is not int or generation != self.generation:
            return False
        if self.negotiated is None:
            return False
        if (not isinstance(current_profile, AudioEndpointProfile)
                or current_profile != self.negotiated):
            self.revoke()
            return False
        return True

    def revoke(self):
        self.revoked = True
        self.negotiated = None