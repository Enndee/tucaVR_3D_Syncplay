"""Explicit, bounded Windows 5.1 AC-3 decode/output diagnostic; never autoplay.

Requires ffmpeg and optional sounddevice/PortAudio. Shared-mode output is PCM,
not AC-3 passthrough, and neither this test nor Windows' configured format proves
physical speaker routing. Lower the AVR volume before explicitly running it.
"""
import argparse
import hashlib
import hmac
import math
import re
import shutil
import struct
import subprocess

from quest_audio_receiver import BITRATES, validate_ac3

RATE = 48000
CHANNELS = ('FL', 'FR', 'FC', 'LFE', 'SL', 'SR')
MASK = 0x60f
PCM_GUID = bytes.fromhex('0100000000001000800000aa00389b71')
MAX_CAPTURE_BYTES = 512000
MAX_CAPTURE_FRAMES = 156  # 4.992 seconds at 48 kHz


def parse_device_format(blob):
    # Windows registry REG_BINARY PROPVARIANT header followed by WAVEFORMATEXTENSIBLE.
    if len(blob) < 48 or struct.unpack_from('<I', blob)[0] != 65:
        raise ValueError('invalid Windows device format property')
    tag, channels, rate, byte_rate, align, bits, extra, valid, mask = struct.unpack_from('<HHIIHHHHI', blob, 8)
    if (tag, channels, rate, byte_rate, align, bits, extra, valid, mask, blob[32:48]) != (
            0xfffe, 6, 48000, 1152000, 24, 32, 22, 24, MASK, PCM_GUID):
        raise ValueError('configured device format is not 48 kHz 5.1(side) 24-in-32 PCM')
    return {'rate': rate, 'channels': channels, 'bits': bits, 'valid_bits': valid, 'mask': mask}


def registry_format(endpoint):
    import winreg
    import re
    if not re.fullmatch(r'\{0\.0\.0\.00000000\}\.\{[0-9a-fA-F-]{36}\}', endpoint):
        raise ValueError('expected explicit Windows render endpoint ID')
    path = 'SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\MMDevices\\Audio\\Render\\' + endpoint.split('.', 4)[-1]
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
        state, _ = winreg.QueryValueEx(key, 'DeviceState')
        if state != 1:
            raise ValueError('endpoint is not active')
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path + r'\Properties') as key:
        name, _ = winreg.QueryValueEx(key, '{a45c254e-df1c-4efd-8020-67d146a850e0},2')
        driver, _ = winreg.QueryValueEx(key, '{b3f8fa53-0004-438e-9003-51a46e139bfc},6')
        blob, _ = winreg.QueryValueEx(key, '{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0')
    return name + ' (' + driver + ')', parse_device_format(blob)


