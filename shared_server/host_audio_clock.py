"""One high-resolution monotonic timebase for scheduled live audio."""

import time


def audio_host_clock_ns():
    """Return the host clock used by live-audio tickets and PortAudio mapping.

    On this Windows CPython 3.12 runtime, ``monotonic_ns`` uses the coarse
    GetTickCount64 clock while ``perf_counter_ns`` uses QueryPerformanceCounter.
    Keep every absolute host timestamp that participates in live PCM scheduling
    on this shared high-resolution domain. Relative timeout waits may continue
    to use ``time.monotonic``.
    """
    return time.perf_counter_ns()


__all__ = ['audio_host_clock_ns']
