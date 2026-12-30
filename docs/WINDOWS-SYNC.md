# Experimental Windows sync client (debug builds only)

**Playback authority:** while synchronization is enabled, use the Windows
launcher (`D:\OneDrive\Projekte\3D_Syncplayer\Run_tucaVR_Sync.bat`) to start,
pause and resume. The tucaVR headset Play/Pause controls are local only and are
overridden by the server's next state update. Enter starts from the beginning,
P pauses, R resumes, S 01:30 seeks, and Q exits. A change to the launcher requires restarting
it; it does not affect an already-running Python process.

The launcher defaults to `E:\Warcraft.The.Beginning.3D.HOU.Testfile.mp4` and
advertises HOU in server metadata. The current client does not apply this metadata
to its display mode: select **OU Half / HOU** in tucaVR manually. A different
file can be supplied as the first argument; use `--layout SBS` or `--layout HOU`
to set server metadata and the corresponding reminder. Neither choice controls
the player's actual mode. Audio track/output selection remains ffplay's default.

This opt-in client polls the existing Windows `/state` server. **There is no
authentication, integrity protection or encryption.** Anyone able to impersonate
the server or alter LAN traffic can control playback. Use only on a trusted,
isolated LAN. The exported launcher can receive intents from other apps, so the
feature and cleartext allowance are restricted to debuggable builds. Do not
install a debug APK on an untrusted device/network. The debug manifest allows
cleartext for the whole debug app, not just this client.

1. Start the Windows server on the trusted LAN. Select its exact
   `http://HOST:PORT/media` URL manually in tucaVR and start playback. The
   client never opens a video on its own and never sends `/control`.
2. Enable for this activity session (replace address and select the adb device):

   ```powershell
   adb -s DEVICE shell am start -n com.tucavr/.VRActivity --es sync_url 'http://192.168.1.5:8765'
   ```

3. Disable without stopping playback:

   ```powershell
   adb -s DEVICE shell am start -n com.tucavr/.VRActivity --es sync_url ''
   ```

For an unattended debug smoke test instead of manual source selection, launch
with both explicit opt-ins (replace device and origin):

```powershell
adb -s DEVICE shell am start -n com.tucavr/.VRActivity --es sync_url 'http://192.168.1.5:8765' --ez sync_autoplay true --ez sync_mute true
```

`sync_autoplay` derives exactly `sync_url/media` from the validated origin and
opens it as an HTTP source after the activity resumes. Do not supply `video_path`
in the same intent: sync autoplay is rejected in that case. `sync_mute` is only
honored with successful sync autoplay and sets the player's volume to zero before
opening media; it does not affect PC/AVR volume. Muting is not an acoustic safety
guarantee: verify silence on each device and start external audio at a safe level.
The player volume may remain muted after sync is disabled; restore it manually in
the player controls. Neither opt-in is accepted in non-debuggable builds. A new
sync intent cancels a pending sync autoplay; pausing the activity defers it until
resume. This is not a start barrier or proof of a loaded/playing session.

The URL is an HTTP origin only; paths, credentials, queries, redirects and
server-provided media URLs other than `/media` are rejected. It is not stored
persistently; send the extra again after activity destruction. Logcat tag
`TucaSync` reports enable/disable and source mismatches. On activity pause the
poller stops; on resume it restarts if still enabled. A failed/stale connection
for over three seconds requests pause of the matching source. It never resumes
an unrelated source. The player must finish loading first.

The client polls approximately once a second. It uses the server's sample age
plus half round-trip time as a heuristic, and performs at most one seek every
five seconds if absolute error exceeds 0.5 seconds. There is no fine-rate
correction, start barrier, authenticated server epoch, or clock-asymmetry bound.
Invalid audio/reference clocks pause without seeking. Server pause in audio
master mode has no valid audio clock, so position is not corrected until the
clock becomes valid again. A seek is asynchronous and is not frame readiness.
This is experimental coarse correction, **not** frame-accurate or physical
display/AVR synchronization. Verify two awake, focused headsets and measure
actual output with a shared camera/audio reference before relying on it.