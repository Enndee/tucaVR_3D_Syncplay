from fractions import Fraction
import struct
import threading
import unittest
import json
import socket

from timestamped_decode_session import (
    DecodeSessionState,
    DecoderGeneration,
    SAMPLE_RATE,
    SAMPLES_PER_AC3_FRAME,
    TimedAc3Packet,
    TimestampedDecodeSession,
)
import quest_audio_receiver as receiver_module
from quest_audio_receiver import StagedReceiver
from test_quest_audio_receiver import CFG, TOKEN, frame as ac3_frame, pack
from timestamped_decode_receiver import TimestampedDecodeReceiverSink
from pyav_timestamped_decoder import (
    PyAvTimestampedDecoder,
    pyav_decoder_factory,
)


def ac3_frame():
    return bytes((0x0B, 0x77, 0, 0, 0, 0, 0xE1)) + bytes(121)


def pcm_frame(value, sample_count):
    return struct.pack('<f', value) * (sample_count * 6)


class FakePlane:
    def __init__(self, value):
        self.value = value

    def __bytes__(self):
        return self.value


class FakePyAvFrame:
    def __init__(self, pts, *, sample_count=SAMPLES_PER_AC3_FRAME,
                 time_base=Fraction(1, SAMPLE_RATE), rate=SAMPLE_RATE,
                 layout='5.1(side)', channels=6, format_name='flt',
                 planar=False, payload=None):
        self.pts = pts
        self.time_base = time_base
        self.sample_rate = rate
        self.samples = sample_count
        self.layout = type('Layout', (), {
            'name': layout,
            'nb_channels': channels,
        })()
        self.format = type('Format', (), {
            'name': format_name,
            'is_planar': planar,
        })()
        if payload is None:
            payload = pcm_frame(0.1, sample_count)
        self.planes = (FakePlane(payload),)


class FakePacket:
    def __init__(self, payload):
        self.payload = payload
        self.pts = None
        self.dts = None
        self.duration = None
        self.time_base = None


class FakeCodecContext:
    def __init__(self):
        self.thread_count = None
        self.pkt_timebase = None
        self.decoded_packets = []
        self.decode_threads = []

    def decode(self, packet):
        self.decode_threads.append(threading.get_ident())
        if packet is None:
            if not self.decoded_packets:
                return []
            last = self.decoded_packets[-1]
            end_pts = last.pts + last.duration
            # PyAV 19.0.2 uses CodecContext.pkt_timebase for frames returned
            # while draining a bare CodecContext with decode(None).
            return [FakePyAvFrame(end_pts, time_base=self.pkt_timebase)]
        self.decoded_packets.append(packet)
        return [FakePyAvFrame(packet.pts, time_base=packet.time_base)]


class FakeAudioResampler:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.flush_calls = 0
        self.frame_calls = 0

    def resample(self, frame):
        if frame is None:
            self.flush_calls += 1
            return []
        self.frame_calls += 1
        return [frame]


class FakeCodecContextFactory:
    def __init__(self, codec):
        self.codec = codec
        self.calls = []

    def create(self, name, mode):
        self.calls.append((name, mode))
        return self.codec


class FakePyAvModule:
    __version__ = '19.0.2'

    def __init__(self):
        self.codec = FakeCodecContext()
        self.CodecContext = FakeCodecContextFactory(self.codec)
        self.Packet = FakePacket
        self.resamplers = []

    def AudioResampler(self, **kwargs):
        result = FakeAudioResampler(**kwargs)
        self.resamplers.append(result)
        return result


