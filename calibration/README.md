# Offline clock calibration

## Quest and PC audio filming experiment

Run `D:\OneDrive\Projekte\3D_Syncplayer\Run_Quest_AV_Test.bat` with one
authorized Quest attached over USB and the existing `com.syncplayer.quest` app
installed. If more than one ADB device is present, run the batch file from a
terminal with `--serial <Quest-serial>`. The script starts a loopback-only
server, temporarily sets a headset URL override and ADB reverse on port 18771,
and launches the existing app. It refuses to replace an existing reverse
mapping and attempts to restore the override and remove its own mapping on exit;
an unplug, crash, or forced termination may prevent restoration. Use Q to quit.

Keep the headset awake, wait for it to prepare, start the GoPro recording,
then press Enter in the launcher. R then Enter repeats, Q quits. PC audio uses
the Windows default output via ffplay; no Windows volume is changed. Set a safe
volume before starting. The five-second clip contains bright flashes and audio
impulses peaking at -1 dBFS. It is 60 fps, not 240 fps; 240-fps camera capture
does not make the stimulus itself update at 240 fps. The Quest's support for
the clip's MKV/PCM format, actual readiness, screen presentation, and audible
output have not been verified. The existing player uses an experimental
launch-anchored timeline and can seek or drift; simultaneous launch is not
proof of synchronized physical output. Keep the PC audio path and camera setup
unchanged between the monitor baseline and headset recording; differences in
monitor scanout, camera viewpoint, acoustic paths and exposure remain.

`clock.py` is a transport-independent, standard-library NTP-style estimator.
Each exchange records integer **nanoseconds**: `t1` local send and `t4`
local receive in the same local monotonic epoch; `t2` server receive and `t3`
server send in the same server monotonic epoch. Epochs are arbitrary and need
not match UTC. All four values must refer to the same exchange and clock
instances. Offset is **server minus local**: add it to a local reading to
estimate the corresponding server reading, only while the model remains valid.

The estimate is `((t2-t1)+(t3-t4))/2`; network round-trip delay excludes
server processing: `(t4-t1)-(t3-t2)`. `offset_twice_ns` preserves exact half-ns
midpoints; the convenience float can lose precision for large values.
Under constant offset, equal clock rates, exact timestamps, and nonnegative
one-way transit times, the offset interval is `[t3-t4, t2-t1]`. Optional
`PathBounds` constrain each one-way delay separately; inconsistent assumptions
are rejected. `uncertainty_ns` is the larger distance from the NTP midpoint to
the endpoints, not a confidence interval. The midpoint may lie outside an
interval narrowed by asymmetric assumptions. Bounds depend entirely on those
assumptions and exclude capture/quantization error, drift, clock resets,
transport semantics and all physical audio/display latency.

`report` selects the minimum-delay exchange (first on ties) as a heuristic and
reports median RTT and median absolute deviation over all exchanges, including
outliers. It does not establish a guaranteed accuracy, combine bounds, reject
outliers, track drift or synchronize clocks. An epoch change between samples
is not detectable from the numeric timestamps alone. No wire protocol or
server changes are implied.

Run synthetic tests from the repository root: `python -m unittest discover -s calibration -p 'test_*.py' -v`. No devices or network are used.

## Generated A/V sync reference

For a longer interactive stimulus, run `python calibration/generate_long_sync.py`
after generating the original reference. It creates
`calibration/generated/sync_calibration_60s.mkv` without overwriting an existing
file. The original five seconds are repeated in the decoded frame/sample domain,
then encoded as 320x180 H.264 60 fps and stereo 48 kHz PCM. There are flashes
and pulses at seconds 1–4, 6–9, …, 56–59. **Bright flashes; start at low volume.**
Use the shared-server GUI's calibration source selection when available, then
select the clip in the paired headset's library. With the Vulkan player hold
right grip and deflect left thumbstick left/right; return to neutral between
10 ms steps. Positive values advance local video. The displayed setting and
seek gate are not measurements of physical A/V latency; PCM/MKV support and
controller feedback still need validation on the headset. `python -m unittest
calibration.test_long_sync -v` verifies frame timestamps and PCM onset samples.

`python calibration/generate_sync.py` creates `calibration/generated/` using
Python and FFmpeg with libx264. All source media are synthetic and original;
no copyrighted film or audio is used. `sync_events.json` is the event contract.
Indices are zero-based: frames 60, 120, 180 and 240 begin at 1, 2, 3 and 4 s,
respectively, and contain one full-frame flash each. PCM first nonzero samples
are 48000, 96000, 144000 and 192000. 300 frames and 240000 stereo sample frames
make five seconds. The 10 ms triangular 1 kHz bursts have a 1 ms attack/release,
peak 1024/32768 (approximately -30.1 dBFS), and identical left/right channels.
Start playback with equipment volume low; digital level does not guarantee a
safe acoustic level. Flashing images can affect photosensitive viewers.

* `sync_reference.mkv`: H.264 Constrained Baseline, 8-bit yuv420p plus
  uncompressed stereo PCM s16le. This preserves the sample-domain reference;
  unlike AAC it has no lossy pre-echo or encoder priming ambiguity.
* `sync_video.mp4`: same H.264 video only, a more Android-friendly container.
* `sync_pcm.wav`: separate PCM reference. Separate files are **not** a
  synchronized playback solution; use a player that explicitly aligns them.

Android/Unity support for H.264 MP4 is broadly available, but exact hardware,
Matroska/PCM container support, WAV integration, 60 fps playback, and A/V
alignment are not verified on a device. No AAC substitute is claimed to retain
the sample-accurate onset. In the tested FFmpeg encode/decode, ffprobe reports
both Matroska streams starting at zero and marker frame timestamps at exact
integer seconds; decoded flash indices and PCM onset indices match the manifest
with zero sample offset. Matroska's millisecond time base quantizes non-integer
frame timestamps; the MP4 uses a 60000 Hz video time base. Container timestamp
agreement and decoded samples do not measure display, audio output or acoustic
latency. Encoded bytes may vary across FFmpeg/libx264 versions; determinism
here means the specified decoded stimulus and timing, not cross-version hashes.

`python -m unittest calibration.test_sync_media -v` regenerates in a temporary
directory, uses ffprobe and FFmpeg to decode both containers, checks all 300
frames, every stereo PCM sample and the marker timestamps, without devices.