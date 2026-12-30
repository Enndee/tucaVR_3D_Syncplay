"""Safe, bounded diagnostic labels for the ticketed Quest PCM pipeline.

Only fixed labels cross from media/worker failures into server logs. Exception
messages, audio data, route credentials, and endpoint details stay private.
"""


class DecodedPcmQueueFull(BufferError):
    """The bounded decoded-PCM handoff queue ran out of capacity."""


SAFE_TICKETED_AUDIO_FAILURE_DETAILS = frozenset((
    'ticketed_sink_closed',
    'ticketed_packet_identity_mismatch',
    'packet_decoder_queue_full',
    'packet_decoder_start_timeout',
    'packet_timing_or_format_rejected',
    'packet_admission_state_rejected',
    'ticketed_packet_admission_failed',
    'decoder_queue_failed',
    'decoder_pcm_queue_full',
    'decoder_timed_out',
    'decoder_invalid_media',
    'decoder_memory_failed',
    'decoder_worker_failed',
    'pcm_owner_failed',
    'pcm_owner_start_failed',
    'pcm_owner_teardown_failed',
    'pcm_submission_failed',
    'pcm_queue_admission_failed',
    'mapped_pcm_queue_full',
    'mapped_pcm_queue_revoked',
    'mapped_pcm_arrived_late',
    'mapped_pcm_discontinuity',
    'mapped_pcm_invalid_block',
    'mapped_pcm_runtime_error',
    'mapped_pcm_value_error',
    'mapped_pcm_type_error',
    'mapped_pcm_buffer_error',
    'mapped_pcm_overflow_error',
    'mapped_pcm_timeout_error',
    'mapped_pcm_other_error',
    'mapped_pcm_clock_read_failed',
    'mapped_pcm_clock_regressed',
    'mapped_pcm_clock_order_invalid',
    'mapped_pcm_start_origin_invalid',
    'mapped_pcm_sample_offset_overflow',
    'mapped_pcm_deadline_overflow',
    'mapped_pcm_priming_corrupt',
    'decoder_generation_failed',
    'admission_state_changed',
    'admission_not_allowed',
    'portaudio_output_failed',
    'portaudio_failure_notification_failed',
    'scheduled_portaudio_start_failed',
    'portaudio_clock_qualification_timeout',
    'portaudio_callback_control_exception_unavailable',
    'portaudio_output_underflow',
    'portaudio_callback_blocksize_changed',
    'scheduled_portaudio_callback_failed',
    'portaudio_stream_finished_unexpectedly',
    'scheduled_output_drain_timeout',
    'endpoint_monitor_teardown_timeout',
    'scheduled_portaudio_teardown_failed',
    'invalid_portaudio_clock_sample',
    'portaudio_clock_offset_out_of_range',
    'portaudio_clock_regressed',
    'portaudio_clock_drift_limit',
    'portaudio_clock_uncertainty_limit',
    'invalid_portaudio_dac_time',
    'portaudio_clock_sample_stale',
    'portaudio_dac_projection_limit',
    'portaudio_clock_mapping_out_of_range',
    'invalid_callback_timing',
    'device_output_underflow',
    'callback_deadline_overflow',
    'device_clock_regressed',
    'callback_output_buffer_invalid',
    'callback_output_size_mismatch',
    'callback_queue_contention',
    'scheduled_pcm_underflow',
    'scheduled_pcm_sample_late',
    'scheduled_pcm_callback_failed',
    'other_ticketed_pcm_failure',
))


_PCM_FAILURE_DETAILS = {
    'pcm_owner_failed': 'pcm_owner_failed',
    'pcm_owner_start_failed': 'pcm_owner_start_failed',
    'pcm_owner_teardown_failed': 'pcm_owner_teardown_failed',
    'pcm_submission_failed': 'pcm_submission_failed',
    'timestamped decoder generation failed': 'decoder_generation_failed',
    'decoded PCM failed ticket-bound queue admission': 'pcm_queue_admission_failed',
    'ticket or decoder generation changed during handoff': 'admission_state_changed',
    'ticket or decoder generation is no longer admissible': 'admission_not_allowed',
}

_MAPPED_PCM_FAILURE_DETAILS = {
    'mapped PCM queue revoked': 'mapped_pcm_queue_revoked',
    'mapped PCM queue overflow': 'mapped_pcm_queue_full',
    'mapped PCM arrived too late': 'mapped_pcm_arrived_late',
    'decoded PCM sample gap or overlap': 'mapped_pcm_discontinuity',
    'invalid or stale mapped PCM block': 'mapped_pcm_invalid_block',
    'PCM arrival clock regressed': 'mapped_pcm_clock_regressed',
    'PCM arrival precedes scheduler observation': 'mapped_pcm_clock_order_invalid',
    'decoded PCM starts after scheduled sample origin': 'mapped_pcm_start_origin_invalid',
    'decoded PCM sample offset exceeds signed 64-bit range': 'mapped_pcm_sample_offset_overflow',
    'mapped PCM deadline exceeds signed 64-bit range': 'mapped_pcm_deadline_overflow',
    'mapped PCM priming prefix is not contiguous': 'mapped_pcm_priming_corrupt',
    'mapped PCM priming deadline mismatch': 'mapped_pcm_priming_corrupt',
    'mapped PCM priming byte count mismatch': 'mapped_pcm_priming_corrupt',
}

