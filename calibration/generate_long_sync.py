"""Create a longer calibration clip from the original five-second reference.

Warning: full-frame flashes and sound pulses. Start with equipment volume low.
Requires FFmpeg; no claim of physical display/audio synchronization.
"""
import argparse
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).parent
DEFAULT_INPUT = ROOT / "generated" / "sync_reference.mkv"
DEFAULT_OUTPUT = ROOT / "generated" / "sync_calibration_60s.mkv"


def generate(source=DEFAULT_INPUT, output=DEFAULT_OUTPUT):
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output:
        raise ValueError("input and output must be different")
    if not source.is_file():
        raise FileNotFoundError(f"Generate the five-second reference first: {source}")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        video, audio = temp / "video.yuv", temp / "audio.pcm"
        for path, mapping, fmt, extra in (
            (video, "0:v:0", "rawvideo", ["-pix_fmt", "yuv420p"]),
            (audio, "0:a:0", "s16le", ["-acodec", "pcm_s16le"]),
        ):
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-map", mapping,
                                  *extra, "-f", fmt, "-"], check=True, capture_output=True).stdout
            expected = 320 * 180 * 3 // 2 * 300 if mapping == "0:v:0" else 48000 * 5 * 4
            if len(raw) != expected:
                raise ValueError("input must be the original 320x180, 60 fps, 5-second stereo PCM reference")
            with path.open("wb") as f:
                for _ in range(12):
                    f.write(raw)
        subprocess.run([
            "ffmpeg", "-v", "error", "-n", "-f", "rawvideo", "-pixel_format", "yuv420p",
            "-video_size", "320x180", "-framerate", "60", "-i", str(video),
            "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", str(audio),
            "-c:v", "libx264", "-profile:v", "baseline", "-bf", "0", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", str(output),
        ], check=True)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    print(generate(args.input, args.output))