"""Host-only check of timestamp propagation through an FFmpeg NUT decode path.

This does not exercise LiveAc3Sink's raw-AC-3 stdin or prove a live endpoint
clock. It verifies that the tested FFmpeg build can preserve timestamps when
compressed AC-3 packets are explicitly muxed with timestamps before decoding.
"""
from fractions import Fraction
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from output_51_test import make_test_pcm
from quest_audio_receiver import BITRATES, validate_ac3


class TimestampedFfmpegPathTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'ffmpeg and ffprobe are required')
    def test_nut_decode_preserves_assigned_ac3_packet_pts_on_audio_frames(self):
        ffmpeg = shutil.which('ffmpeg')
        ffprobe = shutil.which('ffprobe')
        encoded = subprocess.run(
            [ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000',
             '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3',
             '-f', 'ac3', 'pipe:1'],
            input=make_test_pcm(), capture_output=True, check=True, timeout=20).stdout
        encoded_frames = validate_ac3(encoded)
        self.assertEqual(encoded_frames, 47)

        frame_sizes = []
        cursor = 0
        while cursor < len(encoded):
            size = BITRATES[(encoded[cursor + 4] & 63) // 2] * 4
            frame_sizes.append(size)
            cursor += size
        self.assertEqual(len(frame_sizes), encoded_frames)
        split_at = sum(frame_sizes[:23])
        self.assertEqual(validate_ac3(encoded[:split_at]), 23)
        self.assertEqual(validate_ac3(encoded[split_at:]), 24)

        def probe(path, *entries):
            result = subprocess.run(
                [ffprobe, '-v', 'error', '-select_streams', 'a:0', *entries,
                 '-of', 'json', str(path)],
                capture_output=True, check=True, timeout=20)
            return json.loads(result.stdout)

        with tempfile.TemporaryDirectory(prefix='q3_timestamped_ac3_') as directory:
            stamped = Path(directory) / 'stamped.nut'
            decoded = Path(directory) / 'decoded.nut'
            first_part = Path(directory) / 'part1.ac3'
            second_part = Path(directory) / 'part2.ac3'
            concat_list = Path(directory) / 'segments.ffconcat'
            first_part.write_bytes(encoded[:split_at])
            second_part.write_bytes(encoded[split_at:])

            # The concat demuxer starts part 2 at the declared 2 s boundary,
            # creating a timestamp gap after 23 contiguous AC-3 syncframes.
            concat_list.write_text(
                'ffconcat version 1.0\n'
                + 'file ' + first_part.as_posix() + '\n'
                + 'option f ac3\n'
                + 'duration 2.0\n'
                + 'file ' + second_part.as_posix() + '\n'
                + 'option f ac3\n',
                encoding='utf-8')
            subprocess.run(
                [ffmpeg, '-v', 'error', '-f', 'concat', '-safe', '0', '-i',
                 str(concat_list), '-map', '0:a:0', '-c:a', 'copy', '-f', 'nut',
                 str(stamped)],
                capture_output=True, check=True, timeout=20)

            input_probe = probe(
                stamped, '-show_streams', '-show_packets', '-show_entries',
                'stream=time_base:packet=pts,dts')
            input_streams = input_probe.get('streams', [])
            input_packets = input_probe.get('packets', [])
            self.assertEqual(len(input_streams), 1)
            self.assertEqual(len(input_packets), encoded_frames)
            input_time_base = Fraction(input_streams[0]['time_base'])
            input_pts = [int(packet['pts']) for packet in input_packets]
            self.assertTrue(all(right > left for left, right in zip(input_pts, input_pts[1:])))
            input_pts_seconds = [Fraction(pts) * input_time_base for pts in input_pts]
            self.assertTrue(all(right > left for left, right in zip(input_pts_seconds, input_pts_seconds[1:])))
            self.assertGreater(input_pts_seconds[23] - input_pts_seconds[22],
                               Fraction(1, 2), 'compressed packet fixture lacks its intended PTS gap')

            subprocess.run(
                [ffmpeg, '-v', 'error', '-i', str(stamped), '-map', '0:a:0',
                 '-c:a', 'pcm_f32le', '-f', 'nut', str(decoded)],
                capture_output=True, check=True, timeout=20)
            output_probe = probe(
                decoded, '-show_streams', '-show_frames', '-show_entries',
                'stream=time_base,sample_rate:frame=pts,best_effort_timestamp,nb_samples')
            output_streams = output_probe.get('streams', [])
            output_frames = output_probe.get('frames', [])
            self.assertEqual(len(output_streams), 1)
            self.assertEqual(len(output_frames), encoded_frames)
            output_time_base = Fraction(output_streams[0]['time_base'])
            output_pts = [int(frame.get('best_effort_timestamp', frame['pts']))
                          for frame in output_frames]
            self.assertEqual(
                [Fraction(pts) * input_time_base for pts in input_pts],
                [Fraction(pts) * output_time_base for pts in output_pts],
            )
            output_pts_seconds = [Fraction(pts) * output_time_base for pts in output_pts]
            output_deltas = [right - left
                             for left, right in zip(output_pts_seconds, output_pts_seconds[1:])]
            input_deltas = [right - left
                            for left, right in zip(input_pts_seconds, input_pts_seconds[1:])]
            self.assertEqual(input_deltas, output_deltas)
            self.assertGreater(output_deltas[22], Fraction(1, 2),
                               'decoded frames did not retain the compressed packet PTS gap')
            self.assertEqual([int(frame['nb_samples']) for frame in output_frames],
                             [1536] * encoded_frames)
            self.assertEqual(output_streams[0]['sample_rate'], '48000')


if __name__ == '__main__':
    unittest.main()