_MAPPED_PCM_EXCEPTION_DETAILS = {
    RuntimeError: 'mapped_pcm_runtime_error',
    ValueError: 'mapped_pcm_value_error',
    TypeError: 'mapped_pcm_type_error',
    BufferError: 'mapped_pcm_buffer_error',
    OverflowError: 'mapped_pcm_overflow_error',
    TimeoutError: 'mapped_pcm_timeout_error',
}

_PORTAUDIO_FAILURE_REASONS = frozenset((
    'portaudio_failure_notification_failed',
    'scheduled_portaudio_start_failed',
    'portaudio_clock_qualification_timeout',
    'portaudio_callback_control_exception_unavailable',
    'portaudio_output_underflow',
    'portaudio_callback_blocksize_changed',
    'scheduled_portaudio_callback_failed',
    'portaudio_stream_finished_unexpectedly',
    'scheduled_output_drain_timeout',
    'endpoint_monitor_teardown_timeout',
    'scheduled_portaudio_teardown_failed',
    'invalid_portaudio_clock_sample',
    'portaudio_clock_offset_out_of_range',
    'portaudio_clock_regressed',
    'portaudio_clock_drift_limit',
    'portaudio_clock_uncertainty_limit',
    'invalid_portaudio_dac_time',
    'portaudio_clock_sample_stale',
    'portaudio_dac_projection_limit',
    'portaudio_clock_mapping_out_of_range',
    'invalid_callback_timing',
    'device_output_underflow',
    'callback_deadline_overflow',
    'device_clock_regressed',
    'callback_output_buffer_invalid',
    'callback_output_size_mismatch',
    'callback_queue_contention',
    'scheduled_pcm_underflow',
    'scheduled_pcm_sample_late',
    'scheduled_pcm_callback_failed',
))


def safe_ticketed_audio_failure_detail(value):
    """Return a fixed diagnostic category, or ``None`` for unknown input."""
    if type(value) is str and value in SAFE_TICKETED_AUDIO_FAILURE_DETAILS:
        return value
    return None


def packet_admission_failure_detail(exc):
    """Classify a synchronous encoded-packet admission failure by type only."""
    if isinstance(exc, BufferError):
        return 'packet_decoder_queue_full'
    if isinstance(exc, TimeoutError):
        return 'packet_decoder_start_timeout'
    if isinstance(exc, (ValueError, TypeError)):
        return 'packet_timing_or_format_rejected'
    if isinstance(exc, RuntimeError):
        return 'packet_admission_state_rejected'
    return 'ticketed_packet_admission_failed'


def decoder_worker_failure_detail(exc):
    """Classify a decoder worker failure without rendering its message."""
    if isinstance(exc, DecodedPcmQueueFull):
        return 'decoder_pcm_queue_full'
    if isinstance(exc, BufferError):
        return 'decoder_queue_failed'
    if isinstance(exc, TimeoutError):
        return 'decoder_timed_out'
    if isinstance(exc, (ValueError, TypeError)):
        return 'decoder_invalid_media'
    if isinstance(exc, MemoryError):
        return 'decoder_memory_failed'
    return 'decoder_worker_failed'


def ticketed_pcm_failure_detail(reason):
    """Map internal owner/output errors to a small stable diagnostic set."""
    if type(reason) is not str:
        return 'other_ticketed_pcm_failure'
    detail = _PCM_FAILURE_DETAILS.get(reason)
    if detail is not None:
        return detail
    if reason in _PORTAUDIO_FAILURE_REASONS:
        return reason
    if reason in _MAPPED_PCM_FAILURE_DETAILS.values():
        return reason
    if reason in _MAPPED_PCM_EXCEPTION_DETAILS.values() or reason == 'mapped_pcm_clock_read_failed':
        return reason
    return 'other_ticketed_pcm_failure'


def mapped_pcm_admission_failure_detail(exc):
    """Classify a mapped-queue failure without exposing exception text."""
    if type(exc) is RuntimeError and len(exc.args) == 1 and type(exc.args[0]) is str:
        detail = _MAPPED_PCM_FAILURE_DETAILS.get(exc.args[0])
        if detail is not None:
            return detail
    return _MAPPED_PCM_EXCEPTION_DETAILS.get(type(exc), 'mapped_pcm_other_error')


__all__ = [
    'SAFE_TICKETED_AUDIO_FAILURE_DETAILS',
    'DecodedPcmQueueFull',
    'safe_ticketed_audio_failure_detail',
    'packet_admission_failure_detail',
    'decoder_worker_failure_detail',
    'mapped_pcm_admission_failure_detail',
    'ticketed_pcm_failure_detail',
]
