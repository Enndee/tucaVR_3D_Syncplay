"""Bridge worker intents to a cancellable PCM consumer; no device by default."""
import threading

from pcm_stream import PCMStreamError, PCMTeardownError, stream_pcm
from state_audio_worker import SinkStartResult


class PCMWorkerSink:
    def __init__(self, resolve, consume, ended, *, decode=stream_pcm, reports_progress=False,
                 startup_timeout=1):
        self._resolve = resolve
        self._consume = consume
        self._ended = ended
        self._decode = decode
        self._intent = self._thread = None
        self._unresolved = False
        self.reports_progress = reports_progress
        if type(startup_timeout) not in (int, float) or not 0 <= startup_timeout <= 5:
            raise ValueError('invalid PCM worker startup timeout')
        self._startup_timeout = startup_timeout

    def play(self, intent):
        if self._intent is not None:
            raise RuntimeError('PCM sink cannot be reused')
        self._intent = intent
        path = self._resolve(intent)
        if intent.cancel.is_set():
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(path, intent), daemon=True,
                                        name='movie-pcm-consumer')
        self._ready = ready
        self._thread.start()
        if not ready.wait(self._startup_timeout):
            intent.cancel.set()
            return SinkStartResult(False, 'audio_unavailable')
        return SinkStartResult(True)

    def _run(self, path, intent):
        error = None
        self._ready.set()
        try:
            self._decode(path, intent.stream_index, intent.position, intent.cancel,
                         lambda block: self._consume(intent, block))
        except PCMTeardownError:
            self._unresolved = True
            error = 'audio_teardown_unresolved'
        except PCMStreamError:
            error = 'audio_unavailable'
        except Exception:
            # An exceptional decoder/consumer may not have quiesced. Do not
            # allow a subsequent lease to assume teardown succeeded.
            self._unresolved = True
            error = 'audio_unavailable'
        if not intent.cancel.is_set():
            self._ended(intent, error)

    def close(self):
        if self._intent is not None:
            self._intent.cancel.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(2.5)
            if self._thread.is_alive():
                raise RuntimeError('PCM consumer teardown timed out')
        if self._unresolved:
            raise RuntimeError('PCM consumer teardown unresolved')