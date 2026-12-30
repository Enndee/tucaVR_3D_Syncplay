"""Four-timestamp clock estimation using integer nanoseconds.

Local timestamps t1/t4 share one monotonic epoch, server timestamps t2/t3
another. Neither epoch is UTC. Offset means server minus local at the same
instant. Calculations assume equal clock rates and an unchanged offset during
the exchange; timestamp capture errors are not included in the bounds.
"""

from dataclasses import dataclass
from statistics import median
from typing import Iterable, Optional


@dataclass(frozen=True)
class PathBounds:
    """Assumed inclusive one-way transit bounds, in ns; None means unbounded."""

    minimum_ns: int = 0
    maximum_ns: Optional[int] = None

    def __post_init__(self):
        if type(self.minimum_ns) is not int or self.minimum_ns < 0:
            raise ValueError("minimum path delay must be a nonnegative integer")
        if self.maximum_ns is not None and (
            type(self.maximum_ns) is not int or self.maximum_ns < self.minimum_ns
        ):
            raise ValueError("maximum path delay must be an integer >= minimum")


@dataclass(frozen=True)
class Exchange:
    """Local send, server receive/send, local receive; integer nanoseconds."""

    t1: int
    t2: int
    t3: int
    t4: int


@dataclass(frozen=True)
class Estimate:
    exchange: Exchange
    delay_ns: int
    # Twice the offset retains half-nanosecond results without float rounding.
    offset_twice_ns: int
    lower_ns: int
    upper_ns: int

    @property
    def offset_ns(self) -> float:
        return self.offset_twice_ns / 2

    @property
    def uncertainty_ns(self) -> float:
        """Worst distance from the NTP midpoint to the conditional interval."""
        return max(abs(self.offset_twice_ns - 2 * self.lower_ns),
                   abs(2 * self.upper_ns - self.offset_twice_ns)) / 2


def estimate(exchange: Exchange, forward: PathBounds = PathBounds(),
             reverse: PathBounds = PathBounds()) -> Estimate:
    """Estimate server-minus-local offset and its model-conditional interval.

    delay = (t4-t1)-(t3-t2); midpoint offset = ((t2-t1)+(t3-t4))/2.
    Bounds are obtained by intersecting the offset intervals implied by each
    direction's path-delay assumptions. They are not measurement guarantees.
    """
    t1, t2, t3, t4 = exchange.t1, exchange.t2, exchange.t3, exchange.t4
    if any(type(t) is not int for t in (t1, t2, t3, t4)):
        raise ValueError("timestamps must be integer nanoseconds")
    if t4 < t1 or t3 < t2:
        raise ValueError("timestamps are out of order within a clock domain")
    delay = (t4 - t1) - (t3 - t2)
    if delay < 0:
        raise ValueError("negative network delay is inconsistent with the model")
    outbound, inbound = t2 - t1, t3 - t4
    lower = inbound + reverse.minimum_ns
    upper = outbound - forward.minimum_ns
    if forward.maximum_ns is not None:
        lower = max(lower, outbound - forward.maximum_ns)
    if reverse.maximum_ns is not None:
        upper = min(upper, inbound + reverse.maximum_ns)
    if lower > upper:
        raise ValueError("path delay assumptions are inconsistent with exchange")
    return Estimate(exchange, delay, outbound + inbound, lower, upper)


@dataclass(frozen=True)
class Report:
    count: int
    selected: Estimate
    median_delay_ns: float
    median_absolute_deviation_ns: float


def report(exchanges: Iterable[Exchange], forward: PathBounds = PathBounds(),
           reverse: PathBounds = PathBounds()) -> Report:
    """Select minimum-delay sample; report median and MAD of all delays.

    No automatic outlier deletion, interval intersection across exchanges, or
    drift correction is performed. Invalid samples reject the entire report.
    """
    samples = [estimate(x, forward, reverse) for x in exchanges]
    if not samples:
        raise ValueError("at least one exchange is required")
    delays = [x.delay_ns for x in samples]
    middle = median(delays)
    return Report(len(samples), min(samples, key=lambda x: x.delay_ns), middle,
                  median(abs(x - middle) for x in delays))