import ast
import shutil
import hashlib
import json
from fractions import Fraction
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from output_51_test import make_test_pcm
from q3_ffmpeg_timestamp_lab import (
    RawAc3PcmFifoMapper,
    MappedRawPcmFrame,
    RawAc3GenerationResult,
    TimestampedAc3Record,
    decode_raw_ac3_generation,
    decode_timestamped_ac3_generation,
    project_generation_pcm_timeline,
)
from quest_audio_receiver import BITRATES, ProtocolError, UNKNOWN_TS, validate_ac3


def encoded_fixture(ffmpeg, bitrate=None, pcm=None):
    command = [ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000',
               '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3']
    if bitrate is not None:
        command.extend(('-b:a', bitrate))
    command.extend(('-f', 'ac3', 'pipe:1'))
    return subprocess.run(
        command,
        input=make_test_pcm() if pcm is None else pcm,
        capture_output=True, check=True, timeout=20).stdout


def split_ac3_frames(encoded):
    validate_ac3(encoded)
    frames = []
    position = 0
    while position < len(encoded):
        size = BITRATES[(encoded[position + 4] & 63) // 2] * 4
        frames.append(encoded[position:position + size])
        position += size
    if position != len(encoded):
        raise AssertionError('fixture did not split on a complete AC-3 frame')
    return frames


class TimestampedAc3LabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = shutil.which('ffmpeg')
        cls.ffprobe = shutil.which('ffprobe')

    def test_raw_stdin_decoder_argv_matches_live_sink(self):
        def decoder_argv(path, function_name, class_name=None):
            module = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            if class_name is None:
                method = next((node for node in module.body
                               if isinstance(node, ast.FunctionDef)
                               and node.name == function_name), None)
            else:
                owner = next((node for node in module.body
                              if isinstance(node, ast.ClassDef)
                              and node.name == class_name), None)
                self.assertIsNotNone(owner, f'{class_name} class missing from {path.name}')
                method = next((node for node in owner.body
                               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                               and node.name == function_name), None)
            self.assertIsNotNone(method, f'{function_name} function missing from {path.name}')
            calls = [node for node in ast.walk(method)
                     if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute)
                     and node.func.attr == 'Popen']
            self.assertEqual(len(calls), 1, f'expected one Popen call in {path.name}')
            self.assertTrue(calls[0].args, f'Popen argv missing in {path.name}')
            argv = calls[0].args[0]
            self.assertIsInstance(argv, (ast.List, ast.Tuple),
                                  f'Popen argv must be a static list/tuple in {path.name}')

            normalized = []
            for value in argv.elts:
                if (isinstance(value, ast.Name) and value.id == 'ffmpeg'):
                    normalized.append('<ffmpeg>')
                elif (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                      and value.func.id == 'str' and len(value.args) == 1
                      and isinstance(value.args[0], ast.Name)
                      and value.args[0].id == 'ffmpeg'):
                    normalized.append('<ffmpeg>')
                elif isinstance(value, ast.Constant) and isinstance(value.value, str):
                    normalized.append(value.value)
                else:
                    self.fail(f'unsupported nonliteral decoder argv item in {path.name}')
            return tuple(normalized)

        root = Path(__file__).resolve().parent
        live_argv = decoder_argv(root / 'live_51_sink.py', 'start', 'LiveAc3Sink')
        lab_argv = decoder_argv(root / 'q3_ffmpeg_timestamp_lab.py',
                                'decode_raw_ac3_generation')
        self.assertEqual(live_argv, tuple(lab_argv))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    def test_fifo_capacity_rejection_preserves_rational_gap_for_retry(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        mapper = RawAc3PcmFifoMapper(max_pending_frames=1)
        token = (17, 4)
        first = TimestampedAc3Record(frames[0], *token, 450_001, 2, 90_000)
        second = TimestampedAc3Record(frames[1], *token, 452_881, 2, 90_000)
        mapper.admit_record(first)
        with self.assertRaisesRegex(ValueError, 'pending decoded-frame map'):
            mapper.admit_record(second)
        self.assertEqual(mapper.pending_frames, 1)
        pcm = bytes(1536 * 6 * 4)
        self.assertEqual(mapper.push_pcm_bytes(token, pcm)[0].sample_offset, 0)
        mapper.admit_record(second)
        mapper.mark_input_eof(token)
        mapped, = mapper.push_pcm_bytes(token, pcm)
        self.assertEqual((mapped.input_pts, mapped.sample_offset), (second.pts, 3072))
        mapper.finish_decoder(token)
        self.assertEqual(mapper.mapped_frames, 2)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_timestamped_decode_preserves_cadence_gap_and_sample_offsets(self):
        encoded = encoded_fixture(self.ffmpeg)
        self.assertEqual(validate_ac3(encoded), 47)
        frames = split_ac3_frames(encoded)
        self.assertEqual(len(frames), 47)
        pts = (900_000, 902_880, 911_520, 914_400)
        records = tuple(TimestampedAc3Record(
            data=frames[index], route_epoch=17, generation=4, pts=pts[index],
            time_base_num=1, time_base_den=90_000)
            for index in range(len(pts)))

        with tempfile.TemporaryDirectory(prefix='q3_ffmpeg_timestamp_lab_') as root:
            work_dir = Path(root) / 'generation_4'
            work_dir.mkdir()
            decoded = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)

        self.assertEqual([frame.sample_offset for frame in decoded],
                         [0, 1536, 6144, 7680])
        self.assertEqual([frame.sample_frames for frame in decoded], [1536] * 4)
        self.assertEqual([frame.input_pts for frame in decoded], list(pts))
        self.assertTrue(all(len(frame.raw_pcm_sha256) == 64 for frame in decoded))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_new_generation_gets_a_fresh_sample_origin(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        generations = ((3, 100_000), (4, 900_000))
        results = []
        with tempfile.TemporaryDirectory(prefix='q3_ffmpeg_generation_reset_') as root:
            for generation, first_pts in generations:
                records = tuple(TimestampedAc3Record(
                    data=frames[index], route_epoch=8, generation=generation,
                    pts=first_pts + index * 2_880,
                    time_base_num=1, time_base_den=90_000)
                    for index in range(2))
                work_dir = Path(root) / ('generation_' + str(generation))
                work_dir.mkdir()
                results.append(decode_timestamped_ac3_generation(
                    records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                    work_dir=work_dir))
        self.assertEqual([[frame.sample_offset for frame in batch] for batch in results],
                         [[0, 1536], [0, 1536]])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_multi_syncframe_record_expands_from_packet_pts_and_frame_cadence(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        first_packet_pts = 900_000
        records = [TimestampedAc3Record(
            data=frames[0] + frames[1], route_epoch=12, generation=6,
            pts=first_packet_pts, time_base_num=1, time_base_den=90_000)]
        records.extend(TimestampedAc3Record(
            data=frames[index], route_epoch=12, generation=6,
            pts=first_packet_pts + index * 2_880,
            time_base_num=1, time_base_den=90_000)
            for index in range(2, 23))
        records.append(TimestampedAc3Record(
            data=frames[23] + frames[24], route_epoch=12, generation=6,
            pts=first_packet_pts + 26 * 2_880,
            time_base_num=1, time_base_den=90_000))
        records.extend(TimestampedAc3Record(
            data=frames[index], route_epoch=12, generation=6,
            pts=first_packet_pts + (26 + index - 23) * 2_880,
            time_base_num=1, time_base_den=90_000)
            for index in range(25, 47))
        with tempfile.TemporaryDirectory(prefix='q3_ffmpeg_multi_frame_record_') as root:
            work_dir = Path(root) / 'generation_6'
            work_dir.mkdir()
            decoded = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
        self.assertEqual(len(decoded), 47)
        self.assertEqual([frame.input_pts for frame in decoded[:3]],
                         [900_000, 902_880, 905_760])
        self.assertEqual([frame.input_pts for frame in decoded[-2:]],
                         [900_000 + 48 * 2_880, 900_000 + 49 * 2_880])
        self.assertEqual([frame.sample_offset for frame in decoded[:3]],
                         [0, 1536, 3072])
        self.assertEqual([frame.sample_offset for frame in decoded[22:27]],
                         [22 * 1536, 26 * 1536, 27 * 1536,
                          28 * 1536, 29 * 1536])
        self.assertEqual([frame.sample_offset for frame in decoded[-2:]],
                         [48 * 1536, 49 * 1536])
        self.assertEqual(len({frame.raw_pcm_sha256 for frame in decoded}), 47)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_timestamped_nut_pcm_matches_raw_stdin_pcm_frames_for_fixture(self):
        encoded = encoded_fixture(self.ffmpeg)
        frames = split_ac3_frames(encoded)
        time_base_num, time_base_den = 1, 90_000
        first_pts = 900_000
        sample_offsets = [index * 1536 for index in range(23)]
        sample_offsets.extend((26 + index) * 1536 for index in range(24))
        records = tuple(TimestampedAc3Record(
            data=frame, route_epoch=21, generation=9,
            pts=first_pts + offset * time_base_den // 48_000,
            time_base_num=time_base_num, time_base_den=time_base_den)
            for frame, offset in zip(frames, sample_offsets))
        with tempfile.TemporaryDirectory(prefix='q3_raw_pcm_correspondence_') as root:
            work_dir = Path(root) / 'generation_9'
            work_dir.mkdir()
            timestamped_frames = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            raw = subprocess.run(
                [self.ffmpeg, '-v', 'error', '-xerror', '-f', 'ac3', '-i',
                 'pipe:0', '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                input=encoded, capture_output=True, check=True, timeout=30)
            with open(work_dir / 'decoded.nut', 'rb') as decoded_file:
                result = subprocess.run(
                    [self.ffmpeg, '-v', 'error', '-xerror', '-i', 'pipe:0',
                     '-map', '0:a:0', '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                    stdin=decoded_file, capture_output=True, check=True, timeout=30)

        self.assertEqual(len(timestamped_frames), 47)
        self.assertEqual(len(raw.stdout), 47 * 1536 * 24)
        self.assertEqual(len(result.stdout), len(raw.stdout))
        self.assertEqual(
            [frame.raw_pcm_sha256 for frame in timestamped_frames],
            [hashlib.sha256(raw.stdout[index * 1536 * 24:(index + 1) * 1536 * 24]).hexdigest()
             for index in range(47)])
        self.assertEqual([frame.sample_offset for frame in timestamped_frames],
                         sample_offsets)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_raw_decoder_fifo_mapping_accounts_for_pre_eof_and_eof_flush(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        offsets = [index * 1536 for index in range(23)]
        offsets.extend((26 + index) * 1536 for index in range(24))
        first_pts = 900_000
        records = []
        # Exercise multi-syncframe TQA2 records on both sides of a media gap.
        groups = ((0, 2), (2, 23), (23, 25), (25, 47))
        for start, end in groups:
            records.append(TimestampedAc3Record(
                data=b''.join(frames[start:end]), route_epoch=31, generation=12,
                pts=first_pts + offsets[start] * 90_000 // 48_000,
                time_base_num=1, time_base_den=90_000))
        records = tuple(records)

        with tempfile.TemporaryDirectory(prefix='q3_raw_fifo_mapping_') as root:
            work_dir = Path(root) / 'generation_12'
            work_dir.mkdir()
            expected = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            pre_eof_count, mapped = decode_raw_ac3_generation(
                records, ffmpeg=self.ffmpeg, timeout=20,
                output_quiet_seconds=0.2)

        # This expected split is specific to the generated fixture and installed
        # FFmpeg flags/build; it must not be generalized to arbitrary AC-3 input.
        self.assertEqual(pre_eof_count, 46)
        self.assertEqual(len(mapped), 47)
        self.assertEqual([frame.sample_offset for frame in mapped], offsets)
        self.assertEqual(offsets[23] - (offsets[22] + 1536), 3 * 1536)
        self.assertEqual(len(mapped), 47,
                         'raw PCM FIFO must not invent PCM for the source PTS gap')
        self.assertEqual([frame.input_pts for frame in mapped],
                         [frame.input_pts for frame in expected])
        self.assertEqual([len(frame.pcm) for frame in mapped],
                         [1536 * 6 * 4] * 47)
        self.assertEqual(
            [hashlib.sha256(frame.pcm).hexdigest() for frame in mapped],
            [frame.raw_pcm_sha256 for frame in expected])
        self.assertEqual({frame.route_epoch for frame in mapped}, {31})
        self.assertEqual({frame.generation for frame in mapped}, {12})

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_raw_decoder_prefix_lengths_expose_fixture_eof_flush_pattern(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        self.assertEqual(len(frames), 47)
        offsets = [index * 1536 for index in range(23)]
        offsets.extend((26 + index) * 1536 for index in range(24))
        first_pts = 1_800_000
        records = tuple(TimestampedAc3Record(
            data=frame, route_epoch=32, generation=13,
            pts=first_pts + offset * 90_000 // 48_000,
            time_base_num=1, time_base_den=90_000)
            for frame, offset in zip(frames, offsets))
        prefix_lengths = (1, 2, 3, 4, 8, 16, 22, 23, 24, 32, 40, 46, 47)

        with tempfile.TemporaryDirectory(prefix='q3_raw_prefix_flush_') as root:
            work_dir = Path(root) / 'timestamped'
            work_dir.mkdir()
            expected = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            observations = []
            for count in prefix_lengths:
                pre_eof_count, mapped = decode_raw_ac3_generation(
                    records[:count], ffmpeg=self.ffmpeg, timeout=20,
                    output_quiet_seconds=0.2)
                self.assertEqual(pre_eof_count, count - 1,
                                 f'fixture prefix {count} pre-EOF count changed')
                self.assertEqual(len(mapped), count,
                                 f'fixture prefix {count} did not flush at EOF')
                self.assertEqual(
                    [frame.sample_offset for frame in mapped], offsets[:count])
                self.assertEqual(
                    [hashlib.sha256(frame.pcm).hexdigest() for frame in mapped],
                    [frame.raw_pcm_sha256 for frame in expected[:count]])
                observations.append((count, pre_eof_count, len(mapped)))

        self.assertEqual(observations,
                         [(count, count - 1, count) for count in prefix_lengths])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_raw_decoder_reset_uses_fresh_pts_origin_and_mapper(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        first = TimestampedAc3Record(
            data=frames[0] + frames[1], route_epoch=33, generation=20,
            pts=900_000, time_base_num=1, time_base_den=90_000)
        reset = TimestampedAc3Record(
            data=frames[0] + frames[1], route_epoch=33, generation=21,
            pts=9_000_000, time_base_num=1, time_base_den=90_000)
        results = []
        with tempfile.TemporaryDirectory(prefix='q3_raw_reset_origin_'):
            for records in ((first,), (reset,)):
                pre_eof_count, mapped = decode_raw_ac3_generation(
                    records, ffmpeg=self.ffmpeg, timeout=20,
                    output_quiet_seconds=0.2)
                self.assertEqual(pre_eof_count, 1)
                self.assertEqual(len(mapped), 2)
                self.assertEqual([frame.sample_offset for frame in mapped],
                                 [0, 1536])
                results.append(mapped)
        self.assertEqual([frame.input_pts for frame in results[0]],
                         [900_000, 902_880])
        self.assertEqual([frame.input_pts for frame in results[1]],
                         [9_000_000, 9_002_880])
        self.assertEqual({frame.generation for frame in results[0]}, {20})
        self.assertEqual({frame.generation for frame in results[1]}, {21})
        self.assertEqual(
            [hashlib.sha256(frame.pcm).hexdigest() for frame in results[0]],
            [hashlib.sha256(frame.pcm).hexdigest() for frame in results[1]])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_raw_fifo_mapping_matches_timestamped_decode_at_alternate_ac3_bitrate(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg, bitrate='192k'))
        self.assertEqual(len(frames), 47)
        offsets = [index * 1536 for index in range(23)]
        offsets.extend((26 + index) * 1536 for index in range(24))
        first_pts = 2_700_000
        records = []
        for start, end in ((0, 2), (2, 23), (23, 25), (25, 47)):
            records.append(TimestampedAc3Record(
                data=b''.join(frames[start:end]), route_epoch=34, generation=14,
                pts=first_pts + offsets[start] * 90_000 // 48_000,
                time_base_num=1, time_base_den=90_000))
        records = tuple(records)

        with tempfile.TemporaryDirectory(prefix='q3_raw_alt_bitrate_') as root:
            work_dir = Path(root) / 'timestamped'
            work_dir.mkdir()
            expected = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            pre_eof_count, mapped = decode_raw_ac3_generation(
                records, ffmpeg=self.ffmpeg, timeout=20,
                output_quiet_seconds=0.2)

        self.assertEqual(pre_eof_count, 46)
        self.assertEqual(len(mapped), 47)
        self.assertEqual([frame.sample_offset for frame in mapped], offsets)
        self.assertEqual(
            [hashlib.sha256(frame.pcm).hexdigest() for frame in mapped],
            [frame.raw_pcm_sha256 for frame in expected])

    def test_gap_projection_inserts_explicit_silence_without_mutating_decoded_frames(self):
        pcm_a = struct.pack('<f', 0.25) * (1536 * 6)
        pcm_b = struct.pack('<f', -0.25) * (1536 * 6)
        decoded = (
            MappedRawPcmFrame(41, 18, 0, 0, pcm_a),
            MappedRawPcmFrame(41, 18, 6_144, 6_144, pcm_b),
        )

        generation = RawAc3GenerationResult(
            pre_eof_frame_count=1, frames=decoded, route_epoch=41,
            generation=18, time_base_num=1, time_base_den=48_000,
            origin_pts=0, input_eof=True, decoder_exit_code=0)
        projected = project_generation_pcm_timeline(generation)

        self.assertEqual(
            [(frame.sample_offset, frame.is_silence, frame.source_input_pts)
             for frame in projected],
            [(0, False, 0), (1536, True, None), (3072, True, None),
             (4608, True, None), (6144, False, 6_144)],
        )
        self.assertEqual(projected[0].pcm, pcm_a)
        self.assertTrue(all(frame.pcm == bytes(1536 * 6 * 4)
                            for frame in projected[1:4]))
        self.assertEqual(projected[-1].pcm, pcm_b)
        self.assertEqual([frame.input_pts for frame in decoded], [0, 6_144])
        self.assertEqual([frame.sample_offset for frame in decoded], [0, 6_144])
        self.assertEqual([frame.pcm for frame in decoded], [pcm_a, pcm_b])

    def test_gap_projection_rejects_missing_origin_overlap_mixed_identity_and_bounds(self):
        pcm = bytes(1536 * 6 * 4)
        valid = MappedRawPcmFrame(41, 18, 0, 0, pcm)
        invalid_batches = (
            (MappedRawPcmFrame(41, 18, 0, 1536, pcm),),
            (valid, MappedRawPcmFrame(41, 18, 1536, 0, pcm)),
            (valid, MappedRawPcmFrame(42, 18, 1536, 1536, pcm)),
            (valid, MappedRawPcmFrame(41, 19, 1536, 1536, pcm)),
        )
        for mapped in invalid_batches:
            result = RawAc3GenerationResult(
                1, mapped, 41, 18, 1, 48_000, 0, True, 0)
            with self.subTest(mapped=mapped), self.assertRaises(ValueError):
                project_generation_pcm_timeline(result)

        with self.assertRaisesRegex(ValueError, 'exceeds its frame bound'):
            project_generation_pcm_timeline(
                RawAc3GenerationResult(
                    1,
                    (valid, MappedRawPcmFrame(41, 18, 6 * 1536, 6 * 1536, pcm)),
                    41, 18, 1, 48_000, 0, True, 0),
                max_output_frames=4)

    def test_gap_projection_requires_successful_eof_and_strict_source_pts(self):
        pcm = bytes(1536 * 6 * 4)
        first = MappedRawPcmFrame(41, 18, 100, 0, pcm)
        second = MappedRawPcmFrame(41, 18, 100, 1536, pcm)
        incomplete = RawAc3GenerationResult(
            1, (first,), 41, 18, 1, 48_000, 100, False, 0)
        failed = RawAc3GenerationResult(
            1, (first,), 41, 18, 1, 48_000, 100, True, 9)
        mixed_identity = RawAc3GenerationResult(
            1, (first,), 42, 18, 1, 48_000, 100, True, 0)
        non_monotonic_pts = RawAc3GenerationResult(
            1, (first, second), 41, 18, 1, 48_000, 100, True, 0)
        impossible_pre_eof_count = RawAc3GenerationResult(
            2, (first,), 41, 18, 1, 48_000, 100, True, 0)
        for result in (incomplete, failed, mixed_identity, non_monotonic_pts,
                       impossible_pre_eof_count):
            with self.subTest(result=result), self.assertRaises(ValueError):
                project_generation_pcm_timeline(result)
        with self.assertRaisesRegex(ValueError, 'completed raw decoder generation'):
            project_generation_pcm_timeline((first,))

        offset_mismatch = RawAc3GenerationResult(
            1,
            (first, MappedRawPcmFrame(41, 18, 100 + 1536, 2 * 1536, pcm)),
            41, 18, 1, 48_000, 100, True, 0)
        with self.assertRaisesRegex(ValueError, 'PTS disagrees'):
            project_generation_pcm_timeline(offset_mismatch)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    def test_raw_decoder_eof_result_projects_gap_as_explicit_silence(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        first_pts = 7_200_000
        records = (
            TimestampedAc3Record(
                frames[0] + frames[1], 42, 19, first_pts, 1, 48_000),
            TimestampedAc3Record(
                frames[2], 42, 19, first_pts + 6 * 1536, 1, 48_000),
        )

        generation = decode_raw_ac3_generation(
            records, ffmpeg=self.ffmpeg, timeout=20,
            output_quiet_seconds=0.2)
        projected = project_generation_pcm_timeline(generation)

        self.assertIs(generation.input_eof, True)
        self.assertEqual(generation.decoder_exit_code, 0)
        self.assertEqual((generation.route_epoch, generation.generation), (42, 19))
        self.assertEqual((generation.time_base_num, generation.time_base_den), (1, 48_000))
        self.assertEqual(generation.origin_pts, first_pts)
        self.assertEqual([frame.sample_offset for frame in generation.frames],
                         [0, 1536, 6 * 1536])
        self.assertEqual([frame.sample_offset for frame in projected],
                         [0, 1536, 2 * 1536, 3 * 1536, 4 * 1536,
                          5 * 1536, 6 * 1536])
        self.assertEqual([frame.is_silence for frame in projected],
                         [False, False, True, True, True, True, False])
        self.assertEqual(projected[0].pcm, generation.frames[0].pcm)
        self.assertEqual(projected[1].pcm, generation.frames[1].pcm)
        self.assertTrue(all(frame.pcm == bytes(1536 * 6 * 4)
                            for frame in projected[2:6]))
        self.assertEqual(projected[-1].pcm, generation.frames[-1].pcm)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_longer_distinct_fixture_raw_fifo_matches_timestamped_with_gap(self):
        long_pcm = make_test_pcm(long_tones=True)[:4 * 48_000 * 6 * 4]
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg, pcm=long_pcm))
        self.assertEqual(len(frames), 125)
        offsets = [index * 1536 + (2 * 1536 if index >= 62 else 0)
                   for index in range(len(frames))]
        first_pts = 3_600_000
        boundaries = (0, 1, 4, 16, 31, 60, 62, 63, 90, len(frames))
        records = tuple(TimestampedAc3Record(
            data=b''.join(frames[start:end]), route_epoch=35, generation=15,
            pts=first_pts + offsets[start] * 90_000 // 48_000,
            time_base_num=1, time_base_den=90_000)
            for start, end in zip(boundaries, boundaries[1:]))

        with tempfile.TemporaryDirectory(prefix='q3_raw_long_fixture_') as root:
            work_dir = Path(root) / 'timestamped'
            work_dir.mkdir()
            expected = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            pre_eof_count, mapped = decode_raw_ac3_generation(
                records, ffmpeg=self.ffmpeg, timeout=20,
                output_quiet_seconds=0.2)

        self.assertEqual(len(expected), 125)
        self.assertLess(pre_eof_count, len(frames))
        self.assertEqual(len(mapped), len(frames))
        self.assertEqual([frame.sample_offset for frame in mapped], offsets)
        self.assertEqual(offsets[62] - (offsets[61] + 1536), 2 * 1536)
        self.assertEqual(
            [hashlib.sha256(frame.pcm).hexdigest() for frame in mapped],
            [frame.raw_pcm_sha256 for frame in expected])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_sample_tick_timestamp_remux_preserves_gap_and_pcm_order(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        first_pts = 4_800_123
        records = (
            TimestampedAc3Record(
                data=frames[0] + frames[1], route_epoch=36, generation=16,
                pts=first_pts, time_base_num=1, time_base_den=48_000),
            TimestampedAc3Record(
                data=frames[2], route_epoch=36, generation=16,
                pts=first_pts + 4 * 1536,
                time_base_num=1, time_base_den=48_000),
        )

        pre_eof_count, mapped = decode_raw_ac3_generation(
            records, ffmpeg=self.ffmpeg, timeout=20,
            output_quiet_seconds=0.2)

        self.assertEqual(pre_eof_count, 2)
        self.assertEqual(len(mapped), 3)
        self.assertEqual([frame.input_pts for frame in mapped],
                         [first_pts, first_pts + 1536, first_pts + 4 * 1536])
        self.assertEqual([frame.sample_offset for frame in mapped],
                         [0, 1536, 4 * 1536])
        self.assertEqual(mapped[2].sample_offset -
                         (mapped[1].sample_offset + 1536),
                         2 * 1536)
        with tempfile.TemporaryDirectory(prefix='q3_sample_tick_time_base_') as root:
            work_dir = Path(root) / 'timestamped'
            work_dir.mkdir()
            expected = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
        self.assertEqual([frame.sample_offset for frame in expected],
                         [0, 1536, 4 * 1536])
        self.assertEqual([frame.output_pts for frame in expected],
                         [0, 1536, 4 * 1536])
        self.assertEqual([frame.raw_pcm_sha256 for frame in expected],
                         [hashlib.sha256(frame.pcm).hexdigest() for frame in mapped])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_resampled_timestamp_remux_preserves_pts_gap_without_pcm_insertion(self):
        frames = split_ac3_frames(encoded_fixture(self.ffmpeg))
        offsets = [index * 1536 for index in range(23)]
        offsets.extend((26 + index) * 1536 for index in range(24))
        first_pts = 5_400_000
        records = tuple(TimestampedAc3Record(
            frame, 37, 17,
            first_pts + offset * 90_000 // 48_000,
            1, 90_000)
            for frame, offset in zip(frames, offsets))

        with tempfile.TemporaryDirectory(prefix='q3_resample_pts_gap_') as root:
            work_dir = Path(root) / 'generation'
            work_dir.mkdir()
            remuxed = decode_timestamped_ac3_generation(
                records, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                work_dir=work_dir)
            remux = work_dir / 'timestamped.nut'

            def decode_at_44100(input_args):
                return subprocess.run(
                    [self.ffmpeg, '-v', 'error', '-xerror', *input_args,
                     '-map', '0:a:0', '-af', 'aresample=44100:async=0',
                     '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                    input=(b''.join(record.data for record in records)
                           if 'pipe:0' in input_args else None),
                    capture_output=True, check=True, timeout=30)

            raw = decode_at_44100(['-f', 'ac3', '-i', 'pipe:0'])
            timestamped = decode_at_44100(['-i', str(remux)])
            decoded_48000 = subprocess.run(
                [self.ffmpeg, '-v', 'error', '-xerror', '-i', str(remux),
                 '-map', '0:a:0', '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                capture_output=True, check=True, timeout=30).stdout
            pcm_only = subprocess.run(
                [self.ffmpeg, '-v', 'error', '-xerror', '-f', 'f32le', '-ar', '48000',
                 '-channel_layout', '5.1(side)', '-i', 'pipe:0',
                 '-af', 'aresample=44100:async=0', '-c:a', 'pcm_f32le',
                 '-f', 'f32le', 'pipe:1'], input=decoded_48000,
                capture_output=True, check=True, timeout=30).stdout
            nut_decode = subprocess.run(
                [self.ffmpeg, '-v', 'error', '-xerror', '-i', str(remux),
                 '-map', '0:a:0', '-af', 'aresample=44100:async=0',
                 '-c:a', 'pcm_f32le', '-f', 'nut', str(work_dir / 'resampled.nut')],
                capture_output=True, check=True, timeout=30)
            probe = subprocess.run(
                [self.ffprobe, '-v', 'error', '-select_streams', 'a:0',
                 '-show_streams', '-show_frames', '-show_entries',
                 'stream=time_base,sample_rate:frame=pts,best_effort_timestamp,nb_samples',
                 '-of', 'json', str(work_dir / 'resampled.nut')],
                capture_output=True, check=True, timeout=30)

        self.assertEqual(len(remuxed), 47)
        self.assertEqual(len(raw.stdout), 66_327 * 6 * 4)
        self.assertEqual(timestamped.stdout, raw.stdout)
        self.assertEqual(len(decoded_48000), len(remuxed) * 1536 * 6 * 4)
        self.assertTrue(pcm_only == timestamped.stdout,
                        'separate PCM resampling differs from combined decode/resample through EOF')
        result = json.loads(probe.stdout)
        stream = result['streams'][0]
        self.assertEqual(stream['sample_rate'], '44100')
        output_base = Fraction(stream['time_base'])
        decoded = result['frames']
        self.assertEqual(sum(int(frame['nb_samples']) for frame in decoded), 66_327)
        sample_positions = [
            Fraction(int(frame.get('best_effort_timestamp', frame.get('pts'))))
            * output_base * 44_100
            for frame in decoded]
        self.assertTrue(all(value.denominator == 1 for value in sample_positions))
        source_pts_delta = offsets[23] - offsets[22]
        expected_pts_delta = Fraction(source_pts_delta * 44_100, 48_000)
        observed_pts_delta = sample_positions[23] - sample_positions[22]
        self.assertLessEqual(abs(observed_pts_delta - expected_pts_delta), 2,
                             'resampled PTS delta differs from rational sample-rate conversion')

    def test_raw_pcm_fifo_mapper_handles_split_stdout_and_generation_fence(self):
        mapper = RawAc3PcmFifoMapper(max_pending_frames=2)
        first = TimestampedAc3Record(
            bytes.fromhex('0b7700000040f1') + bytes(121),
            7, 3, 90_000, 1, 90_000)
        mapper.admit_record(first)
        token = (7, 3)
        pcm = bytes(1536 * 6 * 4)
        self.assertEqual(mapper.push_pcm_bytes(token, pcm[:37]), ())
        completed = mapper.push_pcm_bytes(token, pcm[37:])
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0].sample_offset, 0)
        self.assertEqual(completed[0].input_pts, 90_000)
        self.assertEqual(completed[0].pcm, pcm)
        mapper.mark_input_eof(token)
        mapped = mapper.push_pcm_bytes(token, b'')
        self.assertEqual(mapped, ())
        self.assertEqual(mapper.finish_decoder(token), 1)

        fresh = RawAc3PcmFifoMapper()
        fresh.admit_record(TimestampedAc3Record(
            bytes.fromhex('0b7700000040f1') + bytes(121),
            7, 4, 900_000, 1, 90_000))
        with self.assertRaisesRegex(RuntimeError, 'different decoder generation'):
            fresh.push_pcm_bytes((7, 3), pcm)

    def test_raw_pcm_fifo_mapper_rejects_unmapped_output_and_incomplete_eof(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        token = (2, 5)

        empty = RawAc3PcmFifoMapper()
        empty.admit_record(TimestampedAc3Record(frame, token[0], token[1], 0, 1, 48_000))
        empty.push_pcm_bytes(token, bytes(1536 * 6 * 4))
        with self.assertRaisesRegex(RuntimeError, 'without an admitted'):
            empty.push_pcm_bytes(token, bytes(1536 * 6 * 4))

        missing = RawAc3PcmFifoMapper()
        missing.admit_record(TimestampedAc3Record(
            frame, token[0], token[1], 0, 1, 48_000))
        missing.mark_input_eof(token)
        with self.assertRaisesRegex(RuntimeError, 'unmapped'):
            missing.finish_decoder(token)

        partial = RawAc3PcmFifoMapper()
        partial.admit_record(TimestampedAc3Record(
            frame, token[0], token[1], 0, 1, 48_000))
        partial.push_pcm_bytes(token, bytes(13))
        partial.mark_input_eof(token)
        with self.assertRaisesRegex(RuntimeError, 'partial interleaved PCM'):
            partial.finish_decoder(token)

    def test_raw_pcm_fifo_mapper_enforces_pending_frame_bound(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        mapper = RawAc3PcmFifoMapper(max_pending_frames=1)
        mapper.admit_record(TimestampedAc3Record(
            frame, 5, 8, 0, 1, 48_000))
        with self.assertRaisesRegex(ValueError, 'pending decoded-frame map'):
            mapper.admit_record(TimestampedAc3Record(
                frame, 5, 8, 1_536, 1, 48_000))
        self.assertEqual(mapper.pending_frames, 1)
        self.assertEqual(mapper.mapped_frames, 0)

    def test_mixed_route_generation_or_time_base_is_rejected_before_decode(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        base = TimestampedAc3Record(frame, 1, 1, 0, 1, 48_000)
        invalid_batches = (
            (base, TimestampedAc3Record(frame, 2, 1, 1_536, 1, 48_000)),
            (base, TimestampedAc3Record(frame, 1, 2, 1_536, 1, 48_000)),
            (base, TimestampedAc3Record(frame, 1, 1, 1_536, 1, 90_000)),
            (TimestampedAc3Record(frame * 2, 1, 1, 0, 1, 48_000),
             TimestampedAc3Record(frame, 1, 1, 1_536, 1, 48_000)),
        )
        for records in invalid_batches:
            with self.subTest(records=records), self.assertRaises(ValueError):
                decode_timestamped_ac3_generation(
                    records, ffmpeg='unused', ffprobe='unused', work_dir='unused')

    def test_unknown_or_sample_misaligned_pts_is_rejected(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        unknown = TimestampedAc3Record(frame, 1, 1, UNKNOWN_TS, 1, 48_000)
        misaligned = TimestampedAc3Record(frame, 1, 1, 1, 1, 90_000)
        for record in (unknown, misaligned):
            with self.subTest(record=record), self.assertRaises(ValueError):
                decode_timestamped_ac3_generation(
                    (record,), ffmpeg='unused', ffprobe='unused', work_dir='unused')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    def test_timestamp_lab_input_rejects_non_48khz_ac3_frame_rate_code(self):
        frame = bytearray(split_ac3_frames(encoded_fixture(self.ffmpeg))[0])
        self.assertEqual((frame[4] >> 6) & 3, 0)
        frame[4] = (frame[4] & 0x3f) | 0x40  # AC-3 fscod=1 (44.1 kHz).
        with self.assertRaisesRegex(ProtocolError, 'unsupported AC-3 frame'):
            decode_timestamped_ac3_generation(
                (TimestampedAc3Record(
                    bytes(frame), route_epoch=41, generation=18, pts=0,
                    time_base_num=1, time_base_den=48_000),),
                ffmpeg='unused', ffprobe='unused', work_dir='unused')


if __name__ == '__main__':
    unittest.main()