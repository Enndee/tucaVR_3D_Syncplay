import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from calibration.generate_sync import generate as generate_reference
from calibration.generate_long_sync import generate


class LongSyncTest(unittest.TestCase):
    def test_reference_is_repeated_without_overwrite_and_alignment_survives(self):
        self.assertTrue(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            generate_reference(folder)
            output = generate(folder / "sync_reference.mkv", folder / "long.mkv")
            with self.assertRaises(FileExistsError):
                generate(folder / "sync_reference.mkv", output)
            video = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=best_effort_timestamp_time", "-show_frames", "-of", "json", str(output)], check=True, capture_output=True)
            frames = json.loads(video.stdout)["frames"]
            self.assertEqual(len(frames), 3600)
            for loop in range(12):
                for second in (1, 2, 3, 4):
                    index = loop * 300 + second * 60
                    self.assertAlmostEqual(float(frames[index]["best_effort_timestamp_time"]), loop * 5 + second, places=3)
            # Decode the actual picture, not just packet timestamps. Include a
            # black frame at each loop boundary and all 48 expected flashes.
            chosen = "+".join(f"eq(n\\,{loop * 300 + second * 60})"
                              for loop in range(12) for second in range(5))
            pixels = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output), "-vf", f"select={chosen}",
                                     "-fps_mode", "passthrough", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                    check=True, capture_output=True).stdout
            size = 320 * 180
            self.assertEqual(len(pixels), 60 * size)
            for index in range(60):
                mean = sum(pixels[index * size:(index + 1) * size]) / size
                self.assertTrue(mean < 16 if index % 5 == 0 else mean > 200)
            audio = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output), "-map", "0:a:0", "-f", "s16le", "-acodec", "pcm_s16le", "-"], check=True, capture_output=True).stdout
            self.assertEqual(len(audio), 60 * 48000 * 4)
            for loop in range(12):
                for second in (1, 2, 3, 4):
                    sample = (loop * 5 + second) * 48000
                    self.assertEqual(audio[(sample - 1) * 4:sample * 4], bytes(4))
                    self.assertNotEqual(audio[sample * 4:(sample + 1) * 4], bytes(4))


if __name__ == "__main__":
    unittest.main()