class PyAvTimestampedDecoderTests(unittest.TestCase):
    def test_packet_metadata_reaches_pyav_and_decoder_pts_maps_to_pcm(self):
        identity = DecoderGeneration(5, 9)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        source_time_base = Fraction(1, 90_000)
        packet_pts = 17_280
        packet = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=packet_pts,
            dts=-((1 << 63)), time_base_num=source_time_base.numerator,
            time_base_den=source_time_base.denominator)

        frames = tuple(decoder.decode(packet))

        self.assertEqual(av.CodecContext.calls, [('ac3', 'r')])
        self.assertEqual(av.codec.thread_count, 1)
        normalized_time_base = Fraction(1, SAMPLE_RATE)
        self.assertEqual(av.codec.pkt_timebase, normalized_time_base)
        encoded = av.codec.decoded_packets[0]
        normalized_pts = 9_216
        self.assertEqual(encoded.pts, normalized_pts)
        self.assertIsNone(encoded.dts)
        self.assertEqual(encoded.duration, SAMPLES_PER_AC3_FRAME)
        self.assertEqual(encoded.time_base, normalized_time_base)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].identity, identity)
        self.assertEqual(frames[0].pts, normalized_pts)
        self.assertEqual(
            Fraction(frames[0].pts * frames[0].time_base_num,
                      frames[0].time_base_den) * SAMPLE_RATE,
            9_216)
        self.assertEqual(frames[0].sample_count, SAMPLES_PER_AC3_FRAME)
        self.assertEqual(len(frames[0].pcm_f32le), SAMPLES_PER_AC3_FRAME * 6 * 4)
        delayed = tuple(decoder.flush())
        self.assertEqual(len(delayed), 1)
        self.assertEqual(delayed[0].pts, normalized_pts + encoded.duration)
        self.assertEqual(
            Fraction(delayed[0].time_base_num, delayed[0].time_base_den),
            normalized_time_base)
        self.assertEqual(av.resamplers[0].kwargs, {
            'format': 'flt', 'layout': '5.1(side)', 'rate': SAMPLE_RATE, 'threads': 1})

    def test_multiframe_record_is_split_into_exactly_timestamped_ac3_packets(self):
        identity = DecoderGeneration(5, 11)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        source_time_base = Fraction(1, 90_000)
        packet = TimedAc3Packet(
            data=ac3_frame() * 3, identity=identity, pts=9_000, dts=9_000,
            time_base_num=source_time_base.numerator,
            time_base_den=source_time_base.denominator)

        frames = tuple(decoder.decode(packet))

        expected_pts = [4_800, 4_800 + SAMPLES_PER_AC3_FRAME,
                        4_800 + 2 * SAMPLES_PER_AC3_FRAME]
        next_source_pts = 9_000 + 3 * (SAMPLES_PER_AC3_FRAME * 90_000 // SAMPLE_RATE)
        next_packet = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=next_source_pts,
            dts=next_source_pts,
            time_base_num=source_time_base.numerator,
            time_base_den=source_time_base.denominator)
        next_frames = tuple(decoder.decode(next_packet))

        self.assertEqual([x.payload for x in av.codec.decoded_packets],
                         [ac3_frame()] * 4)
        expected_all_pts = expected_pts + [
            expected_pts[-1] + SAMPLES_PER_AC3_FRAME]
        self.assertEqual([x.pts for x in av.codec.decoded_packets], expected_all_pts)
        self.assertEqual([x.dts for x in av.codec.decoded_packets], expected_all_pts)
        self.assertEqual([x.duration for x in av.codec.decoded_packets],
                         [SAMPLES_PER_AC3_FRAME] * 4)
        self.assertEqual([x.time_base for x in av.codec.decoded_packets],
                         [Fraction(1, SAMPLE_RATE)] * 4)
        self.assertEqual([x.pts for x in frames], expected_pts)
        self.assertEqual([x.sample_count for x in frames],
                         [SAMPLES_PER_AC3_FRAME] * 3)
        self.assertEqual(len(next_frames), 1)
        self.assertEqual(next_frames[0].pts,
                         expected_pts[-1] + SAMPLES_PER_AC3_FRAME)

    def test_rejects_mid_generation_compressed_ac3_gap(self):
        identity = DecoderGeneration(5, 13)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        first = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=0, dts=0,
            time_base_num=1, time_base_den=SAMPLE_RATE)
        gap = TimedAc3Packet(
            data=ac3_frame(), identity=identity,
            pts=2 * SAMPLES_PER_AC3_FRAME,
            dts=2 * SAMPLES_PER_AC3_FRAME,
            time_base_num=1, time_base_den=SAMPLE_RATE)

        tuple(decoder.decode(first))
        with self.assertRaisesRegex(ValueError, 'compressed AC-3 input is discontinuous'):
            decoder.decode(gap)

        self.assertEqual(len(av.codec.decoded_packets), 1)

    def test_rejects_discontinuous_decoded_pcm(self):
        identity = DecoderGeneration(5, 14)
        av = FakePyAvModule()

        def decode_with_gap(packet):
            if packet is None:
                return []
            av.codec.decoded_packets.append(packet)
            frame_index = len(av.codec.decoded_packets) - 1
            return [FakePyAvFrame(
                packet.pts + frame_index * SAMPLES_PER_AC3_FRAME,
                time_base=packet.time_base)]

        av.codec.decode = decode_with_gap
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        packets = [TimedAc3Packet(
            data=ac3_frame(), identity=identity,
            pts=index * SAMPLES_PER_AC3_FRAME,
            dts=index * SAMPLES_PER_AC3_FRAME,
            time_base_num=1, time_base_den=SAMPLE_RATE)
            for index in range(2)]

        tuple(decoder.decode(packets[0]))
        with self.assertRaisesRegex(ValueError, 'decoded PCM is discontinuous'):
            tuple(decoder.decode(packets[1]))

        self.assertEqual(len(av.codec.decoded_packets), 2)

    def test_rejects_packet_pts_that_cannot_map_exactly_to_sample_clock(self):
        identity = DecoderGeneration(5, 12)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        packet = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=1, dts=-((1 << 63)),
            time_base_num=1, time_base_den=90_000)

        with self.assertRaisesRegex(ValueError, 'packet PTS.*sample grid'):
            tuple(decoder.decode(packet))
        self.assertEqual(av.codec.decoded_packets, [])

    def test_source_time_base_is_normalized_to_exact_ac3_sample_duration(self):
        identity = DecoderGeneration(5, 10)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        packet = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=0, dts=0,
            time_base_num=1_001, time_base_den=90_000)

        tuple(decoder.decode(packet))

        encoded = av.codec.decoded_packets[0]
        self.assertEqual(encoded.time_base, Fraction(1, SAMPLE_RATE))
        self.assertEqual(av.codec.pkt_timebase, Fraction(1, SAMPLE_RATE))
        self.assertEqual(encoded.duration, SAMPLES_PER_AC3_FRAME)

    def test_session_owner_runs_factory_decode_flush_and_close_on_one_worker(self):
        identity = DecoderGeneration(7, 3)
        av = FakePyAvModule()
        factory_calls = []

        def loader(name):
            factory_calls.append((name, threading.get_ident()))
            if name != 'av':
                raise AssertionError(f'unexpected backend module: {name}')
            return av

        factory = pyav_decoder_factory(identity, av_module_loader=loader)
        self.assertEqual(factory_calls, [], 'PyAV module import must be lazy')
        session = TimestampedDecodeSession(
            identity, origin_pts=0, time_base_num=1,
            time_base_den=SAMPLE_RATE, decoder_factory=factory)
        session.start()
        session.admit(TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=0, dts=0,
            time_base_num=1, time_base_den=SAMPLE_RATE))
        session.finish_input()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        self.assertEqual(len(factory_calls), 1)
        worker_ident = session.worker_ident
        self.assertEqual(factory_calls[0], ('av', worker_ident))
        self.assertEqual(set(av.codec.decode_threads), {worker_ident})
        self.assertEqual(av.resamplers[0].flush_calls, 1)
        first = session.take_output()
        tail = session.take_output()
        self.assertEqual((first.sample_offset, tail.sample_offset),
                         (0, SAMPLES_PER_AC3_FRAME))
        self.assertEqual((first.sample_count, tail.sample_count),
                         (SAMPLES_PER_AC3_FRAME, SAMPLES_PER_AC3_FRAME))

    def test_rejects_mismatched_generation_without_constructing_backend(self):
        identity = DecoderGeneration(4, 2)
        stale = DecoderGeneration(4, 1)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        packet = TimedAc3Packet(
            data=ac3_frame(), identity=stale, pts=0, dts=0,
            time_base_num=1, time_base_den=SAMPLE_RATE)
        with self.assertRaisesRegex(ValueError, 'different PyAV decoder generation'):
            decoder.decode(packet)
        self.assertEqual(av.codec.decoded_packets, [])

    def test_rejects_invalid_pyav_pcm_format_before_session_publication(self):
        identity = DecoderGeneration(4, 3)
        av = FakePyAvModule()
        av.codec.decode = lambda packet: [FakePyAvFrame(
            0, layout='stereo', channels=2)]
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        packet = TimedAc3Packet(
            data=ac3_frame(), identity=identity, pts=0, dts=0,
            time_base_num=1, time_base_den=SAMPLE_RATE)
        with self.assertRaisesRegex(ValueError, 'six-channel 5.1'):
            tuple(decoder.decode(packet))

    def test_decoder_methods_and_close_are_owner_thread_bound(self):
        identity = DecoderGeneration(6, 8)
        av = FakePyAvModule()
        decoder = PyAvTimestampedDecoder(identity, av_module=av)
        errors = []

        def call_close():
            try:
                decoder.close()
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=call_close)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), 'creating worker')
        decoder.close()

    def test_pyav_adapter_contract_composes_with_committed_staged_receiver_end(self):
        # StagedReceiver's test-only TQA2 route accepts initial generation 1 and
        # tears down on RESET; the independent local route epoch is 41.
        identity = DecoderGeneration(41, 1)
        av = FakePyAvModule()
        factory = pyav_decoder_factory(
            identity, av_module_loader=lambda name: av)
        session = TimestampedDecodeSession(
            identity, origin_pts=0, time_base_num=1,
            time_base_den=SAMPLE_RATE, decoder_factory=factory)
        sink_holder = {}
        failures = []

        def make_sink():
            sink = TimestampedDecodeReceiverSink(
                session, route_epoch=identity.route_epoch,
                generation=identity.generation, test_only=True)
            sink_holder['sink'] = sink
            return sink

        receiver = StagedReceiver(
            TOKEN, make_sink, failures.append, test_only=True, drain_on_eos=True)
        receiver.prepare(identity.route_epoch)
        left, right = socket.socketpair()
        errors = []

        def run_receiver():
            try:
                receiver.receive(identity.route_epoch, right)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_receiver, daemon=True)
        worker.start()
        stream_config = dict(CFG, time_base_num=1, time_base_den=SAMPLE_RATE)
        left.sendall(
            receiver_module.MAGIC
            + pack(1, json.dumps(stream_config).encode())
            + pack(3, struct.pack('>Q', identity.generation)))
        self.assertEqual(receiver_module.record(left)[0], 5)
        self.assertTrue(receiver.wait_ready(identity.route_epoch, 2))
        receiver.commit(identity.route_epoch)

        left.sendall(pack(
            2, struct.pack('>Qqq', identity.generation, 0, 0) + ac3_frame()))
        first = session.take_output(timeout=1)
        self.assertIsNotNone(first)
        self.assertEqual(first.sample_offset, 0)
        left.sendall(pack(4))
        worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(failures, [])
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        self.assertEqual(av.codec.decode_threads, [session.worker_ident] * 2)
        self.assertEqual(av.resamplers[0].flush_calls, 1)
        tail = session.take_output()
        self.assertIsNotNone(tail)
        self.assertEqual(tail.sample_offset, SAMPLES_PER_AC3_FRAME)
        self.assertEqual(receiver.state, 'stopped')
        self.assertIsInstance(sink_holder['sink'], TimestampedDecodeReceiverSink)
        left.close()
        right.close()
        worker.join(1)


if __name__ == '__main__':
    unittest.main()
