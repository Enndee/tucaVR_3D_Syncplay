"""Pure four-timestamp clock-exchange arithmetic; no clock or network I/O."""

from dataclasses import dataclass


class ClockExchangeError(ValueError):
    """A timed clock exchange is malformed or inconsistent."""


@dataclass(frozen=True)
class ClockExchangeEstimate:
    # Offset is server time minus client time, represented in half-nanoseconds
    # to avoid rounding odd-nanosecond exchanges.
    server_minus_client_offset_twice_ns: int
    corrected_round_trip_ns: int
    uncertainty_twice_ns: int
    client_receive_ns: int
    client_clock_id: str
    server_clock_id: str
    # Timestamp from the server monotonic domain, captured during this exchange.
    # Legacy/synthetic candidates may omit it and cannot be used for
    # server-domain freshness selection.
    server_sample_ns: int | None = None

    def __post_init__(self):
        if (type(self.server_minus_client_offset_twice_ns) is not int
                or type(self.corrected_round_trip_ns) is not int
                or type(self.uncertainty_twice_ns) is not int
                or type(self.client_receive_ns) is not int
                or self.client_receive_ns < 0
                or (self.server_sample_ns is not None
                    and (type(self.server_sample_ns) is not int
                         or self.server_sample_ns < 0))
                or self.uncertainty_twice_ns < 0
                or self.uncertainty_twice_ns != abs(self.corrected_round_trip_ns)):
            raise ClockExchangeError('invalid clock estimate values')
        for clock_id in (self.client_clock_id, self.server_clock_id):
            if (not isinstance(clock_id, str) or not clock_id
                    or len(clock_id) > 256 or clock_id != clock_id.strip()
                    or not clock_id.isprintable()):
                raise ClockExchangeError('invalid clock identity')


def estimate_clock_exchange(client_send_ns, server_receive_ns,
                            server_send_ns, client_receive_ns, *,
                            client_clock_id, server_clock_id):
    """Calculate one NTP-style offset candidate from four monotonic timestamps.

    The estimate is only a candidate. Callers must retain exchange provenance,
    combine repeated exchanges, and apply their own freshness/outlier policy.
    """
    values = (client_send_ns, server_receive_ns,
              server_send_ns, client_receive_ns)
    if any(type(value) is not int or value < 0 for value in values):
        raise ClockExchangeError('invalid clock exchange timestamp')
    for clock_id in (client_clock_id, server_clock_id):
        if (not isinstance(clock_id, str) or not clock_id
                or len(clock_id) > 256 or clock_id != clock_id.strip()
                or not clock_id.isprintable()):
            raise ClockExchangeError('invalid clock identity')
    if client_receive_ns < client_send_ns or server_send_ns < server_receive_ns:
        raise ClockExchangeError('clock exchange timestamps regressed')

    corrected_round_trip_ns = ((client_receive_ns - client_send_ns)
                                - (server_send_ns - server_receive_ns))
    offset_twice_ns = ((server_receive_ns - client_send_ns)
                       + (server_send_ns - client_receive_ns))
    return ClockExchangeEstimate(
        server_minus_client_offset_twice_ns=offset_twice_ns,
        corrected_round_trip_ns=corrected_round_trip_ns,
        uncertainty_twice_ns=abs(corrected_round_trip_ns),
        client_receive_ns=client_receive_ns,
        client_clock_id=client_clock_id,
        server_clock_id=server_clock_id,
        server_sample_ns=server_send_ns,
    )


