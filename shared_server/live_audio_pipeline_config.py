"""Strict, explicit configuration for the ticketed Quest-to-WASAPI path.

Loading this file constructs policy objects and output callbacks only. It does
not import PyAV, import sounddevice, query an endpoint, start a server, or open
an audio stream. Every timing, timeout and capacity value must be present in the
JSON file; the GUI supplies the endpoint ID and WASAPI device index separately.
"""

import json
from pathlib import Path

from portaudio_clock_bridge import PortAudioClockPolicy
from portaudio_scheduled_output import (
    PortAudioScheduledOutputFactory,
    build_portaudio_ticketed_live_pcm_pipeline,
)
from scheduled_live_ticket import LiveStartClockPolicy, LiveStartPipelinePolicy


MAX_CONFIG_BYTES = 65_536

_ROOT_FIELDS = frozenset((
    'live_start_clock_policy',
    'live_start_pipeline_policy',
    'portaudio_clock_policy',
    'output',
    'pipeline',
))
_LIVE_CLOCK_FIELDS = frozenset((
    'max_sample_age_ns',
    'max_uncertainty_twice_ns',
    'max_offset_deviation_twice_ns',
    'max_total_uncertainty_twice_ns',
    'max_relative_drift_ppb',
    'max_pair_skew_ns',
    'minimum_lead_ns',
))
_LIVE_PIPELINE_FIELDS = frozenset((
    'minimum_queued_samples',
    'maximum_evidence_age_ns',
))
_PORTAUDIO_CLOCK_FIELDS = frozenset((
    'sample_window',
    'minimum_samples',
    'minimum_span_ns',
    'maximum_sample_age_ns',
    'maximum_uncertainty_ns',
    'maximum_relative_drift_ppb',
    'maximum_future_projection_ns',
))
_OUTPUT_FIELDS = frozenset((
    'endpoint_check_interval_seconds',
    'blocksize_frames',
    'max_blocks',
    'max_bytes',
))
_PIPELINE_FIELDS = frozenset((
    'presentation_lead_ns',
    'arming_window_ns',
    'startup_timeout_seconds',
    'drain_timeout_seconds',
    'submit_ahead_ns',
    'queue_owner_poll_seconds',
    'max_lateness_ns',
    'pcm_capacity',
    'pcm_byte_capacity',
    'max_decoder_records',
    'max_decoder_bytes',
    'max_output_blocks',
    'max_output_bytes',
    'cleanup_timeout',
))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate configuration key: ' + key)
        result[key] = value
    return result


def _reject_non_json_constant(value):
    raise ValueError('non-standard JSON constant: ' + value)


def _object(value, required_fields, name):
    if not isinstance(value, dict) or set(value) != required_fields:
        raise ValueError(name + ' must contain exactly the documented fields')
    return value


def load_ticketed_live_audio_pipeline(config_path, *, endpoint_id, device_index):
    """Build a closed pipeline from explicit JSON and user-selected endpoint.

    ``PortAudioScheduledOutputFactory`` performs configuration validation but
    keeps the endpoint closed. The decoder factory and PTS mapper are bound by
    the ticketed PortAudio builder; PyAV itself remains worker-lazy.
    """
    if not isinstance(endpoint_id, str) or not endpoint_id.strip():
        raise ValueError('explicit Windows endpoint ID required')
    if type(device_index) is not int or device_index < 0:
        raise ValueError('explicit WASAPI device index required')
    try:
        path = Path(config_path).resolve(strict=True)
        if not path.is_file():
            raise ValueError('live audio policy file is unavailable')
        with path.open('rb') as source:
            encoded = source.read(MAX_CONFIG_BYTES + 1)
        if len(encoded) > MAX_CONFIG_BYTES:
            raise ValueError('live audio policy file is too large')
        payload = json.loads(
            encoded.decode('utf-8'), object_pairs_hook=_unique_object,
            parse_constant=_reject_non_json_constant)
    except (OSError, TypeError, UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError('live audio policy file cannot be read') from exc

    config = _object(payload, _ROOT_FIELDS, 'live audio policy')
    live_clock = LiveStartClockPolicy(**_object(
        config['live_start_clock_policy'], _LIVE_CLOCK_FIELDS,
        'live_start_clock_policy'))
    live_pipeline = LiveStartPipelinePolicy(**_object(
        config['live_start_pipeline_policy'], _LIVE_PIPELINE_FIELDS,
        'live_start_pipeline_policy'))
    portaudio_clock = PortAudioClockPolicy(**_object(
        config['portaudio_clock_policy'], _PORTAUDIO_CLOCK_FIELDS,
        'portaudio_clock_policy'))
    output = _object(config['output'], _OUTPUT_FIELDS, 'output')
    pipeline = _object(config['pipeline'], _PIPELINE_FIELDS, 'pipeline')

    output_factory = PortAudioScheduledOutputFactory(
        endpoint_id=endpoint_id.strip(),
        device_index=device_index,
        clock_policy=portaudio_clock,
        endpoint_check_interval_seconds=output['endpoint_check_interval_seconds'],
        blocksize_frames=output['blocksize_frames'],
        max_lateness_ns=pipeline['max_lateness_ns'],
        max_blocks=output['max_blocks'],
        max_bytes=output['max_bytes'])
    return build_portaudio_ticketed_live_pcm_pipeline(
        output_factory,
        clock_policy=live_clock,
        pipeline_policy=live_pipeline,
        **pipeline)


__all__ = ['load_ticketed_live_audio_pipeline']
