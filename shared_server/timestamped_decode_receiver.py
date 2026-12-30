"""Test-only bridge from a committed staged receiver to a decode session.

This bridge does not create a decoder, endpoint, or production route. It adapts
validated receiver callbacks to the injected generation-owned session so tests
can prove that only an explicit TQA2 END signals decoder input EOF.
"""

import math
import threading
import time

from timestamped_decode_session import (
    DecodeSessionState,
    DecoderGeneration,
    TimedAc3Packet,
)


class TimestampedDecodeReceiverSink:
    """Adapt timed receiver writes and clean END to one exact decode session."""

    def __init__(self, session, *, route_epoch, generation, test_only=False,
                 close_timeout=5.0):
        if test_only is not True:
            raise ValueError('timestamped receiver bridge is test-only')
        if (type(route_epoch) is not int or route_epoch <= 0 or
                type(generation) is not int or generation <= 0):
            raise ValueError('invalid receiver route/generation identity')
        identity = DecoderGeneration(route_epoch, generation)
        if session.identity != identity:
            raise ValueError('decode session identity does not match receiver route')
        if (type(close_timeout) not in (int, float) or
                not math.isfinite(close_timeout) or close_timeout <= 0):
            raise ValueError('invalid decoder close timeout')
        if session.state is not DecodeSessionState.CREATED:
            raise ValueError('decode session must be fresh')
        self.session = session
        self.route_epoch = route_epoch
        self.generation = generation
        self.test_only = True
        self.close_timeout = float(close_timeout)
        self._closed = False
        self._clean_completion = False
        self.cancel_observed = threading.Event()
        session.start()

    def write(self, data):
        raise RuntimeError('timestamped decoder requires receiver packet metadata')

    def write_packet(self, data, *, route_epoch, generation, pts, dts,
                     time_base_num, time_base_den):
        if (type(route_epoch) is not int or type(generation) is not int or
                route_epoch != self.route_epoch or generation != self.generation):
            raise ValueError('packet belongs to a different receiver route/generation')
        self.session.admit(TimedAc3Packet(
            data=data,
            identity=self.session.identity,
            pts=pts,
            dts=dts,
            time_base_num=time_base_num,
            time_base_den=time_base_den,
        ))

    def stage_packet(self, data, *, route_epoch, generation, pts, dts,
                     time_base_num, time_base_den):
        """Feed test-only pre-commit decode without authorizing PCM output."""
        self.write_packet(
            data,
            route_epoch=route_epoch,
            generation=generation,
            pts=pts,
            dts=dts,
            time_base_num=time_base_num,
            time_base_den=time_base_den,
        )

    def drain_with_cancel(self, cancel):
        """Treat only the receiver's explicit empty END as a clean input fence."""
        if not isinstance(cancel, threading.Event):
            raise ValueError('receiver cancellation event is required')
        if cancel.is_set():
            self.session.cancel()
            self._join_cancelled()
            return

        try:
            self.session.finish_input()
        except RuntimeError:
            if not cancel.is_set():
                raise
            self.session.cancel()
            self._join_cancelled()
            return

        deadline = time.monotonic() + self.close_timeout
        while True:
            if cancel.is_set():
                self.session.cancel()
                self.cancel_observed.set()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.session.join(0)
                raise TimeoutError('timestamped decoder did not finish before END deadline')
            if self.session.wait_worker_done(min(0.05, remaining)):
                break

        if cancel.is_set():
            self.session.cancel()
            return
        if self.session.state is not DecodeSessionState.COMPLETED:
            raise RuntimeError('timestamped decoder did not complete cleanly')
        self._clean_completion = True

    def _join_cancelled(self):
        if not self.session.join(self.close_timeout):
            raise TimeoutError('cancelled timestamped decoder did not stop')

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._clean_completion:
            return
        self.session.cancel()
        self._join_cancelled()


__all__ = ['TimestampedDecodeReceiverSink']
