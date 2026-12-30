import json
import math
import shutil
import socket
import struct
import subprocess
import threading
import unittest
from unittest.mock import patch

import quest_audio_receiver as r

TOKEN = 'ab' * 32
CFG = dict(codec='ac3', sample_rate=48000, channels=6, layout='5.1(side)',
           time_base_num=1, time_base_den=48000, extradata_hex='', token=TOKEN)


def frame():
    # 48 kHz, 32 kbit/s, AC-3 bsid 8, 3/2 + LFE: 128 bytes.
    return b'\x0b\x77\x00\x00\x00\x40\xe1' + bytes(121)


def pack(kind, payload=b''):
    return struct.pack('>BI', kind, len(payload)) + payload


class Sink:
    def __init__(self):
        self.writes = []
        self.closed = False

    def write(self, data):
        self.writes.append(data)

    def close(self):
        self.closed = True


class ReceiverTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(r.config(json.dumps(CFG).encode(), TOKEN), CFG)
        r.validate_ac3(frame() * 2)
        for invalid in (b'', frame()[:-1], frame()[:6] + b'\xe0' + frame()[7:],
                        frame()[:5] + b'\x58' + frame()[6:]):
            with self.assertRaises(r.ProtocolError):
                r.validate_ac3(invalid)
        with self.assertRaises(r.ProtocolError):
            r.config(json.dumps(dict(CFG, token='wrong')).encode(), TOKEN)
        with self.assertRaises(r.ProtocolError):
            r.config(json.dumps(dict(CFG, channels=2)).encode(), TOKEN)
        with self.assertRaises(r.ProtocolError):
            r.config(b'{"token":"a","token":"b"}', TOKEN)
        with self.assertRaises(ValueError):
            r.Receiver('not-secret')

    def test_ticketed_config_requires_valid_source_identity(self):
        identity = dict(CFG, source_identity_version=1,
                        media_id='a' * 64, media_generation=7, stream_index=2)
        self.assertEqual(
            r.config(json.dumps(identity).encode(), TOKEN,
                     require_source_identity=True), identity)
        invalid = (
            {key: value for key, value in identity.items() if key != 'stream_index'},
            dict(identity, source_identity_version=True),
            dict(identity, source_identity_version=2),
            dict(identity, media_id='A' * 64),
            dict(identity, media_generation=0),
            dict(identity, media_generation=True),
            dict(identity, stream_index=-1),
            dict(identity, stream_index=True),
        )
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                with self.assertRaises(r.ProtocolError):
                    r.config(json.dumps(candidate).encode(), TOKEN,
                             require_source_identity=True)

    def test_stream_reset_end_and_cleanup(self):
        sinks = []
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        recv = r.Receiver(TOKEN, factory)
        left, right = socket.socketpair()
        packet = lambda gen: struct.pack('>Qqq', gen, 123, r.UNKNOWN_TS) + frame()
        wire = (r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)) + pack(2, packet(1))
                + pack(3, struct.pack('>Q', 2)) + pack(2, packet(2)) + pack(4))
        with left, right:
            left.sendall(wire)
            recv.receive(right)
        self.assertEqual(len(sinks), 2)
        self.assertEqual(recv.last_received_sequence, 2)
        self.assertTrue(all(s.closed and s.writes == [frame()] for s in sinks))

    def test_received_sequence_resets_for_each_stream(self):
        recv = r.Receiver(TOKEN, Sink)
        for expected_count in (2, 1):
            packets = b''.join(
                pack(2, struct.pack('>Qqq', 1, index * 1536, r.UNKNOWN_TS) + frame())
                for index in range(expected_count)
            )
            left, right = socket.socketpair()
            with left, right:
                left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                             pack(3, struct.pack('>Q', 1)) + packets + pack(4))
                recv.receive(right)
            self.assertEqual(recv.last_received_sequence, expected_count)

    def test_staged_sink_write_failure_is_redacted_and_counted(self):
        class BrokenSink(Sink):
            def write(self, data):
                raise RuntimeError('private sink detail')

        receiver = r.StagedReceiver(TOKEN, BrokenSink, lambda epoch: None, test_only=True)
        receiver.prepare(23)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(23, right)
            except Exception as exc:
                errors.append(exc)

        try:
            with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
                worker = threading.Thread(target=run)
                worker.start()
                left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                             pack(3, struct.pack('>Q', 1)))
                self.assertEqual(r.record(left)[0], 5)
                receiver.commit(23)
                left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                worker.join(2)
                self.assertFalse(worker.is_alive())
            rendered = '\n'.join(captured.output)
            self.assertTrue(errors)
            self.assertIn('other receiver error', rendered)
            self.assertNotIn('private sink detail', rendered)
            self.assertEqual(receiver.last_received_sequence, 1)
            self.assertEqual(receiver.failure_reason, 'other receiver error')
            self.assertEqual(receiver.state, 'failed')
        finally:
            left.close()
            right.close()
            receiver.stop(23)

    def test_staged_route_stop_is_a_cancellation_not_a_receiver_failure(self):
        ready = threading.Event()

        def factory():
            ready.set()
            return Sink()

        receiver = r.StagedReceiver(TOKEN, factory, lambda epoch: None, test_only=True)
        receiver.prepare(29)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(29, right)
            except Exception as exc:
                errors.append(exc)

        try:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(29, 2))
            receiver.stop(29)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(receiver.state, 'stopped')
            self.assertIsNone(receiver.failure_reason)
            self.assertEqual(errors, [])
        finally:
            left.close()
            right.close()
            receiver.stop(29)

    def test_terminal_reasons_distinguish_clean_end_eof_and_socket_failure(self):
        cases = (
            (pack(4), 'stream ended'),
            (b'', 'unexpected EOF after stream start'),
        )
        for ending, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                recv = r.Receiver(TOKEN, Sink)
                left, right = socket.socketpair()
                with left, right:
                    left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                                 pack(3, struct.pack('>Q', 1)) + ending)
                    if expected_reason == 'unexpected EOF after stream start':
                        left.shutdown(socket.SHUT_WR)
                    if expected_reason == 'stream ended':
                        recv.receive(right)
                    else:
                        with self.assertRaises(r.ProtocolError):
                            recv.receive(right)
                self.assertEqual(recv.failure_reason, expected_reason)
                self.assertEqual(recv.last_received_sequence, 0)

        recv = r.Receiver(TOKEN, Sink)
        class BrokenSocket:
            def settimeout(self, timeout):
                pass
            def recv(self, size):
                raise OSError('private transport detail')
        with self.assertRaises(OSError):
            recv.receive(BrokenSocket())
        self.assertEqual(recv.failure_reason, 'network error')

    def test_stall_after_partial_header_expires_as_idle_timeout(self):
        class StalledSocket:
            def __init__(self):
                self.chunks = [b'TQ']
                self.timeouts = []
            def settimeout(self, timeout):
                self.timeouts.append(timeout)
            def recv(self, size):
                if self.chunks:
                    return self.chunks.pop(0)
                raise socket.timeout()

        recv = r.Receiver(TOKEN, Sink)
        sock = StalledSocket()
        original_monotonic = r.time.monotonic
        ticks = iter((0, 0, 0, 10, 10))
        r.time.monotonic = lambda: next(ticks)
        try:
            with self.assertRaisesRegex(r.ProtocolError, 'stream idle timeout'):
                recv.receive(sock)
        finally:
            r.time.monotonic = original_monotonic
        self.assertEqual(recv.failure_reason, 'stream idle timeout')
        self.assertEqual(recv.last_received_sequence, 0)

    def test_trickled_read_is_bounded_by_total_deadline(self):
        class TricklingSocket:
            def __init__(self):
                self.now = 0
            def settimeout(self, timeout):
                self.timeout = timeout
            def recv(self, size):
                self.now += 9
                return b'x'

        sock = TricklingSocket()
        with patch.object(r.time, 'monotonic', side_effect=lambda: sock.now):
            with self.assertRaisesRegex(r.ProtocolError, 'stream read deadline exceeded'):
                r.read_exact(sock, 10)
        self.assertEqual(sock.now, 36)

    def test_read_exact_accepts_data_within_total_deadline(self):
        class PromptSocket:
            def settimeout(self, timeout):
                self.timeout = timeout
            def recv(self, size):
                return b'ok'[:size]

        self.assertEqual(r.read_exact(PromptSocket(), 2), b'ok')

    def test_partial_record_eof_is_not_clean_end(self):
        recv = r.Receiver(TOKEN, Sink)
        left, right = socket.socketpair()
        with left, right:
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + b'\x02\x00')
            left.shutdown(socket.SHUT_WR)
            with self.assertRaises(r.ProtocolError):
                recv.receive(right)
        self.assertEqual(recv.failure_reason, 'unexpected EOF after stream start')
        self.assertEqual(recv.last_received_sequence, 0)

    def test_invalid_length_and_truncation(self):
        for wire in (r.MAGIC + struct.pack('>BI', 1, r.MAX_CONFIG + 1),
                     r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(2, b'abc')):
            left, right = socket.socketpair()
            with left, right:
                left.sendall(wire)
                with self.assertRaises(r.ProtocolError):
                    r.Receiver(TOKEN, Sink).receive(right)

    def test_timestamps_and_reset(self):
        def packet(pts, dts, generation=1):
            return pack(2, struct.pack('>Qqq', generation, pts, dts) + frame())
        prefix = r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1))
        for payload in (packet(r.UNKNOWN_TS, 0), packet(2, 5) + packet(1, 6),
                        packet(2, 5) + packet(3, r.UNKNOWN_TS) + packet(4, 4)):
            sinks = []
            def factory():
                sink = Sink()
                sinks.append(sink)
                return sink
            left, right = socket.socketpair()
            with left, right:
                left.sendall(prefix + payload)
                with self.assertRaises(r.ProtocolError):
                    r.Receiver(TOKEN, factory).receive(right)
            self.assertTrue(all(s.closed for s in sinks))
        sinks = []
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        left, right = socket.socketpair()
        with left, right:
            left.sendall(prefix + packet(100, 100) + pack(3, struct.pack('>Q', 2)) + packet(1, 1, 2) + pack(4))
            r.Receiver(TOKEN, factory).receive(right)
        self.assertEqual(len(sinks), 2)
        self.assertTrue(all(s.closed for s in sinks))

    def test_output_requires_explicit_sink(self):
        with self.assertRaisesRegex(ValueError, 'explicit test sink'):
            r.Receiver(TOKEN)

    def test_generation_rejection_and_ack_after_close(self):
        prefix = r.MAGIC + pack(1, json.dumps(CFG).encode())
        reset = lambda n: pack(3, struct.pack('>Q', n))
        packet = lambda n: pack(2, struct.pack('>Qqq', n, 0, 0) + frame())
        for body in (packet(1), reset(0), reset(2), reset(1) + reset(1),
                     reset(1) + reset(3), reset(1) + reset(2) + packet(1)):
            left, right = socket.socketpair()
            with self.subTest(body=body), left, right:
                left.sendall(prefix + body)
                with self.assertRaises(r.ProtocolError):
                    r.Receiver(TOKEN, Sink).receive(right)

        sinks = []
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        left, right = socket.socketpair()
        errors = []
        def run():
            try:
                r.Receiver(TOKEN, factory).receive(right)
            except Exception as exc:
                errors.append(exc)
        with left, right:
            thread = threading.Thread(target=run)
            thread.start()
            left.sendall(prefix + reset(1))
            self.assertEqual(r.read_exact(left, 13), pack(5, struct.pack('>Q', 1)))
            left.sendall(packet(1) + reset(2))
            self.assertEqual(r.read_exact(left, 13), pack(5, struct.pack('>Q', 2)))
            self.assertEqual(len(sinks), 1)
            self.assertTrue(sinks[0].closed)
            left.sendall(pack(4))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/ffprobe unavailable')
    def test_six_channel_ac3_decode_order(self):
        # Independent tagged tones in sequential windows, including low-frequency LFE.
        # Decode without an -ac or channel-layout conversion and measure actual PCM.
        rate, window = 48000, 24000
        pcm = bytearray()
        for channel in range(6):
            frequency = 70 if channel == 3 else 440
            for sample in range(window):
                values = [0.0] * 6
                values[channel] = 0.45 * math.sin(2 * math.pi * frequency * sample / rate)
                pcm.extend(struct.pack('<6f', *values))
        encoded = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'f32le', '-ar', str(rate),
                                  '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3',
                                  '-b:a', '448k', '-f', 'ac3', 'pipe:1'], input=pcm,
                                 capture_output=True, check=True, timeout=30).stdout
        self.assertGreater(len(encoded), 0)
        r.validate_ac3(encoded)
        probe = subprocess.run(['ffprobe', '-v', 'error', '-f', 'ac3', '-show_entries',
                                'stream=sample_rate,channels,channel_layout', '-of', 'json', 'pipe:0'],
                               input=encoded, capture_output=True, check=True, timeout=30)
        info = json.loads(probe.stdout)['streams'][0]
        self.assertEqual((info['sample_rate'], info['channels'], info['channel_layout']),
                         ('48000', 6, '5.1(side)'))
        decoded = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'ac3', '-i', 'pipe:0',
                                  '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                                 input=encoded, capture_output=True, check=True, timeout=30).stdout
        self.assertGreaterEqual(len(decoded), 6 * window * 6 * 4)
        for channel in range(6):
            # Middle 250 ms avoids codec delay and transition bleed.
            start = channel * window + 6000
            end = channel * window + 18000
            energies = [0.0] * 6
            for values in struct.iter_unpack('<6f', decoded[start * 24:end * 24]):
                for index, value in enumerate(values):
                    energies[index] += value * value
            self.assertGreater(energies[channel], 10.0, (channel, energies))
            self.assertGreater(energies[channel], 20 * max(energies[:channel] + energies[channel + 1:]),
                               (channel, energies))

    def test_stop_unblocks_receive(self):
        ready = threading.Event()
        def factory():
            ready.set()
            return Sink()
        recv = r.Receiver(TOKEN, factory)
        left, right = socket.socketpair()
        errors = []
        def run():
            try:
                recv.receive(right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right:
            thread = threading.Thread(target=run)
            thread.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) +
                         pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            self.assertTrue(ready.wait(2))
            recv.stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
