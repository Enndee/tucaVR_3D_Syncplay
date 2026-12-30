"""Standalone, explicitly authorized default-device playback diagnostic."""
import argparse
import math
from pathlib import Path
import struct
import tempfile
import threading
import wave

from audio_process import play_isolated
from pcm_stream import PCMStreamError


def main(argv=None, *, play=play_isolated):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirm-audible', action='store_true',
                        help='Confirm someone is present and speaker volume is low')
    parser.add_argument('--left-right', action='store_true', help='Play low left, then high right')
    args = parser.parse_args(argv)
    if not args.confirm_audible:
        parser.error('set the Windows default playback device and a low volume, then confirm audible output')
    cancel, release, delivered = (threading.Event() for _ in range(3))
    # One fixed, quiet tone with fades. No arbitrary media or device selection.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'probe.wav'
        rate, count = 48000, 24000
        with wave.open(str(path), 'wb') as output:
            def sample(i, frequency):
                return int(512 * math.sin(2 * math.pi * frequency * i / rate)
                           * min(1, i / 960, (count - 1 - i) / 960))

            output.setparams((2 if args.left_right else 1, 2, rate, 0, 'NONE', 'not compressed'))
            if args.left_right:
                output.writeframes(b''.join(struct.pack('<hh', sample(i, 440), 0) for i in range(count)))
                output.writeframes(b'\0' * (rate // 4 * 4))
                output.writeframes(b''.join(struct.pack('<hh', 0, sample(i, 880)) for i in range(count)))
            else:
                output.writeframes(b''.join(struct.pack('<h', sample(i, 440)) for i in range(count)))
        play(path, 0, 0, cancel, silent_release=release, on_prepared=release.set,
             on_progress=delivered.set, stall_timeout=5, _diagnostic_audible=True)
        if not delivered.is_set():
            raise PCMStreamError('diagnostic completed without delivery')
    print('Software delivery and drain completed. Confirm the tone was heard only on the intended device.')


if __name__ == '__main__':
    main()