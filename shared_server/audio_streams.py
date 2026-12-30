"""Pure validation of ffprobe-style audio stream metadata.

This module never starts ffprobe, opens media, or creates an output device. The
`index` is the source/container stream index (the value an FFmpeg `-map 0:<index>`
would address), not an ordinal among audio-only streams.
"""
from dataclasses import dataclass


class AudioStreamProbeError(ValueError):
    """Probe data is malformed or unsafe to use for an explicit stream choice."""


@dataclass(frozen=True)
class AudioStream:
    index: int
    codec_name: str | None
    language: str | None
    title: str | None
    channels: int | None
    channel_layout: str | None
    sample_rate: int | None


def _optional_text(value, field, limit=128):
    if value is None:
        return None
    if not isinstance(value, str):
        raise AudioStreamProbeError('invalid ' + field)
    # Metadata is display-only. Strip controls and bound memory/UI exposure.
    text = ''.join(char for char in value if char.isprintable()).strip()
    return text[:limit] or None


def _optional_positive_int(value, field):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise AudioStreamProbeError('invalid ' + field)
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AudioStreamProbeError('invalid ' + field) from exc
    if number <= 0 or str(number) != str(value).strip():
        raise AudioStreamProbeError('invalid ' + field)
    return number


def parse_audio_streams(probe):
    """Return validated audio streams from an ffprobe JSON-shaped mapping.

    Non-audio streams are ignored. A missing streams array, malformed stream
    entry, invalid index, or duplicate source index fails the entire probe rather
    than silently presenting a partial/ambiguous selection.
    """
    if not isinstance(probe, dict) or not isinstance(probe.get('streams'), list):
        raise AudioStreamProbeError('invalid probe streams')
    result = []
    seen = set()
    for raw in probe['streams']:
        if not isinstance(raw, dict) or not isinstance(raw.get('codec_type'), str):
            raise AudioStreamProbeError('invalid probe stream')
        if raw['codec_type'] != 'audio':
            continue
        index = raw.get('index')
        if type(index) is not int or index < 0 or index in seen:
            raise AudioStreamProbeError('invalid audio stream index')
        seen.add(index)
        tags = raw.get('tags', {})
        if not isinstance(tags, dict):
            raise AudioStreamProbeError('invalid audio stream tags')
        codec = _optional_text(raw.get('codec_name'), 'codec_name', 64)
        language = _optional_text(tags.get('language'), 'language', 32)
        title = _optional_text(tags.get('title'), 'title')
        layout = _optional_text(raw.get('channel_layout'), 'channel_layout', 64)
        channels = _optional_positive_int(raw.get('channels'), 'channels')
        sample_rate = _optional_positive_int(raw.get('sample_rate'), 'sample_rate')
        result.append(AudioStream(index, codec, language, title, channels, layout, sample_rate))
    return tuple(result)


def select_audio_stream(streams, index, *, allow_no_audio=False):
    """Validate an explicit source stream index; never guess a default stream."""
    if type(allow_no_audio) is not bool:
        raise AudioStreamProbeError('invalid no-audio policy')
    if index is None:
        if allow_no_audio:
            return None
        raise AudioStreamProbeError('audio stream selection required')
    if type(index) is not int or index < 0:
        raise AudioStreamProbeError('invalid audio stream selection')
    if not isinstance(streams, (tuple, list)) or not all(isinstance(item, AudioStream) for item in streams):
        raise AudioStreamProbeError('invalid audio stream list')
    matches = [item for item in streams if item.index == index]
    if len(matches) != 1:
        raise AudioStreamProbeError('audio stream unavailable')
    return matches[0]