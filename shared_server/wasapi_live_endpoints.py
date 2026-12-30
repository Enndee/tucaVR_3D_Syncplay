"""Read-only discovery of unique WASAPI outputs supporting the live 5.1 format."""

from windows_endpoint import default_render_endpoint_id, portaudio_endpoint_id


def list_six_channel_wasapi_endpoints(sounddevice=None, *, endpoint_id_reader=None):
    """Return uniquely named 48 kHz float32 six-channel WASAPI candidates.

    This only enumerates devices, checks PortAudio format support, and reads
    Windows endpoint identities. It never creates or starts an audio stream.
    """
    if sounddevice is None:
        import sounddevice
    if endpoint_id_reader is None:
        endpoint_id_reader = portaudio_endpoint_id

    hosts = [(index, host) for index, host in enumerate(sounddevice.query_hostapis())
             if host.get('name') == 'Windows WASAPI']
    if len(hosts) != 1:
        raise RuntimeError('exactly one Windows WASAPI host API is required')
    host_index, host = hosts[0]
    devices = list(sounddevice.query_devices())
    candidates = []
    for index in host.get('devices', ()):
        info = sounddevice.query_devices(index)
        if info.get('hostapi') != host_index:
            continue
        name = info.get('name')
        channels = info.get('max_output_channels')
        if not isinstance(name, str) or not name or type(channels) is not int or channels < 6:
            continue
        same_name = [device for device in devices
                     if device.get('hostapi') == host_index
                     and device.get('name') == name
                     and type(device.get('max_output_channels')) is int
                     and device['max_output_channels'] >= 6]
        if len(same_name) != 1:
            continue
        try:
            sounddevice.check_output_settings(
                device=index, channels=6, dtype='float32', samplerate=48000)
        except Exception:
            continue
        endpoint_id = endpoint_id_reader(sounddevice, index)
        if not isinstance(endpoint_id, str) or not endpoint_id.strip():
            raise RuntimeError('WASAPI endpoint identity is unavailable')
        candidates.append({
            'name': name,
            'device_index': int(index),
            'endpoint_id': endpoint_id.strip(),
            'max_output_channels': channels,
            'sample_rate': 48000,
            'dtype': 'float32',
            'channels': 6,
        })
    return candidates


def resolve_default_six_channel_wasapi_endpoint(
    saved_endpoint_id=None,
    *,
    default_id_reader=default_render_endpoint_id,
    endpoint_lister=list_six_channel_wasapi_endpoints,
):
    """Auto-select a 48 kHz float32 6-channel WASAPI output based on Windows default.

    Priority:
      1. Current Windows default render endpoint (if 6-channel 48 kHz float32 compatible)
      2. Saved endpoint ID (if still present and compatible)
      3. Unique compatible 6-channel WASAPI output (if exactly one exists)
    Returns ``(candidate_dict_or_none, reason_str)``. Never opens an audio stream.
    """
    candidates = list(endpoint_lister())
    if not candidates:
        return None, 'no_6ch_wasapi_output'
    default_id = None
    try:
        default_id = default_id_reader()
    except Exception:
        default_id = None
    if default_id:
        for item in candidates:
            if item.get('endpoint_id') == default_id:
                return item, 'windows_default'
    saved = (saved_endpoint_id or '').strip()
    if saved:
        for item in candidates:
            if item.get('endpoint_id') == saved:
                return item, 'saved_endpoint'
    if len(candidates) == 1:
        return candidates[0], 'unique_6ch_candidate'
    return None, 'ambiguous_6ch_outputs'


__all__ = ['list_six_channel_wasapi_endpoints', 'resolve_default_six_channel_wasapi_endpoint']