def make_test_pcm(long_tones=False):
    """Six isolated low-level tones; optional longer tones with silent gaps."""
    frames = bytearray()
    n = RATE if long_tones else RATE // 4
    for channel in range(6):
        for i in range(n):
            ramp = min(1.0, i / 480, (n - 1 - i) / 480)
            sample = .05 * ramp * math.sin(2 * math.pi * (70 if channel == 3 else 440) * i / RATE)
            values = [0.0] * 6
            values[channel] = sample
            frames.extend(struct.pack('<6f', *values))
        if long_tones:
            frames.extend(bytes((RATE // 2) * 6 * 4))
    return bytes(frames)


def ac3_roundtrip(pcm, ffmpeg):
    if len(pcm) not in (6 * (RATE // 4) * 24, 9 * RATE * 24):
        raise ValueError('unexpected input test length')
    encoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', str(RATE),
                              '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3',
                              '-b:a', '448k', '-f', 'ac3', 'pipe:1'], input=pcm,
                             capture_output=True, check=True, timeout=15).stdout
    validate_ac3(encoded)
    decoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'ac3', '-i', 'pipe:0', '-c:a',
                              'pcm_f32le', '-f', 'f32le', 'pipe:1'], input=encoded,
                             capture_output=True, check=True, timeout=15).stdout
    # AC-3 frame padding may add less than one 1536-sample frame.
    if not decoded or len(decoded) % 24 or len(decoded) > len(pcm) + 1536 * 24:
        raise ValueError('unexpected decoded test length')
    return decoded


def decode_capture(path, expected_sha256, ffmpeg):
    """Read and validate a bounded, hash-identified Quest snapshot before output."""
    if not re.fullmatch(r'[0-9a-fA-F]{64}', expected_sha256):
        raise ValueError('expected SHA-256 must be 64 hexadecimal characters')
    with open(path, 'rb') as source:
        encoded = source.read(MAX_CAPTURE_BYTES + 1)
    if len(encoded) > MAX_CAPTURE_BYTES:
        raise ValueError('capture exceeds size limit')
    if not hmac.compare_digest(hashlib.sha256(encoded).hexdigest(), expected_sha256.lower()):
        raise ValueError('capture SHA-256 mismatch')
    validate_ac3(encoded)
    pos = frames = 0
    while pos < len(encoded):
        pos += BITRATES[(encoded[pos + 4] & 63) // 2] * 4
        frames += 1
    if frames > MAX_CAPTURE_FRAMES:
        raise ValueError('capture exceeds duration limit')
    decoded = subprocess.run([ffmpeg, '-v', 'error', '-xerror', '-f', 'ac3', '-i', 'pipe:0',
                              '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'], input=encoded,
                             capture_output=True, check=True, timeout=15).stdout
    if len(decoded) != frames * 1536 * 24:
        raise ValueError('unexpected decoded capture length')
    # Captured programme material is not a quiet test tone. Enforce attenuation
    # and a hard ceiling, rejecting NaN/infinity before opening the endpoint.
    samples = bytearray(len(decoded))
    for index, (value,) in enumerate(struct.iter_unpack('<f', decoded)):
        if not math.isfinite(value):
            raise ValueError('non-finite decoded sample')
        struct.pack_into('<f', samples, index * 4, max(-0.1, min(0.1, value * 0.1)))
    return bytes(samples)


def play(endpoint, device_index, confirm, sd, ffmpeg, lookup=registry_format,
         capture=None, capture_sha256=None, long_tones=False):
    if not confirm:
        raise ValueError('explicit audible test confirmation required')
    if type(device_index) is not int or device_index < 0:
        raise ValueError('explicit nonnegative device index required')
    if (capture is None) != (capture_sha256 is None):
        raise ValueError('capture and SHA-256 are both required')
    name, fmt = lookup(endpoint)
    device = sd.query_devices(device_index)
    host = sd.query_hostapis(device['hostapi'])
    if host['name'] != 'Windows WASAPI' or device['name'] != name or device['max_output_channels'] < 6:
        raise ValueError('selected PortAudio WASAPI device does not uniquely match endpoint')
    # Fail closed if identical device names make the index ambiguous.
    matches = [d for d in sd.query_devices() if d['hostapi'] == device['hostapi'] and d['name'] == name and d['max_output_channels'] >= 6]
    if len(matches) != 1:
        raise ValueError('ambiguous WASAPI endpoint name')
    sd.check_output_settings(device=device_index, channels=6, dtype='float32', samplerate=RATE)
    decoded = (decode_capture(capture, capture_sha256, ffmpeg) if capture is not None
               else ac3_roundtrip(make_test_pcm(long_tones), ffmpeg))
    with sd.RawOutputStream(device=device_index, channels=6, dtype='float32', samplerate=RATE) as stream:
        stream.write(decoded)
    return fmt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True, help='full Windows render endpoint ID')
    parser.add_argument('--device-index', type=int, required=True, help='explicit PortAudio WASAPI device index')
    parser.add_argument('--confirm-audible-test', action='store_true', help='play a short, quiet six-channel test')
    parser.add_argument('--long-tones', action='store_true', help='play 1-second tones separated by 0.5 seconds of silence')
    parser.add_argument('--capture-ac3', help='previously saved Quest AC-3 snapshot (never automatic)')
    parser.add_argument('--capture-sha256', help='SHA-256 from the successful capture result')
    args = parser.parse_args()
    if not args.confirm_audible_test:
        parser.error('no playback without --confirm-audible-test')
    if (args.capture_ac3 is None) != (args.capture_sha256 is None):
        parser.error('--capture-ac3 and --capture-sha256 must be supplied together')
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        parser.error('ffmpeg not found')
    try:
        import sounddevice as sd
        fmt = play(args.endpoint, args.device_index, True, sd, ffmpeg,
                   capture=args.capture_ac3, capture_sha256=args.capture_sha256, long_tones=args.long_tones)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        parser.exit(1, 'test not completed: ' + str(exc) + '\n')
    print('Submitted AC-3-decoded PCM test; configured device format:', fmt)
    print('Shared-mode negotiation, physical routing and audible output are not verified.')


if __name__ == '__main__':
    main()