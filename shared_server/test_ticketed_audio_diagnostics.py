import unittest

from ticketed_audio_diagnostics import (
    DecodedPcmQueueFull,
    decoder_worker_failure_detail,
    mapped_pcm_admission_failure_detail,
    packet_admission_failure_detail,
    safe_ticketed_audio_failure_detail,
    ticketed_pcm_failure_detail,
)


class TicketedAudioDiagnosticsTests(unittest.TestCase):
    def test_packet_failures_use_type_categories_and_hide_messages(self):
        self.assertEqual(
            packet_admission_failure_detail(BufferError('private queue detail')),
            'packet_decoder_queue_full')
        self.assertEqual(
            packet_admission_failure_detail(ValueError('private media detail')),
            'packet_timing_or_format_rejected')
        self.assertEqual(
            packet_admission_failure_detail(RuntimeError('private route detail')),
            'packet_admission_state_rejected')
        self.assertEqual(
            packet_admission_failure_detail(Exception('private exception detail')),
            'ticketed_packet_admission_failed')

    def test_decoder_failures_use_type_categories_and_hide_messages(self):
        self.assertEqual(
            decoder_worker_failure_detail(DecodedPcmQueueFull('private queue detail')),
            'decoder_pcm_queue_full')
        self.assertEqual(
            decoder_worker_failure_detail(BufferError('private queue detail')),
            'decoder_queue_failed')
        self.assertEqual(
            decoder_worker_failure_detail(ValueError('private media detail')),
            'decoder_invalid_media')
        self.assertEqual(
            decoder_worker_failure_detail(TimeoutError('private timing detail')),
            'decoder_timed_out')
        self.assertEqual(
            decoder_worker_failure_detail(Exception('private exception detail')),
            'decoder_worker_failed')

    def test_pcm_failures_map_only_known_labels(self):
        self.assertEqual(ticketed_pcm_failure_detail('pcm_owner_failed'), 'pcm_owner_failed')
        self.assertEqual(
            ticketed_pcm_failure_detail('scheduled_pcm_sample_late'),
            'scheduled_pcm_sample_late')
        self.assertEqual(
            ticketed_pcm_failure_detail('portaudio_clock_regressed'),
            'portaudio_clock_regressed')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(RuntimeError('mapped PCM queue overflow')),
            'mapped_pcm_queue_full')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(RuntimeError('mapped PCM queue revoked')),
            'mapped_pcm_queue_revoked')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(RuntimeError('private runtime detail')),
            'mapped_pcm_runtime_error')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(ValueError('private validation detail')),
            'mapped_pcm_value_error')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(TypeError('private type detail')),
            'mapped_pcm_type_error')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(BufferError('private buffer detail')),
            'mapped_pcm_buffer_error')
        self.assertEqual(
            mapped_pcm_admission_failure_detail(Exception('private exception detail')),
            'mapped_pcm_other_error')
        self.assertEqual(
            ticketed_pcm_failure_detail('mapped_pcm_queue_full'),
            'mapped_pcm_queue_full')
        self.assertEqual(
            ticketed_pcm_failure_detail('mapped_pcm_runtime_error'),
            'mapped_pcm_runtime_error')
        self.assertEqual(
            ticketed_pcm_failure_detail('mapped_pcm_clock_read_failed'),
            'mapped_pcm_clock_read_failed')
        self.assertEqual(
            ticketed_pcm_failure_detail('private endpoint and media detail'),
            'other_ticketed_pcm_failure')
        self.assertEqual(
            safe_ticketed_audio_failure_detail('decoder_worker_failed'),
            'decoder_worker_failed')
        self.assertEqual(
            safe_ticketed_audio_failure_detail('decoder_pcm_queue_full'),
            'decoder_pcm_queue_full')
        self.assertIsNone(safe_ticketed_audio_failure_detail('private text'))


if __name__ == '__main__':
    unittest.main()
