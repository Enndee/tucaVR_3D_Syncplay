"""Endpoint-free lifecycle tests for the scheduled PortAudio owner."""

import unittest
from types import SimpleNamespace
import time

from audio_timing import ScheduledPcmBlock
from portaudio_clock_bridge import (
    PortAudioClockPolicy,
    PortAudioMonotonicClockBridge,
)
from portaudio_scheduled_output import (
    PortAudioScheduledOutput,
    PortAudioScheduledOutputFactory,
)
from scheduled_pcm_output import BYTES_PER_FRAME, ScheduledPcmOutputBuffer
from timestamped_decode_session import DecoderGeneration


class _FakeStream:
    def __init__(self, **settings):
        self.settings = settings
        self._time = 10.02
        self.time_source = None
        self.started = False
        self.aborted = False
        self.closed = False

    @property
    def time(self):
        return self.time_source() if self.time_source is not None else self._time

    @time.setter
    def time(self, value):
        self._time = value

    def start(self):
        self.started = True

    def abort(self, *, ignore_errors):
        self.aborted = True

    def close(self, *, ignore_errors):
        self.closed = True


class _FakeSoundDevice:
    class CallbackAbort(Exception):
        pass

    class CallbackStop(Exception):
        pass

    def __init__(self):
        self.streams = []
        self.checked_settings = []
        self.live_stream_clock = False

    def query_devices(self, index):
        return {'hostapi': 3, 'max_output_channels': 8, 'index': index}

    def query_hostapis(self, index):
        return {'name': 'Windows WASAPI', 'index': index}

    @staticmethod
    def WasapiSettings(**options):
        return options

    def check_output_settings(self, **settings):
        self.checked_settings.append(settings)

    def RawOutputStream(self, **settings):
        stream = _FakeStream(**settings)
        if self.live_stream_clock:
            stream.time_source = lambda: time.monotonic() - 100.0
        self.streams.append(stream)
        return stream


