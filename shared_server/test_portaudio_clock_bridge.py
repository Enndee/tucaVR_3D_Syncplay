"""Endpoint-free qualification and safe-diagnostic tests for PortAudio time."""

import threading
import unittest
from unittest.mock import patch

from portaudio_clock_bridge import (
    PortAudioClockPolicy,
    PortAudioMonotonicClockBridge,
)
from portaudio_scheduled_output import PortAudioScheduledOutput
from scheduled_pcm_output import ScheduledPcmOutputBuffer


class PortAudioClockBridgeTests(unittest.TestCase):
    def setUp(self):
        self.policy = PortAudioClockPolicy(
            sample_window=4,
            minimum_samples=2,
            minimum_span_ns=100_000_000,
            maximum_sample_age_ns=1_000_000_000,
            maximum_uncertainty_ns=20_000_000,
            maximum_relative_drift_ppb=100_000,
            maximum_future_projection_ns=100_000_000,
        )

    def test_qualified_property_uses_shared_audio_host_clock(self):
        bridge = PortAudioMonotonicClockBridge(self.policy)
        bridge.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge.observe(10.1, 10_100_000_000, 10_100_000_100)

        with patch('portaudio_clock_bridge.audio_host_clock_ns',
                   return_value=10_100_000_200) as clock:
            self.assertTrue(bridge.qualified)
        clock.assert_called_once_with()

    def test_drift_rejection_retains_only_bounded_numeric_evidence(self):
        bridge = PortAudioMonotonicClockBridge(self.policy)

        self.assertFalse(bridge.observe(
            10.0, 10_000_000_000, 10_000_000_100))
        self.assertFalse(bridge.observe(
            10.1, 10_100_100_000, 10_100_100_100))

        evidence = bridge.failure_evidence
        self.assertEqual(bridge.failure_reason, 'portaudio_clock_drift_limit')
        self.assertEqual(evidence.reason, bridge.failure_reason)
        self.assertEqual(evidence.sample_count, 2)
        self.assertEqual(evidence.interval_ns, 100_000_000)
        self.assertGreater(evidence.gap_ns, evidence.allowed_drift_ns)
        self.assertEqual(evidence.allowed_drift_ns, 10_000)
        self.assertEqual(evidence.maximum_relative_drift_ppb, 100_000)
        self.assertGreaterEqual(evidence.previous_bracket_width_ns, 0)
        self.assertGreaterEqual(evidence.current_bracket_width_ns, 0)
        self.assertEqual(
            set(evidence.__dataclass_fields__),
            {
                'reason', 'sample_count', 'interval_ns', 'gap_ns',
                'allowed_drift_ns', 'maximum_relative_drift_ppb',
                'previous_bracket_width_ns', 'current_bracket_width_ns',
            })

    def test_future_dac_projection_rejection_retains_numeric_bounds(self):
        bridge = PortAudioMonotonicClockBridge(self.policy)
        bridge.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge.observe(10.1, 10_100_000_000, 10_100_000_100)

        self.assertIsNone(bridge.map_dac_time(10.201, 10_100_000_200))
        evidence = bridge.failure_evidence
        self.assertEqual(bridge.failure_reason, 'portaudio_dac_projection_limit')
        self.assertEqual(evidence.reason, bridge.failure_reason)
        self.assertEqual(evidence.sample_count, 2)
        self.assertEqual(evidence.last_stream_ns, 10_100_000_000)
        self.assertEqual(evidence.stream_dac_ns, 10_201_000_000)
        self.assertEqual(evidence.projection_ns, 101_000_000)
        self.assertEqual(evidence.maximum_future_projection_ns, 100_000_000)
        self.assertEqual(evidence.maximum_sample_age_ns, 1_000_000_000)
        self.assertEqual(
            set(evidence.__dataclass_fields__),
            {
                'reason', 'sample_count', 'stream_dac_ns', 'last_stream_ns',
                'projection_ns', 'maximum_future_projection_ns',
                'maximum_sample_age_ns',
            })

    def test_future_dac_projection_diagnostic_logs_numeric_bounds_only(self):
        bridge = PortAudioMonotonicClockBridge(self.policy)
        bridge.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge.observe(10.1, 10_100_000_000, 10_100_000_100)
        bridge.map_dac_time(10.201, 10_100_000_200)
        output = PortAudioScheduledOutput(
            endpoint_id='private-endpoint-id',
            device_index=12,
            pcm_buffer=ScheduledPcmOutputBuffer(
                max_lateness_ns=5_000_000,
                max_blocks=2,
                max_bytes=4096,
            ),
            clock_bridge=bridge,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            sounddevice_module=object(),
            endpoint_identity=lambda _sd, _index: 'private-endpoint-id',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 12,
        )

        with self.assertLogs('portaudio_scheduled_output', level='WARNING') as logs:
            output._log_clock_failure_evidence(bridge.failure_reason)

        message = logs.output[0]
        self.assertIn('projection_ns=101000000', message)
        self.assertIn('maximum_future_projection_ns=100000000', message)
        self.assertNotIn('private-endpoint-id', message)

    def test_endpoint_monitor_logs_numeric_clock_rejection_without_endpoint_data(self):
        bridge = PortAudioMonotonicClockBridge(self.policy)
        monotonic_values = iter((
            10_000_000_000, 10_000_000_100,
            10_100_100_000, 10_100_100_100,
        ))

        class FakeStream:
            def __init__(self):
                self.times = iter((10.0, 10.1))
                self.aborted = False
                self.closed = False

            @property
            def time(self):
                return next(self.times)

            def abort(self, *, ignore_errors):
                self.aborted = True

            def close(self, *, ignore_errors):
                self.closed = True

        output = PortAudioScheduledOutput(
            endpoint_id='private-endpoint-id',
            device_index=12,
            pcm_buffer=ScheduledPcmOutputBuffer(
                max_lateness_ns=5_000_000,
                max_blocks=2,
                max_bytes=4096,
            ),
            clock_bridge=bridge,
            endpoint_check_interval_seconds=0.1,
            blocksize_frames=4,
            sounddevice_module=object(),
            endpoint_identity=lambda _sd, _index: 'private-endpoint-id',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 12,
            monotonic_ns=lambda: next(monotonic_values),
        )
        stream = FakeStream()
        output.stream = stream
        output.active_device_index = 12
        output._stream_started = True
        monitor = threading.Thread(target=output._watch_endpoint)
        output._monitor_thread = monitor

        with self.assertLogs('portaudio_scheduled_output', level='WARNING') as logs:
            monitor.start()
            monitor.join(timeout=2.0)

        self.assertFalse(monitor.is_alive())
        self.assertEqual(bridge.failure_reason, 'portaudio_clock_drift_limit')
        self.assertEqual(output.failure_reason, 'portaudio_clock_drift_limit')
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)
        message = logs.output[0]
        self.assertIn('gap_ns=', message)
        self.assertIn('allowed_drift_ns=', message)
        self.assertIn('interval_ns=', message)
        self.assertNotIn('private-endpoint-id', message)

    def test_exact_projection_boundaries_and_both_directions(self):
        # Exact +100 ms future boundary succeeds.
        bridge_pos_ok = PortAudioMonotonicClockBridge(self.policy)
        bridge_pos_ok.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_pos_ok.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNotNone(bridge_pos_ok.map_dac_time(
            10.2, 10_100_000_200, callback_current_time=10.18))
        summary = bridge_pos_ok.summary()
        self.assertEqual(summary['ok_count'], 1)
        self.assertEqual(summary['projection_stats']['max_ns'], 100_000_000)
        self.assertEqual(summary['dac_lead_stats']['min_ns'], 20_000_000)

        # +100 ms + 1 ms fails closed as future projection error.
        bridge_pos_fail = PortAudioMonotonicClockBridge(self.policy)
        bridge_pos_fail.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_pos_fail.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNone(bridge_pos_fail.map_dac_time(10.201, 10_100_000_200))
        self.assertEqual(bridge_pos_fail.failure_reason, 'portaudio_dac_projection_limit')
        self.assertGreater(bridge_pos_fail.failure_evidence.projection_ns, 0)
        self.assertEqual(bridge_pos_fail.summary()['first_failure']['outcome'], 'projection_limit')

        # Exact -1.0 s past boundary succeeds; -1.001 s fails closed as past projection error.
        bridge_neg_ok = PortAudioMonotonicClockBridge(self.policy)
        bridge_neg_ok.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_neg_ok.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNotNone(bridge_neg_ok.map_dac_time(9.1, 10_100_000_200))

        bridge_neg_fail = PortAudioMonotonicClockBridge(self.policy)
        bridge_neg_fail.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_neg_fail.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNone(bridge_neg_fail.map_dac_time(9.099, 10_100_000_200))
        self.assertEqual(bridge_neg_fail.failure_reason, 'portaudio_dac_projection_limit')
        self.assertEqual(bridge_neg_fail.failure_evidence.projection_ns, -1_001_000_000)

        # Candidate +1.0 s ceiling accepts +500 ms and rejects +1.001 s.
        policy_1s = PortAudioClockPolicy(
            sample_window=4, minimum_samples=2, minimum_span_ns=100_000_000,
            maximum_sample_age_ns=1_000_000_000, maximum_uncertainty_ns=20_000_000,
            maximum_relative_drift_ppb=100_000, maximum_future_projection_ns=1_000_000_000,
        )
        bridge_1s = PortAudioMonotonicClockBridge(policy_1s)
        bridge_1s.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_1s.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNotNone(bridge_1s.map_dac_time(10.6, 10_100_000_200))
        self.assertIsNone(bridge_1s.map_dac_time(11.101, 10_100_000_200))
        self.assertEqual(bridge_1s.failure_evidence.projection_ns, 1_001_000_000)

    def test_stale_sample_and_clock_regression_fail_closed(self):
        bridge_stale = PortAudioMonotonicClockBridge(self.policy)
        bridge_stale.observe(10.0, 10_000_000_000, 10_000_000_100)
        bridge_stale.observe(10.1, 10_100_000_000, 10_100_000_100)
        self.assertIsNone(bridge_stale.map_dac_time(10.12, 11_100_000_101))
        self.assertEqual(bridge_stale.failure_reason, 'portaudio_clock_sample_stale')
        self.assertEqual(bridge_stale.summary()['first_failure']['outcome'], 'stale')

        bridge_reg = PortAudioMonotonicClockBridge(self.policy)
        bridge_reg.observe(10.0, 10_000_000_000, 10_000_000_100)
        self.assertFalse(bridge_reg.observe(9.99, 10_050_000_000, 10_050_000_100))
        self.assertEqual(bridge_reg.failure_reason, 'portaudio_clock_regressed')


if __name__ == '__main__':
    unittest.main()
