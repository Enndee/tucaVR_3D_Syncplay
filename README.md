<div align="center">

# tucaVR 3D Syncplay

**Synchronized stereoscopic 3D movie playback for multiple Meta Quest 3 headsets over LAN, with 5.1 surround sound from your Windows PC / AVR.**

[![Upstream](https://img.shields.io/badge/based%20on-BGLuis%2FtucaVR-blue)](https://github.com/BGLuis/tucaVR)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Quest%203%20%2B%20Windows-informational)](#quick-start)

</div>

**tucaVR 3D Syncplay** extends the open-source [tucaVR](https://github.com/BGLuis/tucaVR) VR media player with a lightweight Windows sync server so one, two, or more Meta Quest 3 / Quest 3s headsets can watch 3D movies (SBS / Over-Under, up to 4K 90 fps) **in tight sync** while a single **5.1 surround audio track** plays through your home-theater AVR connected to the Windows server.

---

## Key Features

- **Multi-Headset Synchronized Playback** — Automatically detects 1, 2, or more connected headsets. Play, pause, seek, stop, and switch audio tracks from any headset and every connected headset follows in sync.
- **Streaming Mode (default) & Preload Mode** — Streams huge 4K 3D files (tested on 35–98 GB `Avatar`, `Aquaman`, `Pacific Rim Uprising`, `Warcraft`, and `Dune`) directly over HTTP range requests with post-seek timeline alignment and fast catch-up; Preload mode remains available as an option.
- **5.1 Surround Output on Windows** — Automatically detects your Windows default 6-channel WASAPI output device (e.g., Denon AVR over HDMI) and keeps it aligned with playback position, pauses, seeks, and calibrated delay.
- **Automatic Acoustic Delay Calibration** — One-button **Auto Calibrate** plays orthogonal 1→6 kHz / 6→1 kHz chirps sequentially per headset, temporarily boosts headset volume to 70%, measures the speaker-to-headset offset with the Quest microphone, **auto-saves** each headset's delay independently, restores volume, and returns to the movie in its previous playback mode.
- **Live Sync Tuning** — Compact `−10 ms` / `Audio Delay` / `+10 ms` bar during movie playback plus full-screen **Sound Sync Test** with right-joystick adjustment.
- **Zero-Config LAN Discovery & Auto-Reconnect** — Headsets automatically find and connect to the server on the local network (UDP discovery + TCP HTTP) and automatically rejoin if the server restarts.
- **Frame-Rate Adaptation** — Automatically adapts Quest 3 refresh rate to match source video FPS (60 / 72 / 90 Hz) for smooth playback.
- **Minimal Windows GUI Server** — Folder browser, auto-start checkbox, and Start/Stop buttons; ships as a standalone Windows `.exe`.

---

## Architecture

```mermaid
flowchart LR
    M["Local 3D Movie Library<br/>(PC / NAS folder)"] --> S["Windows Sync Server<br/>(shared_server/gui.py → .exe)"]
    S -- "HTTP Range + Sync API (TCP 18775)<br/>LAN Discovery (UDP 18776)" --> H1["Meta Quest 3 (H1)<br/>tucaVR APK"]
    S -- "HTTP Range + Sync API" --> H2["Meta Quest 3 (H2)<br/>tucaVR APK"]
    S -- "FFmpeg → WASAPI 5.1 PCM" --> AVR["5.1 Home Theater AVR<br/>(Windows Default Audio)"]
    H1 -. "Sound Sync / Auto Calib" .-> S
    H2 -. "Sound Sync / Auto Calib" .-> S
```

- **`shared_server/`** — Python HTTP sync server, UDP LAN discovery, FFmpeg/FFprobe stream selection, WASAPI 5.1 output engine (`streaming_avr_audio.py`, `live_51_sink.py`), Tkinter GUI (`gui.py`), and PyInstaller spec (`tucaVR_3D_Syncplay_Server.spec`).
- **`app/`** — Android/Kotlin shell, VR UI panels, server auto-discovery/client, playback controls, calibration overlay, and `AutoDelayCalibrator`.
- **`native/`** — C++20 OpenXR + Vulkan (default) / GLES rendering layer and JNI bridge.
- **`rust/`** — Cross-compiled `aarch64-linux-android` demux/decode/audio/network engine (`ffmpeg-next`, `MediaCodec`, Oboe, `route_mute`, `encoded_audio_export`).
- **`calibration/`** — Sync test clip and generation scripts.

---

## Quick Start

Grab the latest binaries from the [**Releases**](https://github.com/Enndee/tucaVR_3D_Syncplay/releases) page:

- `tucaVR-3D-Syncplay-Server.exe` — Windows server GUI
- `tucaVR-3D-Syncplay-v0.6.66-code676.apk` — Meta Quest 3 / Quest 3s player APK

### 1. Windows Server Setup

1. Install **FFmpeg** (provides `ffmpeg` and `ffprobe` for audio probing and 5.1 decoding):
   ```powershell
   winget install Gyan.FFmpeg
   ```
   *(Alternatively, place `ffmpeg.exe` and `ffprobe.exe` in the same directory as `tucaVR-3D-Syncplay-Server.exe`.)*
2. Set your 5.1 AVR / HDMI device as the **Windows default output device** and configure **5.1 channels** in Windows Sound Settings.
3. Run `tucaVR-3D-Syncplay-Server.exe`, click **Add folder** to share your 3D movie library, optionally check **Start server automatically**, and click **Start server**.
4. Allow the app through Windows Firewall on your **private** network (TCP `18775`, UDP `18776`).

### 2. Quest 3 Setup

1. Install the APK on each Quest 3 headset:
   ```powershell
   adb install -r tucaVR-3D-Syncplay-v0.6.66-code676.apk
   ```
   *(or install via SideQuest / Meta Quest Developer Hub).*
2. Launch **tucaVR** on each headset. It automatically discovers and connects to your running server.
3. Select a 3D movie from the library.
4. *(Recommended once per headset)* Open **Sound Sync Test** → **Auto Calibrate** to automatically measure and save each headset's delay relative to your AVR speakers.

> **Security Note:** LAN HTTP traffic is unencrypted and designed strictly for a trusted private home network. Do not expose port `18775` to the public internet.

---

## Building from Source

### Windows Server (`.exe`)

Requires Python 3.11+ with `tkinter`, `sounddevice`, `cffi`, and `pyinstaller`:

```powershell
pip install -r shared_server/requirements.txt pyinstaller
pyinstaller --clean --noconfirm shared_server/tucaVR_3D_Syncplay_Server.spec
```

Run server unit tests:

```powershell
python -m unittest discover -s shared_server -p 'test_calibration*.py' -v
python -m unittest discover -s shared_server -p 'test_server.py' -v
```

### Quest 3 Player (`.apk`)

The Android/Rust/C++ build matches upstream `tucaVR` (see [`docs/SHARED-SERVER.md`](docs/SHARED-SERVER.md) and [`docs/WINDOWS-SYNC.md`](docs/WINDOWS-SYNC.md) for sync architecture details). Build using Docker (recommended) or host Rust + NDK `26.3.11579264`:

```sh
./gradlew :app:assembleDebug \
  -PappVersionName=0.6.66 \
  -PappVersionCode=676 \
  -PinternalSidecarId=q1beta
```

Run Kotlin JVM unit tests for the sync layer:

```sh
./gradlew :app:testDebugUnitTest --tests 'com.tucavr.sync.*'
```

---

## Credits & License

This project builds on [**tucaVR**](https://github.com/BGLuis/tucaVR) by **Luis Henrique** and contributors.
Released under the [**MIT License**](LICENSE).
