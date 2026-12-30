"""Generate a discrete 5.1(side) AC-3 speaker-ID & HOU stereo test fixture.

Each segment places audio strictly in one channel (FL, FR, FC, LFE, SL, SR)
while keeping the other five channels exact zero. Speech prompts are generated
with Windows System.Speech (offline, no network) and combined with a controlled
100 ms sync beep (1 kHz) on full-range channels or 55 Hz low-frequency bursts
on LFE. Visuals render Half-Over-Under (HOU) frames with active-speaker labels
and clear top/bottom eye markers.

Usage:
    ..\\.conda\\python.exe make_51_channel_id_fixture.py --out E:\\3DSyncplayer-Q1beta-v83-physical-qc\\ChannelID.5.1.HOU.Testfile.mp4
"""

import argparse
import array
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile
import wave


SAMPLE_RATE = 48_000
LEAD_SECONDS = 1.0
SEG_SECONDS = 4.0
TAIL_SECONDS = 1.0
TOTAL_SECONDS = LEAD_SECONDS + 6 * SEG_SECONDS + TAIL_SECONDS

# Exact FFmpeg / AC-3 5.1(side) channel order: FL, FR, FC, LFE, SL, SR.
CHANNELS = [
    ("FL", 0, "Front Left", "front_left", (60, 220, 120)),
    ("FR", 1, "Front Right", "front_right", (80, 180, 255)),
    ("FC", 2, "Center", "center", (255, 220, 70)),
    ("LFE", 3, "Subwoofer LFE", "lfe", (255, 110, 60)),
    ("SL", 4, "Surround Left", "surround_left", (200, 120, 255)),
    ("SR", 5, "Surround Right", "surround_right", (255, 120, 200)),
]


def _synth_tts_wav(text: str, out_wav: Path, voice_hint: str = "Zira") -> None:
    ps = f"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = $s.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Name -like '*{voice_hint}*' }} | Select-Object -First 1