def select_clock_estimate(estimates, *, now_ns, max_age_ns,
                          max_uncertainty_twice_ns,
                          max_offset_deviation_twice_ns,
                          client_clock_id, server_clock_id):
    """Select the freshest-quality candidate under explicit caller policy.

    First reject stale or too-uncertain samples, then reject candidates farther
    than the caller's deviation bound from the remaining median offset. Among
    survivors choose the minimum-uncertainty sample, breaking ties by newest
    receive timestamp. This is a deterministic host helper, not a prescribed
    product policy; every threshold is required from the caller.
    """
    bounds = (now_ns, max_age_ns, max_uncertainty_twice_ns,
              max_offset_deviation_twice_ns)
    if any(type(value) is not int or value < 0 for value in bounds):
        raise ClockExchangeError('invalid clock selection bound')
    for clock_id in (client_clock_id, server_clock_id):
        if (not isinstance(clock_id, str) or not clock_id
                or len(clock_id) > 256 or clock_id != clock_id.strip()
                or not clock_id.isprintable()):
            raise ClockExchangeError('invalid clock identity')
    if not isinstance(estimates, (tuple, list)):
        raise ClockExchangeError('invalid clock estimate list')
    if not all(isinstance(item, ClockExchangeEstimate) for item in estimates):
        raise ClockExchangeError('invalid clock estimate')

    fresh = [item for item in estimates
             if item.client_clock_id == client_clock_id
             and item.server_clock_id == server_clock_id
             and 0 <= now_ns - item.client_receive_ns <= max_age_ns
             and item.uncertainty_twice_ns <= max_uncertainty_twice_ns]
    if not fresh:
        return None
    offsets = sorted(item.server_minus_client_offset_twice_ns for item in fresh)
    middle = len(offsets) // 2
    # Store the median doubled so even-sized samples keep their exact half-unit
    # median. ``statistics.median`` converts large integer inputs to float for
    # even-sized lists, which can round monotonic offsets above 2**53.
    median_offset_twice = (2 * offsets[middle] if len(offsets) % 2 else
                           offsets[middle - 1] + offsets[middle])
    consistent = [item for item in fresh
                  if abs(2 * item.server_minus_client_offset_twice_ns
                         - median_offset_twice)
                  <= 2 * max_offset_deviation_twice_ns]
    if not consistent:
        return None
    return min(consistent, key=lambda item: (
        item.uncertainty_twice_ns, -item.client_receive_ns))


def select_roster_clock_estimates(estimates, *, client_clock_ids, server_clock_id,
                                  now_ns, max_age_ns,
                                  max_uncertainty_twice_ns,
                                  max_offset_deviation_twice_ns):
    """Select one policy-bounded estimate for each member of an exact two-client roster.

    Returns a client-clock-ID keyed mapping, or ``None`` unless both roster
    members have a qualifying estimate in the same server clock domain. The
    helper does not assign clock authority, install mappings, or choose limits.
    """
    if (not isinstance(client_clock_ids, (tuple, list, set, frozenset))
            or len(client_clock_ids) != 2
            or any(not isinstance(item, str) or not item for item in client_clock_ids)
            or len(set(client_clock_ids)) != 2):
        raise ClockExchangeError('invalid two-client clock roster')
    selected = {}
    for client_clock_id in sorted(client_clock_ids):
        estimate = select_clock_estimate(
            estimates, now_ns=now_ns, max_age_ns=max_age_ns,
            max_uncertainty_twice_ns=max_uncertainty_twice_ns,
            max_offset_deviation_twice_ns=max_offset_deviation_twice_ns,
            client_clock_id=client_clock_id, server_clock_id=server_clock_id)
        if estimate is None:
            return None
        selected[client_clock_id] = estimate
    return selected


def select_roster_clock_estimates_server_time(
        estimates, *, client_clock_ids, server_clock_id, now_server_ns,
        max_age_ns, max_uncertainty_twice_ns,
        max_offset_deviation_twice_ns, allow_single=False):
    """Select estimates using their retained server-domain sample times.

    Unlike ``select_roster_clock_estimates``, freshness here is evaluated in
    the server's monotonic domain. The helper requires every selected candidate
    to retain a server timestamp from the exchange; client clock epochs are
    never compared to one another. All quality limits remain caller policy.
    """
    if (not isinstance(client_clock_ids, (tuple, list, set, frozenset))
            or len(client_clock_ids) < (1 if allow_single else 2)
            or (not allow_single and len(client_clock_ids) != 2)
            or any(not isinstance(item, str) or not item for item in client_clock_ids)
            or len(set(client_clock_ids)) != len(client_clock_ids)):
        raise ClockExchangeError('invalid clock roster')
    selected = {}
    for client_clock_id in sorted(client_clock_ids):
        estimate = select_clock_estimate_server_time(
            estimates, now_server_ns=now_server_ns, max_age_ns=max_age_ns,
            max_uncertainty_twice_ns=max_uncertainty_twice_ns,
            max_offset_deviation_twice_ns=max_offset_deviation_twice_ns,
            client_clock_id=client_clock_id, server_clock_id=server_clock_id)
        if estimate is None:
            return None
        selected[client_clock_id] = estimate
    return selected


