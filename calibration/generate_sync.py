"""Generate original synthetic calibration media. Requires ffmpeg with libx264."""
import argparse
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import wave

SPEC = Path(__file__).with_name("sync_events.json")


def pulse(i):
    # 48 samples/period, integer triangular carrier, with a short envelope.
    phase = i % 48
    triangle = (phase if phase < 12 else 24 - phase if phase < 36 else phase - 48)
    envelope = min(i + 1, 480 - i, 48)
    value = triangle * 1024 * envelope // (12 * 48)
    return 1 if i == 0 else value


def generate(out):
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    v, a = spec["video"], spec["audio"]
    events = spec["events"]
    assert all(e["sample"] * v["fps_num"] == e["frame"] * a["sample_rate"] * v["fps_den"] for e in events)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    samples = bytearray(a["sample_frames"] * 4)
    for event in events:
        for i in range(a["pulse_length_samples"]):
            value = pulse(i)
            struct.pack_into("<hh", samples, (event["sample"] + i) * 4, value, value)
    wav = out / "sync_pcm.wav"
    with wave.open(str(wav), "wb") as w:
        w.setparams((2, 2, a["sample_rate"], 0, "NONE", "not compressed"))
        w.writeframes(samples)
    # Raw limited-range YUV420, uniform full-frame flash: no copyrighted content.
    pixels = v["width"] * v["height"]
    chroma = bytes([128]) * (pixels // 2)
    black = bytes([16]) * pixels + chroma
    white = bytes([235]) * pixels + chroma
    flash = {e["frame"] for e in events}
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "frames.yuv"
        with raw.open("wb") as f:
            for frame in range(v["frame_count"]):
                f.write(white if frame in flash else black)
        mp4 = out / "sync_video.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "yuv420p", "-video_size", f'{v["width"]}x{v["height"]}', "-framerate", "60", "-i", str(raw), "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "medium", "-crf", "18", "-bf", "0", "-pix_fmt", "yuv420p", "-video_track_timescale", "60000", "-movflags", "+faststart", str(mp4)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp4), "-i", str(wav), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "pcm_s16le", str(out / "sync_reference.mkv")], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "generated")
    generate(parser.parse_args().output)