if ($v) {{ $s.SelectVoice($v.VoiceInfo.Name) }}
$s.Rate = 0
$s.SetOutputToWaveFile('{str(out_wav).replace("'", "''")}')
$s.Speak('{text.replace("'", "''")}')
$s.Dispose()
"""
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _read_wav_resampled_mono(wav_path: Path, target_sr: int = SAMPLE_RATE) -> list[float]:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise RuntimeError(f"Expected 16-bit PCM WAV from TTS, got {sw * 8}-bit")
    samples = array.array("h")
    samples.frombytes(raw)
    if ch > 1:
        mono = [
            sum(samples[i : i + ch]) / (ch * 32768.0)
            for i in range(0, len(samples), ch)
        ]
    else:
        mono = [s / 32768.0 for s in samples]
    if sr != target_sr and mono:
        n_out = int(round(len(mono) * target_sr / sr))
        scale = len(mono) / float(n_out)
        out = []
        last = len(mono) - 1
        for i in range(n_out):
            pos = i * scale
            lo = int(pos)
            hi = min(lo + 1, last)
            frac = pos - lo
            out.append(mono[lo] * (1.0 - frac) + mono[hi] * frac)
        return out
    return mono


def _tone(freq_hz: float, dur_s: float, peak: float, fade_s: float = 0.01) -> list[float]:
    n = int(round(dur_s * SAMPLE_RATE))
    fade_n = min(n // 2, int(round(fade_s * SAMPLE_RATE)))
    two_pi_f = 2.0 * math.pi * freq_hz / SAMPLE_RATE
    out = []
    for i in range(n):
        env = 1.0
        if fade_n > 0:
            if i < fade_n:
                env = i / float(fade_n)
            elif i >= n - fade_n:
                env = (n - 1 - i) / float(fade_n)
        out.append(math.sin(two_pi_f * i) * peak * env)
    return out


def build_audio_wav(out_wav: Path, tmp_dir: Path) -> None:
    total_samples = int(round(TOTAL_SECONDS * SAMPLE_RATE))
    # Six separate channel arrays keep isolation trivial and exact.
    ch_bufs = [array.array("f", [0.0]) * total_samples for _ in range(6)]

    beep = _tone(1000.0, 0.12, peak=0.22, fade_s=0.008)
    lfe_burst = _tone(55.0, 0.55, peak=0.32, fade_s=0.04)

    for idx, (label, ch_idx, spoken, slug, _rgb) in enumerate(CHANNELS):
        start_s = LEAD_SECONDS + idx * SEG_SECONDS
        start_i = int(round(start_s * SAMPLE_RATE))
        buf = ch_bufs[ch_idx]

        if label == "LFE":
            # Three clean low-frequency pulses solely in LFE so AVR crossovers pass them cleanly.
            for offset_s in (0.10, 1.20, 2.30):
                p = start_i + int(round(offset_s * SAMPLE_RATE))
                for k, v in enumerate(lfe_burst):
                    if p + k < total_samples:
                        buf[p + k] += v
        else:
            # Visual flash + crisp 1 kHz sync beep at +0.00 s, then spoken ID at +0.35 s and +2.05 s.
            for k, v in enumerate(beep):
                if start_i + k < total_samples:
                    buf[start_i + k] += v
            tts_wav = tmp_dir / f"{slug}.wav"
            _synth_tts_wav(spoken, tts_wav)
            voice = _read_wav_resampled_mono(tts_wav)
            peak = max((abs(v) for v in voice), default=1.0)
            gain = (0.28 / peak) if peak > 0 else 1.0
            seg_limit = int(round((start_s + SEG_SECONDS - 0.15) * SAMPLE_RATE))
            for offset_s in (0.35, 2.05):
                p = start_i + int(round(offset_s * SAMPLE_RATE))
                end = min(total_samples, seg_limit, p + len(voice))
                for i in range(p, end):
                    buf[i] += voice[i - p] * gain

    # Interleave to 16-bit signed PCM WAV with hard safety clip guard.
    pcm16 = array.array("h", [0]) * (total_samples * 6)
    for ch_idx in range(6):
        buf = ch_bufs[ch_idx]
        for i in range(total_samples):
            v = buf[i]
            if v > 0.9:
                v = 0.9
            elif v < -0.9:
                v = -0.9
            pcm16[i * 6 + ch_idx] = int(v * 32767.0)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(6)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())


def build_video_and_mux(wav_path: Path, out_mp4: Path, width: int, height: int, fps: int) -> None:
    half_h = height // 2
    font = "C\\:/Windows/Fonts/arialbd.ttf"
    draw_filters = [
        f"drawbox=x=0:y={half_h - 2}:w={width}:h=4:color=white@0.8:t=fill",
    ]
    # Static eye labels for top (left eye) and bottom (right eye) HOU verification.
    draw_filters.append(
        f"drawtext=fontfile='{font}':text='TOP  (LEFT EYE)':fontcolor=white:fontsize=56:x=80:y=60"
    )
    draw_filters.append(
        f"drawtext=fontfile='{font}':text='BOTTOM  (RIGHT EYE)':fontcolor=white:fontsize=56:x=80:y={half_h + 60}"
    )
    # Initial lead-in label.
    draw_filters.append(
        f"drawtext=fontfile='{font}':text='5.1 CHANNEL CHECK  -  READY':fontcolor=yellow:fontsize=72:"
        f"x=(w-text_w)/2:y={half_h // 2 - 36}:enable='lt(t,{LEAD_SECONDS})'"
    )
    draw_filters.append(
        f"drawtext=fontfile='{font}':text='5.1 CHANNEL CHECK  -  READY':fontcolor=yellow:fontsize=72:"
        f"x=(w-text_w)/2:y={half_h + half_h // 2 - 36}:enable='lt(t,{LEAD_SECONDS})'"
    )

    for idx, (label, _ch_idx, spoken, _slug, rgb) in enumerate(CHANNELS):
        t0 = LEAD_SECONDS + idx * SEG_SECONDS
        t1 = t0 + SEG_SECONDS
        flash_end = t0 + 0.14
        hex_color = f"0x{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
        title = f"{label}  -  {spoken.upper()}"
        sub = "55 Hz SUB BURST" if label == "LFE" else "1 kHz BEEP + VOICE"

        # Top eye & bottom eye banners + brief white flash bar on segment start for A/V sync.
        for y_base in (0, half_h):
            draw_filters.append(
                f"drawbox=x=0:y={y_base}:w={width}:h={half_h}:color={hex_color}@0.30:t=fill:enable='between(t,{t0},{t1})'"
            )
            draw_filters.append(
                f"drawbox=x={width // 2 - 220}:y={y_base + half_h // 2 + 120}:w=440:h=48:color=white:t=fill:enable='between(t,{t0},{flash_end})'"
            )
            draw_filters.append(
                f"drawtext=fontfile='{font}':text='{title}':fontcolor=white:fontsize=110:"
                f"x=(w-text_w)/2:y={y_base + half_h // 2 - 70}:enable='between(t,{t0},{t1})'"
            )
            draw_filters.append(
                f"drawtext=fontfile='{font}':text='{sub}':fontcolor=white@0.85:fontsize=46:"
                f"x=(w-text_w)/2:y={y_base + half_h // 2 + 52}:enable='between(t,{t0},{t1})'"
            )

    tail_t0 = LEAD_SECONDS + 6 * SEG_SECONDS
    for y_base in (0, half_h):
        draw_filters.append(
            f"drawtext=fontfile='{font}':text='DONE':fontcolor=white:fontsize=96:"
            f"x=(w-text_w)/2:y={y_base + half_h // 2 - 48}:enable='gte(t,{tail_t0})'"
        )

    vf = ",".join(draw_filters)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    raw_ac3 = out_mp4.with_suffix(".tmp.ac3")
    raw_vid = out_mp4.with_suffix(".tmp.mp4")
    try:
        # Encode raw AC-3 elementary stream so packet 0 starts at exact PTS/DTS 0 (no MP4 priming shift).
        subprocess.run([
            "ffmpeg", "-y", "-i", str(wav_path),
            "-c:a", "ac3", "-b:a", "640k", "-ar", str(SAMPLE_RATE),
            "-channel_layout", "5.1(side)", str(raw_ac3),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-y",
            "-f", "lavfi",
            "-i", f"color=c=#101824:s={width}x{height}:r={fps}:d={TOTAL_SECONDS}",
            "-vf", vf,
            "-c:v", "libx265", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1",
            "-an", str(raw_vid),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(raw_vid),
            "-i", str(raw_ac3),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c", "copy", "-movflags", "+faststart",
            str(out_mp4),
        ], check=True)
    finally:
        for p in (raw_ac3, raw_vid):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def verify_isolation(out_mp4: Path) -> dict:
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=index,codec_name,codec_type,channels,channel_layout,sample_rate,width,height,r_frame_rate",
            "-of", "json", str(out_mp4),
        ],
        check=True, stdout=subprocess.PIPE, text=True,
    )
    meta = json.loads(probe.stdout)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(out_mp4), "-f", "f32le", "-ac", "6", "-ar", str(SAMPLE_RATE), "-"],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    n_frames = len(raw) // (6 * 4)
    matrix = {}
    for idx, (label, ch_idx, _spoken, _slug, _rgb) in enumerate(CHANNELS):
        s0 = max(0, int(round((LEAD_SECONDS + idx * SEG_SECONDS + 0.05) * SAMPLE_RATE)))
        s1 = min(n_frames, int(round((LEAD_SECONDS + (idx + 1) * SEG_SECONDS - 0.05) * SAMPLE_RATE)))
        sum_sq = [0.0] * 6
        count = max(1, s1 - s0)
        chunk = memoryview(raw)[s0 * 24 : s1 * 24]
        for s in struct.iter_unpack("<6f", chunk):
            for j in range(6):
                sum_sq[j] += s[j] * s[j]
        rms = [math.sqrt(v / count) for v in sum_sq]
        matrix[label] = {CHANNELS[j][0]: round(rms[j], 6) for j in range(6)}
        target = rms[ch_idx]
        leak = max(rms[j] for j in range(6) if j != ch_idx)
        if target < 0.01 or leak > target * 0.02:
            raise RuntimeError(f"Channel isolation failed for {label}: target_rms={target:.5f}, max_leak={leak:.5f}")
    return {"meta": meta, "rms_matrix": matrix}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=30)
    args = parser.parse_args(argv)

    out_mp4 = Path(args.out)
    with tempfile.TemporaryDirectory(prefix="sync51_") as td:
        wav_path = Path(td) / "channels_51.wav"
        build_audio_wav(wav_path, Path(td))
        build_video_and_mux(wav_path, out_mp4, args.width, args.height, args.fps)
    report = verify_isolation(out_mp4)
    print(json.dumps({"out": str(out_mp4), "size_bytes": out_mp4.stat().st_size, **report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