def select_clock_estimate_server_time(
        estimates, *, now_server_ns, max_age_ns,
        max_uncertainty_twice_ns, max_offset_deviation_twice_ns,
        client_clock_id, server_clock_id):
    """Select one candidate by freshness measured in the server clock domain."""
    bounds = (now_server_ns, max_age_ns, max_uncertainty_twice_ns,
              max_offset_deviation_twice_ns)
    if any(type(value) is not int or value < 0 for value in bounds):
        raise ClockExchangeError('invalid server clock selection bound')
    for clock_id in (client_clock_id, server_clock_id):
        if (not isinstance(clock_id, str) or not clock_id
                or len(clock_id) > 256 or clock_id != clock_id.strip()
                or not clock_id.isprintable()):
            raise ClockExchangeError('invalid clock identity')
    if not isinstance(estimates, (tuple, list)):
        raise ClockExchangeError('invalid clock estimate list')
    if not all(isinstance(item, ClockExchangeEstimate) for item in estimates):
        raise ClockExchangeError('invalid clock estimate')
    fresh = [item for item in estimates
             if item.client_clock_id == client_clock_id
             and item.server_clock_id == server_clock_id
             and item.server_sample_ns is not None
             and 0 <= now_server_ns - item.server_sample_ns <= max_age_ns
             and item.uncertainty_twice_ns <= max_uncertainty_twice_ns]
    if not fresh:
        return None
    offsets = sorted(item.server_minus_client_offset_twice_ns for item in fresh)
    middle = len(offsets) // 2
    median_offset_twice = (2 * offsets[middle] if len(offsets) % 2 else
                           offsets[middle - 1] + offsets[middle])
    consistent = [item for item in fresh
                  if abs(2 * item.server_minus_client_offset_twice_ns
                         - median_offset_twice)
                  <= 2 * max_offset_deviation_twice_ns]
    if not consistent:
        return None
    return min(consistent, key=lambda item: (
        item.uncertainty_twice_ns, -item.server_sample_ns))


def candidate_local_deadline_window_ns(
        estimate, *, client_clock_id, server_clock_id, server_deadline_ns,
        now_server_ns, max_sample_age_ns, max_total_uncertainty_twice_ns,
        max_relative_drift_ppb):
    """Convert a future server deadline to a candidate local monotonic interval.

    The estimate must be selected for the exact client/server clock domains.
    Bounds are caller policy. max_relative_drift_ppb bounds relative client/server
    frequency error; its conservative horizon is measured from the sample to the
    requested deadline. This is not by itself permission to release playback.
    """
    bounds = (server_deadline_ns, now_server_ns, max_sample_age_ns,
              max_total_uncertainty_twice_ns, max_relative_drift_ppb)
    if any(type(value) is not int or value < 0 for value in bounds):
        raise ClockExchangeError('invalid local deadline conversion bound')
    for clock_id in (client_clock_id, server_clock_id):
        if (not isinstance(clock_id, str) or not clock_id
                or len(clock_id) > 256 or clock_id != clock_id.strip()
                or not clock_id.isprintable()):
            raise ClockExchangeError('invalid clock identity')
    if not isinstance(estimate, ClockExchangeEstimate):
        raise ClockExchangeError('invalid clock estimate')
    if (server_deadline_ns <= now_server_ns
            or estimate.client_clock_id != client_clock_id
            or estimate.server_clock_id != server_clock_id
            or estimate.server_sample_ns is None
            or estimate.server_sample_ns > now_server_ns
            or now_server_ns - estimate.server_sample_ns > max_sample_age_ns):
        return None
    horizon_ns = server_deadline_ns - estimate.server_sample_ns
    drift_product = horizon_ns * max_relative_drift_ppb
    drift_margin_ns = (drift_product + 999_999_999) // 1_000_000_000
    uncertainty_twice_ns = estimate.uncertainty_twice_ns + 2 * drift_margin_ns
    if uncertainty_twice_ns > max_total_uncertainty_twice_ns:
        return None
    # Offset is doubled; subtract it from the doubled server deadline. Round
    # outward so the returned integer-nanosecond interval remains conservative.
    twice_center = 2 * server_deadline_ns - estimate.server_minus_client_offset_twice_ns
    twice_earliest = twice_center - uncertainty_twice_ns
    twice_latest = twice_center + uncertainty_twice_ns
    if twice_earliest < 0 or twice_latest < 0:
        return None
    earliest = -(-twice_earliest // 2)
    latest = twice_latest // 2
    if earliest > latest or latest > (1 << 63) - 1:
        return None
    return earliest, latest