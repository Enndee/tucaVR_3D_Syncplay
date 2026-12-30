# Project review — two Quest viewers and one Denon soundtrack

**15 December 2026 · Engineering candidate · Beta blocked**

Two viewers have already watched synchronized 3D video with headset sound and reported good picture, comfortable viewing and synchronized skipping. The missing milestone is a continuous passage of that same movie with both headset movie tracks silent and the soundtrack coming from the Denon. The latest paired attempt stopped before Windows could release audio. The next work is on the host and test harness. Keep code642 as the comparison build until a client defect or the normal playback workflow requires a new APK.

[Active delivery roadmap](ROADMAP_shared_3d_movie_audio.md) · [Server context](shared_server/CONTEXT.md) · [Headset context](tucaVR/CONTEXT.md)

## What the beta must do

The Windows server shares one movie, orders controls from either viewer and maintains a common presentation timeline. Each Quest preloads and verifies the same file, then decodes and displays its own stereoscopic picture. One elected Quest, currently H1, sends the selected encoded AC-3 packets and timestamps from the movie demuxer. Windows decodes these into six PCM channels and schedules them on the selected Denon HDMI output through WASAPI. Both players mute their movie audio at the player level. Android media volume remains under the viewer’s control.

A successful session starts through normal controls, stays synchronized through pause, resume and seeks, and finishes at the credits. A lost viewer, sender or output must stop sound and hold both viewers until a fresh, explicit resume. For the first beta, a coordinated pause and re-arm is sufficient on sender loss. The [older PC soundtrack plan](BETA_MOVIE_NIGHT.md) is a diagnostic reference. An independent soundtrack read from the Windows library would bypass the requested transport.

## Evidence and gaps

| Area | Evidence available on 15 December | What remains to prove |
|---|---|---|
| Video and controls | Viewer reports cover paired picture, comfort, steady playback and skipping with local sound. | Verify eye order, frame timing and equal controls on the final audio-enabled build. The user report predates that qualification. |
| Client build | The 14 December install receipt records only `com.tucavr.q1beta` 0.6.32/code642 on H1 and H2. The signed artifact hash matches the receipt. | Recheck both installations when reachable. Retain the code641 artifact and rehearse a data-preserving rollback. |
| Session and preload | The paired trial ended ready 2/2. Later checks fell to 1/2, then 0/2. | Identify which lease expires and why. Prove unattended reconnect and a stable pair after restart, sleep and application exit. |
| Audio preparation | Both clients acknowledged native mute arm and server mute. H1 pre-attached and the receiver reported sequence 49. | Verify uninterrupted packets, decoded PCM, release, actual callback delivery and physical silence at each headset under load. |
| Windows output | The prior trial reached the PortAudio clock bridge. The candidate policy loads locally. A six-channel Denon device is visible today with a different endpoint identity. | Rebind the verified output, measure the clock failure, demonstrate audible playback and confirm all six speaker positions. |
| Product workflow | GUI autostart, LAN discovery, no-code join, stream selection, endpoint detection and a headless launcher exist. The client exposes debug audio settings. | Make first play, pause, recovery and stop work from the normal interface without ADB, one-shot files or a developer interpreting logs. |
| Endurance | The test clip is just over six minutes. | Complete a full-length paired screening, a marked endurance run and a separate fault/recovery run. |

## Current setup and reproducible baseline

**Read-only snapshot at 16:17 CET on 15 December.** One headless `shared_server/run_server.py` process, PID 82732, owned TCP 18775. Authenticated status reported Warcraft paused at 0.0 s, stream 1, PC audio off, lifecycle idle, teardown clear, no poison, **0/2 enrolled** and `preload_not_ready`. The portable ADB client listed zero devices. A missing ADB connection does not identify the cause of an absent session lease. Re-discover both before acting on this snapshot.

