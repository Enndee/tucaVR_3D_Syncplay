"""Explicit, unsynchronized Quest debug lab with audible WASAPI output.

This is separate from the silent lab and production server. Other PC audio must
be independently disabled. There is no acoustic clock or seek synchronization.
"""
import argparse
import threading
from functools import partial

from quest_audio_lab import LoopbackLab
import quest_audio_lab_runner


class _CommittedOutput:
    """Receiver creates this before readiness; hardware starts on committed data."""
    def __init__(self, capture, endpoint, device_index, sink_factory, *, route_cancel=None,
                 route_epoch=None, output_committed=None):
        self.capture = capture
        self.endpoint, self.device_index = endpoint, device_index
        self.sink_factory = sink_factory
        self.sink = None
        self.closed = False
        self.failure_event = threading.Event()
        self.route_cancel = route_cancel
        self.route_epoch = route_epoch
        self.output_committed = output_committed

    def _check_route(self):
        if self.route_cancel is not None and self.route_cancel.is_set():
            raise RuntimeError('output route cancelled')
        if self.output_committed is not None and not self.output_committed():
            raise RuntimeError('output route not committed')

    def _write(self, data, timing=None):
        if self.closed:
            raise RuntimeError('output closed')
        self._check_route()
        new_sink = self.sink is None
        if new_sink:
            self.sink = self.sink_factory(self.endpoint, self.device_index, confirm_audible=True,
                                          failure_event=self.failure_event)
        write_packet = getattr(self.sink, 'write_packet', None)
        if self.route_epoch is not None and not callable(write_packet):
            raise RuntimeError('epoch-bound output requires a timed sink')
        if new_sink:
            self._check_route()
            self.sink.start()
        self._check_route()
        if timing is not None and callable(write_packet):
            write_packet(data, **timing)
        else:
            self.sink.write(data)
        self.capture.write(data)

    def write(self, data):
        if self.route_epoch is not None:
            raise RuntimeError('output route requires timed packets')
        self._write(data)

    def write_packet(self, data, **timing):
        if self.route_epoch is not None:
            epoch = timing.get('route_epoch')
            if type(epoch) is not int or epoch != self.route_epoch:
                raise RuntimeError('output route epoch mismatch')
            from live_51_sink import validate_packet_timing
            validate_packet_timing(epoch, *(timing.get(key) for key in
                ('generation', 'pts', 'dts', 'time_base_num', 'time_base_den')))
        self._write(data, timing)

    def drain(self):
        if self.closed:
            raise RuntimeError('output closed')
        if self.sink is not None:
            self.sink.drain()

    def drain_with_cancel(self, cancel):
        if self.closed:
            raise RuntimeError('output closed')
        if self.sink is None or cancel.is_set():
            return
        drain = getattr(self.sink, 'drain_with_cancel', None)
        if callable(drain):
            drain(cancel)
        else:
            self.drain()

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                if self.sink is not None:
                    self.sink.close()
            finally:
                self.capture.close()


class LiveLoopbackLab(LoopbackLab):
    def __init__(self, source, session, *, endpoint, device_index,
                 confirm_audible=False, sink_factory=None, **kwargs):
        if confirm_audible is not True:
            raise ValueError('explicit audible output confirmation required')
        if not endpoint or type(device_index) is not int or device_index < 0:
            raise ValueError('explicit endpoint and device index required')
        if sink_factory is None:
            from live_51_sink import LiveAc3Sink
            sink_factory = LiveAc3Sink
        super().__init__(source, session, **kwargs)
        self.receiver.drain_on_eos = True
        self.receiver.factory = lambda: _CommittedOutput(
            self.capture, endpoint, device_index, sink_factory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'All other arguments are passed to quest_audio_lab_runner.py; '
        'see its --help for required serial, media, diagnostics and stop confirmation.'))
    parser.add_argument('--endpoint', required=True, help='explicit Windows endpoint ID')
    parser.add_argument('--device-index', required=True, type=int, help='explicit WASAPI device index')
    parser.add_argument('--confirm-audible-unsynchronized-output', action='store_true')
    args, remaining = parser.parse_known_args(argv)
    if not args.confirm_audible_unsynchronized_output:
        parser.error('--confirm-audible-unsynchronized-output is required')
    if not args.endpoint or args.device_index < 0:
        parser.error('explicit endpoint and nonnegative device index required')
    factory = partial(LiveLoopbackLab, endpoint=args.endpoint, device_index=args.device_index,
                      confirm_audible=True)
    return quest_audio_lab_runner.main(remaining, lab_factory=factory)


if __name__ == '__main__':
    raise SystemExit(main())