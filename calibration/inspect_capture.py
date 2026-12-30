"""Inspect a captured flash/pulse recording; report candidates, not calibrated latency."""
import json
import subprocess
import sys

import numpy as np


def run(args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


path = sys.argv[1]
probe = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", path]))
times = np.array([float(f["best_effort_timestamp_time"]) for f in probe["frames"]])
raw = run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0", "-vf", "scale=16:9,format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 9, 16)
if len(frames) != len(times):
    raise RuntimeError("Video frame and timestamp counts differ")
brightness = frames.mean(axis=(1, 2))
differences = np.diff(brightness, prepend=brightness[0])
video_candidates = np.argsort(differences)[-12:][::-1]
audio = run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", "44100", "-f", "f32le", "-"])
samples = np.frombuffer(audio, dtype="<f4")
block = 441
energies = np.sqrt(np.mean(samples[: len(samples) // block * block].reshape(-1, block) ** 2, axis=1))
chosen = []
for idx in np.argsort(energies)[::-1]:
    if all(abs(int(idx) - previous) >= 25 for previous in chosen):
        chosen.append(int(idx))
        if len(chosen) == 12:
            break
print("video frame count:", len(times), "interval min/median/max:", np.min(np.diff(times)), np.median(np.diff(times)), np.max(np.diff(times)))
print("largest positive image brightness changes (timestamp, change, mean):")
for i in video_candidates:
    print(f"{times[i]:.3f} {differences[i]:+.2f} {brightness[i]:.2f}")
print("largest non-adjacent 10ms audio RMS windows (relative to decoded audio start):")
for i in chosen:
    print(f"{i / 100:.3f} {energies[i]:.7f}")