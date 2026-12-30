"""Opt-in backend candidate; not wired to the server or GUI.

Use as the decode callable of PCMWorkerSink. All device calls are owned by
that sink's consumer thread. A stuck driver leaves its lease quarantined.
"""
import threading

from pcm_preview import RATE
from pcm_stream import PCMStreamError, PCMTeardownError, stream_pcm
from windows_endpoint import default_render_endpoint_id, portaudio_endpoint_id


def _default_device(sd):
    hosts = [host for host in sd.query_hostapis() if host['name'] == 'Windows WASAPI']
    if len(hosts) != 1:
        raise PCMStreamError('WASAPI unavailable')
    index = hosts[0]['default_output_device']
    if type(index) is not int or index < 0 or index not in hosts[0]['devices']:
        raise PCMStreamError('default output unavailable')
    info = sd.query_devices(index)
    if info['max_output_channels'] < 2:
        raise PCMStreamError('default output does not support stereo')
    return index, info['name']


def _shared_output_settings(sd, device):
    return dict(device=device, samplerate=RATE, channels=2, dtype='int16',
                extra_settings=sd.WasapiSettings(exclusive=False, auto_convert=True))


def play_default_pcm(path, index, position, cancel, consume, *, sd=None, decode=stream_pcm,
                     endpoint_identity=None, device_identity=None,
                     release=None, prepared=None, release_skip=None):
    """Decode to the WASAPI default reported by PortAudio; never use a fallback.

    Device enumeration may be cached by PortAudio. This is not yet verified
    Windows default-change detection or an acoustic presentation clock.
    """
    if release is None and (prepared is not None or release_skip is not None):
        raise ValueError('output preparation requires a release gate')
    if cancel.is_set():
        return 0
    stream = None
    drained = False
    start_attempted = False
    monitor = None
    stop_monitor = threading.Event()
    stop_decode = threading.Event()
    endpoint_lost = threading.Event()
    try:
        if sd is None:
            if endpoint_identity is None:
                endpoint_identity = default_render_endpoint_id
            import sounddevice as sd
            if device_identity is None:
                device_identity = portaudio_endpoint_id
        device = _default_device(sd)
        if endpoint_identity is not None:
            armed_identity = endpoint_identity()
            if not armed_identity:
                raise PCMStreamError('default output unavailable')
        if device_identity is not None and endpoint_identity is None:
            raise PCMStreamError('default output identity unavailable')

        def check_binding():
            if device_identity is not None and (device_identity(sd, device[0]) != armed_identity
                                                or endpoint_identity() != armed_identity):
                raise PCMStreamError('default output identity mismatch')

        check_binding()
        settings = _shared_output_settings(sd, device[0])
        sd.check_output_settings(**settings)
        check_binding()
        if cancel.is_set():
            return 0
        stream = sd.RawOutputStream(**settings)

        def check_default():
            if (_default_device(sd) != device or
                    (endpoint_identity is not None and endpoint_identity() != armed_identity)):
                raise PCMStreamError('default output changed')

        def watch():
            while not stop_monitor.wait(.05):
                if cancel.is_set():
                    stop_decode.set()
                    return
                # Only a thread-safe OS identity provider belongs here; do not
                # access the stream or PortAudio from the monitor thread.
                if endpoint_identity is not None:
                    try:
                        if endpoint_identity() == armed_identity:
                            continue
                    except Exception:
                        pass
                    endpoint_lost.set()
                    stop_decode.set()
                    return

        def start_output():
            nonlocal start_attempted
            check_default()
            check_binding()
            if cancel.is_set() or stop_decode.is_set():
                return False
            start_attempted = True
            stream.start()
            return True

        def write(block):
            if cancel.is_set() or stop_decode.is_set():
                return
            check_default()
            if cancel.is_set() or stop_decode.is_set():
                return
            if not start_attempted:
                if not release.is_set():
                    raise PCMStreamError('PCM delivered before output release')
                if not start_output():
                    return
            if cancel.is_set() or stop_decode.is_set():
                return
            if stream.write(block):
                raise PCMStreamError('output underrun')
            if cancel.is_set() or stop_decode.is_set():
                return
            consume(block)

        if release is None and not start_output():
            return 0
        monitor = threading.Thread(target=watch, name='default-output-watch', daemon=True)
        monitor.start()
        options = {} if release is None else dict(release=release, prepared=prepared, release_skip=release_skip)
        frames = decode(path, index, position, stop_decode, write, **options)
        if endpoint_lost.is_set() and not cancel.is_set():
            raise PCMStreamError('default output changed')
        if start_attempted and not cancel.is_set() and not stop_decode.is_set():
            check_default()
            if cancel.is_set() or stop_decode.is_set():
                return frames
            stream.stop(ignore_errors=False)
            drained = True
            check_default()
            if endpoint_lost.is_set() and not cancel.is_set():
                raise PCMStreamError('default output changed')
        return frames
    except PCMStreamError:
        raise
    except Exception as exc:
        raise PCMStreamError('default output failed') from exc
    finally:
        stop_monitor.set()
        try:
            if stream is not None:
                try:
                    if start_attempted and not drained:
                        stream.abort(ignore_errors=False)
                finally:
                    stream.close(ignore_errors=False)
        except Exception as exc:
            raise PCMTeardownError('output teardown unresolved') from exc
        finally:
            if monitor is not None and monitor.ident is not None:
                monitor.join(.2)
        if monitor is not None and monitor.is_alive():
            raise PCMTeardownError('output identity monitor teardown unresolved')
        if endpoint_lost.is_set() and not cancel.is_set():
            raise PCMStreamError('default output changed')