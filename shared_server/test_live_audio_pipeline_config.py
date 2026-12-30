"""Endpoint-free tests for the GUI's strict scheduled-audio policy loader."""

import json
import inspect
from pathlib import Path
import tempfile
import unittest

from live_audio_pipeline_config import load_ticketed_live_audio_pipeline
from portaudio_scheduled_output import PortAudioScheduledOutputFactory
from host_audio_clock import audio_host_clock_ns


def _config():
    # Deliberately synthetic test values; this is not a selectable runtime profile.
    return {
        'live_start_clock_policy': {
            'max_sample_age_ns': 1_000_000_000,
            'max_uncertainty_twice_ns': 1_000_000,
            'max_offset_deviation_twice_ns': 1_000_000,
            'max_total_uncertainty_twice_ns': 2_000_000,
            'max_relative_drift_ppb': 1_000,
            'max_pair_skew_ns': 1_000_000,
            'minimum_lead_ns': 20_000_000,
        },
        'live_start_pipeline_policy': {
            'minimum_queued_samples': 1_536,
            'maximum_evidence_age_ns': 1_000_000_000,
        },
        'portaudio_clock_policy': {
            'sample_window': 4,
            'minimum_samples': 2,
            'minimum_span_ns': 10_000_000,
            'maximum_sample_age_ns': 1_000_000_000,
            'maximum_uncertainty_ns': 1_000_000,
            'maximum_relative_drift_ppb': 1_000,
            'maximum_future_projection_ns': 50_000_000,
        },
        'output': {
            'endpoint_check_interval_seconds': 0.1,
            'blocksize_frames': 256,
            'max_blocks': 16,
            'max_bytes': 65_536,
        },
        'pipeline': {
            'presentation_lead_ns': 50_000_000,
            'arming_window_ns': 10_000_000,
            'startup_timeout_seconds': 5.0,
            'drain_timeout_seconds': 5.0,
            'submit_ahead_ns': 100_000_000,
            'queue_owner_poll_seconds': 0.001,
            'max_lateness_ns': 5_000_000,
            'pcm_capacity': 16,
            'pcm_byte_capacity': 1_048_576,
            'max_decoder_records': 32,
            'max_decoder_bytes': 1_048_576,
            'max_output_blocks': 16,
            'max_output_bytes': 65_536,
            'cleanup_timeout': 1.0,
        },
    }


class LiveAudioPipelineConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp.name) / 'live-audio.json'

    def tearDown(self):
        self.temp.cleanup()

    def _write_json(self, value):
        self.config_path.write_text(
            json.dumps(value, allow_nan=True), encoding='utf-8')
        return self.config_path

    def test_valid_config_builds_the_bound_pipeline_without_opening_output(self):
        pipeline = load_ticketed_live_audio_pipeline(
            self._write_json(_config()),
            endpoint_id='explicit-endpoint',
            device_index=9,
        )

        output_factory = pipeline.submit_block.__self__
        self.assertIsInstance(output_factory, PortAudioScheduledOutputFactory)
        self.assertIs(pipeline.drain_output.__self__, output_factory)
        self.assertIs(pipeline.close_output.__self__, output_factory)
        callbacks = inspect.getclosurevars(pipeline.on_priming).nonlocals
        self.assertIs(callbacks['output_ready'].__self__, output_factory)
        self.assertEqual(output_factory.endpoint_id, 'explicit-endpoint')
        self.assertEqual(output_factory.device_index, 9)
        self.assertIs(output_factory.monotonic_ns, audio_host_clock_ns)
        self.assertEqual(pipeline.queue_owner_poll_seconds, 0.001)
        self.assertIsNone(output_factory.sounddevice_module)
        self.assertIsNone(output_factory.status_snapshot())

    def test_duplicate_keys_fail_closed(self):
        self.config_path.write_text(
            '{"live_start_clock_policy": {}, "live_start_clock_policy": {}}',
            encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'cannot be read'):
            load_ticketed_live_audio_pipeline(
                self.config_path, endpoint_id='explicit-endpoint', device_index=9)

    def test_nonstandard_json_number_fails_closed(self):
        payload = _config()
        payload['pipeline']['max_lateness_ns'] = float('nan')
        with self.assertRaisesRegex(ValueError, 'cannot be read'):
            load_ticketed_live_audio_pipeline(
                self._write_json(payload),
                endpoint_id='explicit-endpoint', device_index=9)

    def test_missing_policy_field_fails_closed(self):
        payload = _config()
        del payload['pipeline']['cleanup_timeout']
        with self.assertRaisesRegex(ValueError, 'exactly the documented fields'):
            load_ticketed_live_audio_pipeline(
                self._write_json(payload),
                endpoint_id='explicit-endpoint', device_index=9)

    def test_owner_poll_interval_must_fit_lateness_budget(self):
        payload = _config()
        payload['pipeline']['queue_owner_poll_seconds'] = 0.005
        with self.assertRaisesRegex(ValueError, 'below the output lateness budget'):
            load_ticketed_live_audio_pipeline(
                self._write_json(payload),
                endpoint_id='explicit-endpoint', device_index=9)


if __name__ == '__main__':
    unittest.main()
