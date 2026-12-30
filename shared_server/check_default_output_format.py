"""Probe the diagnostic format without opening a playback stream."""
from default_pcm_output import _default_device, _shared_output_settings
from windows_endpoint import default_render_endpoint_id, portaudio_endpoint_id


def main():
    import sounddevice as sd

    index, _ = _default_device(sd)
    identity = default_render_endpoint_id()
    if not identity or portaudio_endpoint_id(sd, index) != identity:
        raise RuntimeError('default endpoint mismatch')
    sd.check_output_settings(**_shared_output_settings(sd, index))
    print('Windows default accepts the diagnostic format with shared-mode conversion.')


if __name__ == '__main__':
    main()