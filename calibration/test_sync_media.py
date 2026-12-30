import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from calibration.generate_sync import SPEC, generate, pulse


def run(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE).stdout


class SyncMediaTest(unittest.TestCase):
    def test_encoded_media(self):
        self.assertTrue(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe required")
        spec = json.loads(SPEC.read_text(encoding="utf-8"))
        events = spec["events"]
        self.assertEqual([(e["frame"], e["sample"]) for e in events], [(60, 48000), (120, 96000), (180, 144000), (240, 192000)])
        with tempfile.TemporaryDirectory() as temp:
            generate(temp)
            folder = Path(temp)
            mkv = str(folder / "sync_reference.mkv")
            mp4 = str(folder / "sync_video.mp4")
            probe = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", mkv))
            video, audio = probe["streams"]
            self.assertEqual((video["codec_name"], video["profile"], video["pix_fmt"], video["r_frame_rate"]), ("h264", "Constrained Baseline", "yuv420p", "60/1"))
            self.assertEqual((audio["codec_name"], audio["sample_rate"], audio["channels"]), ("pcm_s16le", "48000", 2))
            self.assertEqual(float(video["start_time"]), 0)
            self.assertEqual(float(audio["start_time"]), 0)
            for path in (mkv, mp4):
                frames = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames", "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", path))["frames"]
                self.assertEqual(len(frames), 300)
                for e in events:
                    self.assertEqual(float(frames[e["frame"]]["best_effort_timestamp_time"]), e["time_seconds"])
                decoded = run("ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-")
                size = 320 * 180
                self.assertEqual(len(decoded), size * 300)
                flashes = []
                for i in range(300):
                    frame = decoded[i * size:(i + 1) * size]
                    if sum(frame) / size > 128:
                        flashes.append(i)
                self.assertEqual(flashes, [e["frame"] for e in events])
            decoded = run("ffmpeg", "-v", "error", "-i", mkv, "-map", "0:a:0", "-f", "s16le", "-acodec", "pcm_s16le", "-")
            self.assertEqual(len(decoded), 240000 * 4)
            expected = bytearray(len(decoded))
            for e in events:
                for i in range(480):
                    struct.pack_into("<hh", expected, (e["sample"] + i) * 4, pulse(i), pulse(i))
            self.assertEqual(decoded, expected)
            self.assertLessEqual(max(abs(s[0]) for s in struct.iter_unpack("<h", decoded)), 1024)
            print("Decoded alignment: flash frames 60,120,180,240; first nonzero PCM samples 48000,96000,144000,192000; delta 0 samples")


if __name__ == "__main__":
    unittest.main()