- The saved `%LOCALAPPDATA%\tucaVR-shared-server.json` enables GUI autostart, LAN discovery, no-code join and live Quest audio with two participants. PC-local and silent-test modes are off. GUI autostart alongside the existing headless owner risks a second bind to the same port.
- The listener started on 14 December at 21:45 CET, before the staged clock changes. The saved policy builds a `TicketedLivePcmPipeline` in a fresh process. Only a verified reload and a runtime policy fingerprint can establish what a listener is using.
- A fresh discovery twice returned `DENON-AVR (NVIDIA High Definition Audio)` at WASAPI index 20. The saved ID ends in `9c4722dab86a`, while the enumerated ID ends in `89e70f1c1398`. The trial helper requires exact identity. The mismatch is a current preflight blocker. Its cause and onset are unknown.

| Baseline item | Verified value |
|---|---|
| Movie | `E:/3DSyncplayer-Q1beta-v83-physical-qc/Warcraft.The.Beginning.3D.HOU.Testfile.mp4` · 2,248,062,772 bytes · container duration 366.316 s |
| Movie SHA-256 | `f3eb424f79b36be0127d4e63b3d54a452e73e832183b098aa46949b719a9be48` |
| Picture | HEVC 3840 × 2160, nominal 90 fps, HOU per fixture selection. Confirm the eye assignment with labelled imagery. |
| Sound | Container streams 1 and 2 both report AC-3, 48 kHz, 5.1(side). Both have `eng` metadata. Pin stream 1 by index and verify by listening. Either language is acceptable. |
| Signed code642 SHA-256 | `37ad6cd5fa704e67c4db0684763c928c7d00d0f8c420660dab40af164731a395` |
| Staged policy SHA-256 | `54fc762791200686454787adb71bf925b43b6254cec1f2b1461e3dfcc35b8549` · `D:/3DSyncBuild/server-audio-preflight-20261211/live-audio-policy-candidate.json` |

The packet scan found 32,964 video timestamps. All adjacent sorted intervals except the last were 128 ticks at 11,520 ticks/s. The last interval was 512 ticks. First video PTS was about 49 ms and the first selected audio packet was at zero. Preserve source timestamps and inspect the end separately. A nominal 90 fps tag cannot establish eye order, distinct visual frames or optical sync. The first-PTS difference alone does not measure acoustic delay.

## Engineering findings in priority order

### P0 · Resolve the output identity before reloading

[Headless startup](shared_server/run_server.py) returns from `--check-config` after parsing the profile. Pipeline construction and Windows endpoint checks happen elsewhere. The [discovery code](shared_server/wasapi_live_endpoints.py) checks format and reads the endpoint ID without opening a stream. Today both profile construction and format discovery succeed individually, while their identities disagree. Validate them together before interrupting the listener. Prefer the configured endpoint ID over a transient index. Require explicit selection if the ID itself changes.

### P0 · Restore the integrated host test

The [scheduled output integration test](shared_server/test_live_session_quest_route.py) sends its first packet with PTS/DTS 48,000 at 48 kHz while the movie is paused at zero. The [timeline mapper](shared_server/ticketed_media_timeline.py) rejects this one-second hole. The test expects sample offset zero, and its simulated one-second scheduling lead belongs on the host clock. A repeat with only the simulated packet timestamps set to zero in memory passed three times. The on-disk test still fails. Preserve the [negative test](shared_server/test_ticketed_media_timeline.py) for a genuinely late origin. The real clip starts with audio PTS zero and the physical attempt reached a later failure stage.

### P0 · Measure why the callback clock was rejected

The 14 December 21:52 trial captured both mute acknowledgements, bootstrap landing and H1 sender pre-attachment. The server logged `portaudio_dac_projection_limit` and last received sequence 49. The runner saw neither app-scheduled playback nor `output_committed`. Teardown returned paused at zero with 2/2 ready. Android volume read 15 before and after on each device. Sequence 49 is a receiver observation, not a count of rendered blocks.

The [clock bridge](shared_server/portaudio_clock_bridge.py) computes `projection = outputBufferDacTime − last sampled stream time` in nanoseconds. The old policy rejected values **above +100 ms or below −1 s**. The receipt lacks the signed value, so the earlier diagnosis of a forward overshoot is unproven. The staged +1 s ceiling changes only the forward case. Freshness stays at 1 s, uncertainty at 20 ms and relative drift at 100 ppm. Treat the wider ceiling as an experiment until measurements justify it.