class PortAudioScheduledOutputTests(unittest.TestCase):
    def setUp(self):
        self.sd = _FakeSoundDevice()
        self.now_ns = 10_030_000_000
        policy = PortAudioClockPolicy(
            sample_window=4,
            minimum_samples=2,
            minimum_span_ns=10_000_000,
            maximum_sample_age_ns=1_000_000_000,
            maximum_uncertainty_ns=1_000_000,
            maximum_relative_drift_ppb=1_000,
            maximum_future_projection_ns=50_000_000,
        )
        self.bridge = PortAudioMonotonicClockBridge(policy)
        self.assertFalse(self.bridge.observe(
            10.0, 10_000_000_000, 10_000_000_100))
        self.assertTrue(self.bridge.observe(
            10.02, 10_020_000_000, 10_020_000_100))
        self.mapping = self.bridge.map_dac_time(10.03, self.now_ns)
        self.assertIsNotNone(self.mapping)
        self.output = PortAudioScheduledOutput(
            endpoint_id='endpoint-A',
            device_index=7,
            pcm_buffer=ScheduledPcmOutputBuffer(
                max_lateness_ns=5_000_000,
                max_blocks=4,
                max_bytes=4096,
            ),
            clock_bridge=self.bridge,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
            monotonic_ns=lambda: self.now_ns,
        )

    def _activate_with_fake_stream(self):
        stream = _FakeStream()
        self.output.stream = stream
        self.output._start_claimed = True
        self.output._stream_started = True
        return stream

    def _block(self, payload=None):
        identity = DecoderGeneration(route_epoch=4, generation=9)
        pcm = payload or bytes(range(96))
        return ScheduledPcmBlock(
            identity=identity,
            sample_offset=0,
            sample_count=4,
            pcm_f32le=pcm,
            deadline_ns=self.mapping.monotonic_ns,
        )

    def _callback(self, output=None, *, status=None):
        output = output or self.output
        data = bytearray(b'\xA5' * 96)
        output._callback(
            data, 4, {'outputBufferDacTime': 10.03}, status)
        return data

    def test_construction_does_not_open_or_import_a_device(self):
        self.assertEqual(self.sd.streams, [])
        self.assertEqual(self.sd.checked_settings, [])
        self.assertFalse(self.output.start_requested)

    def test_generation_factory_accepts_bounded_queue_without_opening_output(self):
        factory = PortAudioScheduledOutputFactory(
            endpoint_id='endpoint-A',
            device_index=7,
            clock_policy=self.bridge.policy,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            max_lateness_ns=5_000_000,
            max_blocks=4,
            max_bytes=4096,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
            monotonic_ns=lambda: self.now_ns,
        )
        self.assertIsNone(factory.status_snapshot())
        self.assertEqual(self.sd.streams, [])

    def test_generation_output_waits_for_fake_bracketed_clock_qualification(self):
        self.sd.live_stream_clock = True
        identity = DecoderGeneration(route_epoch=4, generation=9)
        admission = SimpleNamespace(
            session=SimpleNamespace(identity=identity),
            ticket=SimpleNamespace(binding=SimpleNamespace(route_epoch=4)),
        )

        class Route:
            def _ticketed_pcm_failed(self, _epoch, _reason):
                raise AssertionError('unexpected fake output failure')

        factory = PortAudioScheduledOutputFactory(
            endpoint_id='endpoint-A',
            device_index=7,
            clock_policy=PortAudioClockPolicy(
                sample_window=8,
                minimum_samples=2,
                minimum_span_ns=1_000_000,
                maximum_sample_age_ns=1_000_000_000,
                maximum_uncertainty_ns=100_000_000,
                maximum_relative_drift_ppb=500_000_000,
                maximum_future_projection_ns=100_000_000,
            ),
            endpoint_check_interval_seconds=0.01,
            blocksize_frames=4,
            max_lateness_ns=5_000_000,
            max_blocks=4,
            max_bytes=4096,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
        )
        ready = False
        try:
            ready = factory.output_ready(Route(), admission, None)
            deadline = time.monotonic() + 1.0
            while not ready and time.monotonic() < deadline:
                time.sleep(0.005)
                ready = factory.output_ready(Route(), admission, None)
            self.assertTrue(ready, factory.status_snapshot(identity))
            status = factory.status_snapshot(identity)
            self.assertTrue(status.clock_ready)
            self.assertTrue(status.stream_started)
            self.assertEqual(len(self.sd.streams), 1)
        finally:
            factory.close_output(admission)
        self.assertTrue(factory.status_snapshot(identity).closed)

    def test_factory_close_discards_pending_pcm_when_route_tears_down(self):
        identity = DecoderGeneration(route_epoch=4, generation=9)
        admission = SimpleNamespace(
            session=SimpleNamespace(identity=identity),
            ticket=SimpleNamespace(binding=SimpleNamespace(route_epoch=4)),
        )

        class Route:
            def _ticketed_pcm_failed(self, _epoch, _reason):
                raise AssertionError('unexpected fake output failure')

        factory = PortAudioScheduledOutputFactory(
            endpoint_id='endpoint-A',
            device_index=7,
            clock_policy=self.bridge.policy,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            max_lateness_ns=5_000_000,
            max_blocks=4,
            max_bytes=4096,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
            monotonic_ns=lambda: self.now_ns,
        )
        output = factory._get(
            identity, route=Route(), admission=admission, create=True)
        stream = _FakeStream()
        output.stream = stream
        output._start_claimed = True
        output._stream_started = True
        self.assertTrue(factory.submit(self._block(), lambda: True))
        self.assertEqual(output.pcm_buffer.status_snapshot().pending_bytes, 96)

        self.assertTrue(factory.close_output(admission))

        status = factory.status_snapshot(identity)
        self.assertTrue(status.closed)
        self.assertTrue(status.pcm.cancelled)
        self.assertEqual(status.pcm.pending_blocks, 0)
        self.assertEqual(status.pcm.pending_bytes, 0)
        self.assertEqual(status.failure_reason, 'scheduled_output_cancelled')
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_factory_close_preserves_completed_backend_drain(self):
        identity = DecoderGeneration(route_epoch=4, generation=10)
        admission = SimpleNamespace(
            session=SimpleNamespace(identity=identity),
            ticket=SimpleNamespace(binding=SimpleNamespace(route_epoch=4)),
        )

        class Route:
            def _ticketed_pcm_failed(self, _epoch, _reason):
                raise AssertionError('unexpected fake output failure')

        factory = PortAudioScheduledOutputFactory(
            endpoint_id='endpoint-A',
            device_index=7,
            clock_policy=self.bridge.policy,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            max_lateness_ns=5_000_000,
            max_blocks=4,
            max_bytes=4096,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
            monotonic_ns=lambda: self.now_ns,
        )
        output = factory._get(
            identity, route=Route(), admission=admission, create=True)
        output.clock_bridge = self.bridge
        stream = _FakeStream()
        output.stream = stream
        output._start_claimed = True
        output._stream_started = True
        block = ScheduledPcmBlock(
            identity=identity,
            sample_offset=0,
            sample_count=4,
            pcm_f32le=bytes(range(96)),
            deadline_ns=self.mapping.monotonic_ns,
        )
        self.assertTrue(factory.submit(block, lambda: True))
        self.assertTrue(output.pcm_buffer.begin_drain())
        rendered = bytearray(96)
        with self.assertRaises(self.sd.CallbackStop):
            output._callback(
                rendered, 4, {'outputBufferDacTime': 10.03}, None)
        self.assertEqual(rendered, block.pcm_f32le)
        output._finished_callback()

        self.assertTrue(factory.drain_output(admission, None, 0.1))
        self.assertTrue(factory.close_output(admission))

        status = factory.status_snapshot(identity)
        self.assertTrue(status.closed)
        self.assertTrue(status.backend_drain_completed)
        self.assertFalse(status.pcm.cancelled)
        self.assertEqual(status.pcm.pending_blocks, 0)
        self.assertEqual(status.pcm.pending_bytes, 0)
        self.assertIsNone(status.failure_reason)
        self.assertFalse(stream.aborted)
        self.assertTrue(stream.closed)

    def test_pcm_queue_capacity_bounds_include_one_complete_six_channel_frame(self):
        minimum = ScheduledPcmOutputBuffer(
            max_lateness_ns=0, max_bytes=BYTES_PER_FRAME)
        self.assertEqual(minimum.max_bytes, BYTES_PER_FRAME)
        for invalid_capacity in (BYTES_PER_FRAME - 1, 64 * 1024 * 1024 + 1):
            with self.subTest(max_bytes=invalid_capacity):
                with self.assertRaisesRegex(ValueError, 'byte capacity'):
                    ScheduledPcmOutputBuffer(
                        max_lateness_ns=0, max_bytes=invalid_capacity)

    def test_start_uses_only_the_explicit_six_channel_wasapi_device(self):
        started = self.output.start()
        self.assertIs(started, self.output)
        self.assertEqual(len(self.sd.streams), 1)
        stream = self.sd.streams[0]
        self.assertTrue(stream.started)
        self.assertEqual(stream.settings['device'], 7)
        self.assertEqual(stream.settings['samplerate'], 48_000)
        self.assertEqual(stream.settings['channels'], 6)
        self.assertEqual(stream.settings['dtype'], 'float32')
        self.assertEqual(stream.settings['blocksize'], 4)
        self.assertEqual(stream.settings['extra_settings'], {
            'exclusive': False, 'auto_convert': True,
        })
        self.assertEqual(self.sd.checked_settings[0]['channels'], 6)
        self.output.close()
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_endpoint_replacement_before_start_closes_without_starting(self):
        identities = iter(('endpoint-A', 'endpoint-A', 'endpoint-B'))
        output = PortAudioScheduledOutput(
            endpoint_id='endpoint-A',
            device_index=7,
            pcm_buffer=ScheduledPcmOutputBuffer(max_lateness_ns=0),
            clock_bridge=self.bridge,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: next(identities),
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
            monotonic_ns=lambda: self.now_ns,
        )
        with self.assertRaisesRegex(RuntimeError, 'endpoint changed before stream start'):
            output.start()
        self.assertEqual(len(self.sd.streams), 1)
        self.assertFalse(self.sd.streams[0].started)
        self.assertTrue(self.sd.streams[0].closed)
        self.assertIsNone(output.stream)

    def test_start_resolves_fresh_index_from_stable_endpoint_id(self):
        output = PortAudioScheduledOutput(
            endpoint_id='endpoint-A',
            device_index=25,
            pcm_buffer=ScheduledPcmOutputBuffer(max_lateness_ns=0),
            clock_bridge=self.bridge,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            sounddevice_module=self.sd,
            endpoint_identity=lambda _sd, _index: 'endpoint-A',
            endpoint_index_resolver=lambda _sd, endpoint_id: (
                19 if endpoint_id == 'endpoint-A' else None),
            monotonic_ns=lambda: self.now_ns,
        )
        output.start()
        try:
            self.assertEqual(self.sd.streams[0].settings['device'], 19)
            self.assertEqual(output.device_index, 25)  # saved value is only a hint
            self.assertEqual(output.active_device_index, 19)
        finally:
            output.close()

    def test_callback_keeps_pcm_gated_until_exact_route_guard_allows_it(self):
        stream = self._activate_with_fake_stream()
        route_live = [True]
        guard = lambda: route_live[0]
        block = self._block()
        self.assertTrue(self.output.submit(block, guard))

        route_live[0] = False
        self.assertEqual(self._callback(), bytes(96))
        self.assertEqual(self.output.pcm_buffer.status_snapshot().pending_blocks, 1)

        route_live[0] = True
        self.assertEqual(self._callback(), block.pcm_f32le)
        status = self.output.status_snapshot()
        self.assertEqual(status.pcm.callback_filled_sample_frames, 4)
        self.assertEqual(status.pcm.pending_bytes, 0)
        self.output.cancel()
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_mid_callback_route_revocation_silences_copied_samples(self):
        stream = self._activate_with_fake_stream()
        guard_phase = ['submit']
        render_checks = [0]

        def guard():
            if guard_phase[0] == 'submit':
                return True
            render_checks[0] += 1
            return render_checks[0] == 1

        self.assertTrue(self.output.submit(self._block(), guard))
        guard_phase[0] = 'render'
        data = bytearray(b'\xA5' * 96)
        self.output._callback(
            data, 4, {'outputBufferDacTime': 10.03}, None)

        self.assertEqual(render_checks[0], 2)
        self.assertEqual(data, bytes(96))
        status = self.output.status_snapshot()
        self.assertEqual(status.pcm.submitted_sample_frames, 4)
        self.assertEqual(status.pcm.callback_filled_sample_frames, 0)
        self.assertEqual(status.pcm.pending_bytes, 0)
        self.output.cancel()
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_device_underflow_silences_and_aborts_the_generation(self):
        stream = self._activate_with_fake_stream()

        class Underflow:
            output_underflow = True

        data = bytearray(b'\xA5' * 96)
        with self.assertRaises(self.sd.CallbackAbort):
            self.output._callback(
                data, 4, {'outputBufferDacTime': 10.03}, Underflow())
        self.assertEqual(data, bytes(96))
        self.assertEqual(self.output.failure_reason, 'portaudio_output_underflow')
        self.output.close()
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_cancel_discards_queued_pcm_and_aborts_the_stream(self):
        stream = self._activate_with_fake_stream()
        self.assertTrue(self.output.submit(self._block(), lambda: True))

        self.assertTrue(self.output.cancel())

        status = self.output.status_snapshot()
        self.assertTrue(status.closed)
        self.assertTrue(status.pcm.cancelled)
        self.assertEqual(status.pcm.pending_blocks, 0)
        self.assertEqual(status.pcm.pending_bytes, 0)
        self.assertEqual(status.failure_reason, 'scheduled_output_cancelled')
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_backend_finished_callback_completes_drain_without_abort(self):
        stream = self._activate_with_fake_stream()
        self.assertTrue(self.output.submit(self._block(), lambda: True))
        self.assertTrue(self.output.pcm_buffer.begin_drain())
        data = bytearray(96)
        with self.assertRaises(self.sd.CallbackStop):
            self.output._callback(
                data, 4, {'outputBufferDacTime': 10.03}, None)
        self.assertEqual(data, self._block().pcm_f32le)
        self.output._finished_callback()

        self.assertTrue(self.output.drain(0.1))
        status = self.output.status_snapshot()
        self.assertTrue(status.closed)
        self.assertTrue(status.backend_drain_completed)
        self.assertFalse(stream.aborted)
        self.assertTrue(stream.closed)

    def test_small_wasapi_dac_backward_jitter_clamps_and_large_regression_faults(self):
        buf = ScheduledPcmOutputBuffer(max_lateness_ns=15_000_000)
        out = bytearray(4 * BYTES_PER_FRAME)
        silence = bytes(4 * BYTES_PER_FRAME)
        # First callback establishes monotonic DAC baseline.
        self.assertEqual(
            buf.render(out, 4, 1_000_000_000, lambda: True, silence_buffer=silence),
            'silent')
        # Small 250 us backward jitter (matches observed DENON-AVR WASAPI noise) clamps cleanly.
        self.assertEqual(
            buf.render(out, 4, 999_750_000, lambda: True, silence_buffer=silence),
            'silent')
        self.assertEqual(buf.dac_jitter_clamped_count, 1)
        self.assertIsNone(buf.failure_reason)
        # Genuine 5 ms backward regression still fails closed.
        self.assertEqual(
            buf.render(out, 4, 995_000_000, lambda: True, silence_buffer=silence),
            'fault')
        self.assertEqual(buf.failure_reason, 'device_clock_regressed')


if __name__ == '__main__':
    unittest.main()