The [monitor](shared_server/portaudio_scheduled_output.py) samples the stream clock every 100 ms under this profile. Projection includes the age of that sample and the device’s queued output time. The [queue owner](shared_server/ticketed_pcm_owner.py) polls at 5 ms, submits up to 40 ms ahead and the [render buffer](shared_server/scheduled_pcm_output.py) enforces 15 ms lateness. A wider projection limit alone cannot ensure timely delivery. Measure sample age, DAC lead and block arrival independently before changing those budgets.

### P0 · Make the supervised check trustworthy

[Live route status](shared_server/live_session_quest_route.py) reports `output_committed` when the ticket’s output gate allows rendering. A callback can still emit silence, underflow or abort. Record first submitted PCM, first callback-filled samples, per-channel energy during a known audible passage, and operator observations independently. The [memory probe](shared_server/live_route_silent_probe.py) exercises packet ingress without an output clock.

The external code642 runner reads nested `quest_audio.route_lifecycle`. [Server session status](shared_server/server.py) also exposes top-level `quest_audio_lifecycle`, which was present at idle today. An absent route object currently suffices for the runner’s idle check. The rejoin helper has a similar gap. Require an explicitly idle, healthy lifecycle before launch and after teardown. The runner’s eight-second hold starts after observed commitment. Polling, control failure and buffered audio can extend audible time. Enforce the trial cutoff in the output owner and measure the tail.

### P1 · Make two viewers a durable session

[Preload readiness](shared_server/server.py) checks a minimum count, valid tokens, matching size/hash and unexpired ready leases. Renewals grant six seconds and a timer checks roughly every half second. A foreground app can lose its lease. The 1/2 observation had activity from H2 only, which suggested H1 was absent. The aggregate response cannot attribute that loss. Expose a redacted per-viewer heartbeat, media generation and last rejection. Bind a live route to exactly the chosen two viewers and test a third or stale client.

[Quest settings](tucaVR/app/src/main/java/com/tucavr/screens/SettingsScreen.kt) expose the live request only for a debuggable build. [VRActivity](tucaVR/app/src/main/java/com/tucavr/VRActivity.kt) consumes a private request marker and coordinates clock readiness, mute and sender attach. Promote the working state machine into ordinary shared playback. Both users need identical controls, one visible reason for waiting and a recovery action. A generic host Play can invalidate the ticket. Keep scheduled release under the coordinated path.

## Verification and evidence trail

**212 of 213 focused host tests passed** in two batches on 15 December. The first ran 172 with the single reproducible integration failure above. The second passed 41/41. The isolated failing test failed again unchanged. The three in-memory experiments are excluded from the count. Physical sound, headset silence and motion-to-sound timing require a supervised run. This review used status reads, file inspection, host tests and endpoint enumeration only.

From `shared_server`, reproduce the two batches in PowerShell with the workspace interpreter.

```powershell
& ..\.conda\python.exe -m unittest -q test_portaudio_clock_bridge test_portaudio_scheduled_output test_live_audio_pipeline_config test_audio_timing test_ticketed_media_timeline test_live_session_quest_route test_state_live_start_ticket test_scheduled_live_ticket test_wasapi_live_endpoints test_pyav_timestamped_decoder test_staged_quest_audio_receiver
& ..\.conda\python.exe -m unittest -q test_run_server test_silent_preload_fence test_preload_count test_audio_clock_sync test_ticketed_audio_diagnostics test_scheduled_start
```

Local evidence under `D:/3DSyncBuild/q1beta-v113-route-lease-fencing-code642-20261214/` contains the [install receipt](D:/3DSyncBuild/q1beta-v113-route-lease-fencing-code642-20261214/install-code642-20261214-210707.json), [paired trial](D:/3DSyncBuild/q1beta-v113-route-lease-fencing-code642-20261214/trial/short-audible-trial-combined-20261214-215218.json) and [listener log](D:/3DSyncBuild/q1beta-v113-route-lease-fencing-code642-20261214/listener-code642-20261214-214502.log). The external QC scripts are engineering tools. Follow the [current roadmap](ROADMAP_shared_3d_movie_audio.md) before reusing them.
