# Windows server runtime

Run `Run_Shared_Server.bat` from the project root. It uses the project-local
64-bit Conda Python at `.conda\python.exe`; the server needs Tk, `sounddevice`
and PyAV in that same interpreter. Install the pinned direct Python packages
with:

```powershell
.\.conda\python.exe -m pip install -r shared_server\requirements.txt
```

Keep `ffmpeg.exe` and `ffprobe.exe` available on `PATH` for media probing.
PyAV's Windows adapter registers only its colocated `av.libs` directory. Do not
add a whole Conda `Library\bin` directory to the process DLL search path; it can
load conflicting same-named native libraries.

## Start the saved profile without the GUI

The CLI reads the same `%LOCALAPPDATA%\tucaVR-shared-server.json` profile as the GUI and does not rewrite it. From the project root, validate the selected options without opening sockets:

```powershell
.\.conda\python.exe shared_server\run_server.py --check-config
```

To run the configured server in the current terminal without opening Tk:

```powershell
.\.conda\python.exe shared_server\run_server.py
```

Use one listener launcher at a time; the GUI auto-start and CLI use the same configured port. When ticketed live Quest-to-WASAPI output is enabled, the CLI also requires `--confirm-audible`. The silent receiver mode does not open a speaker or endpoint.

# Local automation control credential

`POST /api/v1/local-control` issues a control-only credential **only to a
loopback connection**, without an Origin header and with an empty JSON object.
It may browse the library and read/update the session from loopback only, but cannot fetch media,
register playback/readiness, or call Quest-audio endpoints. These control-only
tokens do not count as headset mute participants. They are in-memory, capped at
16 active tokens, and lost on restart. A control client can release its own token
with `POST /api/v1/local-control/release` and an empty JSON object over loopback.
The endpoint is intended for
trusted local automation, not for browsers or a remote security boundary: any
local process can request a token and control playback. Existing LAN playback
credentials remain full-access and are included in the live mute quorum.

`GET /api/v1/session` with a local-control credential also returns the
operator-only `seek_barrier_diagnostics` object: `required_count`,
`ready_count`, `fresh_required_count`, and `deadline_remaining_seconds`.
Participant credentials do not receive this object; it contains counts and
timing only, never participant tokens.

Playback participants may explicitly revoke their own bearer with
`POST /api/v1/participant/leave` and an empty JSON object. Leaving pauses shared
playback, invalidates any active Quest audio lease, and removes that principal's
readiness/preload state before revoking its token. Control-only credentials cannot
use this endpoint; release those with the loopback-only control release operation.

# Shared server (experimental)

### Select a host audio stream

The Windows GUI includes **Select audio stream** while the server is running. It reads the
current movie's tracks and applies one explicit container stream; selection pauses the shared
session. The live Quest route accepts only AC-3 48 kHz, six-channel 5.1(side).

`POST /api/v1/session/audio-tracks` selects an explicit container stream index. First call
`GET /api/v1/session/audio-tracks` to obtain the current media ID, media generation,
session revision and stream list. Submit those exact values with the chosen stream index:

```json
{
  "media_id": "<64 lowercase hex characters>",
  "media_generation": 1,
  "expected_revision": 1,
  "stream_index": 2
}
```

Selection is rejected if the file, generation or revision changed during probing. A live-start
lease snapshots the chosen media generation and raw container stream index, and includes the
audio-only ordinal used by the headset player. The Android shared-session path reopens with that
ordinal. Version 1 TQA2 CONFIG carries the media ID, generation and raw stream index; the Rust
sender checks the actually loaded demux stream and the host compares CONFIG with the exact
PREPARING live ticket before READY/ACK. Focused host (74/74), Android (33/33), Rust (28/28), and Rust-sender/Python-receiver Q1 loopback (8/8) checks pass. The host route socketpair handshake accepts exact identity and rejects mismatched or stale source before READY; a ticketed packet-path test primes the exact PCM queue while keeping the output latch closed; Android-to-Windows wire interoperability and physical output remain unverified. Live export currently supports AC-3 at 48 kHz, six channels,
5.1(side); select a matching stream explicitly.

### Experimental live Quest output (debug client path; not beta-qualified)

The live checkbox is off on every GUI launch and is not saved. Disable PC audio
and the silent test, provide a complete explicit live policy JSON, then use
**Detect 5.1 output** to fill the endpoint ID and PortAudio WASAPI device index
when exactly one uniquely named endpoint passes the 48 kHz float32 six-channel
format check. If the result is empty or ambiguous, the fields are left unchanged
and an endpoint must be selected manually. This checks format support only; it
does not identify the physical speaker mapping. The detector never opens an
audio stream. Explicitly confirm the audible warning before running. Pipeline
construction does not open the output; the endpoint opens only after playback
reaches the route. The
sink checks the active endpoint's configured 48 kHz 5.1(side) format, a unique
matching WASAPI name and six channels; mismatches fail closed. It decodes AC-3
to attenuated PCM, not bitstream passthrough. Install `sounddevice` and ffmpeg
separately. Other processes and hardware volume are not controlled. Check AVR
volume before opting in. The endpoint identity and physical speaker mapping must
be verified by the user; name matching does not prove physical routing.

The live lease advertises `live_pcm_51_v1`. After bootstrap landing, each paired
participant must arm its native mute gate while paused and POST the lease to
`/api/v1/quest-audio/armed`; repeat approximately every second while still armed.
The leader's `/attached` is refused until every paired token is freshly armed.
Attachment starts session playback (but **does not commit the live sink**),
allowing callbacks to confirm mute. Armed reports expire after four seconds;
the independent watchdog pauses and revokes if one expires after attach. All
participants have four seconds after attach to confirm mute through `/muted`,
or the watchdog pauses and revokes. Client assertions do not prove native mute.
No automatic commit or test-commit is allowed.
After each authenticated participant actually mutes its own local output, it
POSTs the lease epoch/session to `/api/v1/quest-audio/muted`. Once the receiver
is ready and playback is active, the leader POSTs the lease to
`/api/v1/quest-audio/commit`. Each participant must report unmute/failure via
`/api/v1/quest-audio/unavailable`, which revokes and pauses. These are client
assertions, not independently verified mute or liveness; all paired tokens must
cooperate. The debug Activity now has the scheduled ticket, local release gate,
mute and sender hooks. Those source paths are not a qualified package or proof
of sender media/stream identity, native mute, or acoustic output. Do not
fabricate acknowledgements.
HTTP and audio credentials are plaintext: isolated trusted LAN only. Pause,
seek, session changes or receiver failure revoke the route. This experimental
path is unscheduled: it offers no acoustic clock, A/V synchronization or
physical 5.1 guarantee. Headset disconnect without notification is not a proven
immediate mute-loss detector.

## Experimental scheduled-start ticket API

For a live route in `await_attach`, the route leader may POST the exact
`{ "epoch": ..., "session": ... }` lease identity to
`/api/v1/quest-audio/reserve-start`. The server validates the two-viewer
preload/landing roster and returns a non-secret ticket generation, phase,
clock-domain ID, route identity, and nullable server-monotonic deadline. The
same `live_start_ticket` object appears under `quest_audio` in `/api/v1/session`.
While that ticket exists, `/armed`, `/muted`, `/attached`, and `/commit` must
include `ticket_generation`; a stale or omitted generation is rejected.

LiveSessionQuestRoute.schedule_start() accepts typed decoder/queue and clock qualifications and
binds an earlier arming cutoff to the queue presentation time. The optional code-injected
TicketedLivePcmPipeline wires a ticket-bound PCM owner and standard admission/start builder into
that route. A caller-selected submit-ahead horizon can transfer future blocks into a bounded
consumer without changing their sample deadlines. Server monotonic timestamps and mapped PCM deadlines are bounded to signed 64-bit values, with checked deadline addition. `ScheduledPcmOutputBuffer` supplies the bounded callback core; `PortAudioMonotonicClockBridge` maps bracketed `stream.time` reads into host monotonic time, and `PortAudioScheduledOutput` owns one explicit stable-ID Windows WASAPI endpoint. Constructing the adapter opens nothing; `start()` is explicit. These are source seams only: no runtime policy values, endpoint behavior, channel map, or physical output has been qualified. The GUI injects this route only when the explicit live policy file and audible confirmation are supplied; the default route remains the diagnostic raw AC-3 sink. Session status exposes
arming_deadline_monotonic_ns, deadline_monotonic_ns (presentation), and output_committed.

Use `PortAudioScheduledOutputFactory` with `build_portaudio_ticketed_live_pcm_pipeline()` for a fresh buffer, clock bridge and stream per decoder generation. The factory binds output readiness before `schedule_start`, checks generation identity at drain, and closes the matching stream from route teardown. By default the builder binds the project's lazy PyAV decoder factory and source-PTS mapper; callers can override either callback. Immediately before opening a stream, the factory resolves the configured stable Windows endpoint ID to its current PortAudio index; the profile's saved index may change between enumerations. Clock policy, queue limits, and all decoder/start policies remain explicit caller inputs. No bundled or qualified policy profile is provided.

The mapper uses the exact preparing ticket and paused State position, converts the first TQA2 PTS delta to 48 kHz samples from the paused movie position at the future presentation deadline. The presentation lead is wall-clock priming time and does not advance media time; the headset video starts at the paused position on that same deadline, and rejects stale or already-late origins. It assumes the sender PTS shares the movie master-clock domain used by the sender's pacing loop; it does not prove that the sender is exporting the ticket's selected movie/track. Building the pipeline does not import PyAV or open a server or endpoint; PyAV loads only when the decode worker starts.

`status_snapshot()` distinguishes accepted sample frames, callback-buffer fill, pending queue size, drain request, and the backend finished callback. The factory keeps the last 32 exact-generation close snapshots. PortAudio callback fill and backend completion do not expose a hardware playback cursor or prove acoustic drain.

The tucaVR debug Activity now has source wiring for per-headset local deadline planning, exact ticket-generation receipts/attach, and a native paused-video release gate. It reads clock tolerances only from `files/quest_audio_live_start_clock_policy.json`; no defaults are supplied. The pinned offline builder later assembled the debug APK; focused Python host (74/74), Android (33/33), and Rust (28/28) tests pass, with Rust-to-Python ticketed loopback coverage at 8/8. Host source identity has route-bound socketpair coverage before READY, and a ticketed packet-path test primes the bounded PCM queue with output still gated; Android-to-Windows live transport remains untested. A matching-signer package is installed on both Quest 3s, but no app, server, or playback has been started. Device timing remains unqualified. The GUI has an explicit policy-file selector and injects the composed pipeline after its audible-output confirmation.

`live_audio_pipeline_config.py` requires exactly five top-level JSON objects: `live_start_clock_policy`, `live_start_pipeline_policy`, `portaudio_clock_policy`, `output`, and `pipeline`. Their required fields are respectively:

- `live_start_clock_policy`: `max_sample_age_ns`, `max_uncertainty_twice_ns`, `max_offset_deviation_twice_ns`, `max_total_uncertainty_twice_ns`, `max_relative_drift_ppb`, `max_pair_skew_ns`, `minimum_lead_ns`.
- `live_start_pipeline_policy`: `minimum_queued_samples`, `maximum_evidence_age_ns`.
- `portaudio_clock_policy`: `sample_window`, `minimum_samples`, `minimum_span_ns`, `maximum_sample_age_ns`, `maximum_uncertainty_ns`, `maximum_relative_drift_ppb`, `maximum_future_projection_ns`.
- `output`: `endpoint_check_interval_seconds`, `blocksize_frames`, `max_blocks`, `max_bytes`.
- `pipeline`: `presentation_lead_ns`, `arming_window_ns`, `startup_timeout_seconds`, `drain_timeout_seconds`, `submit_ahead_ns`, `max_lateness_ns`, `pcm_capacity`, `pcm_byte_capacity`, `max_decoder_records`, `max_decoder_bytes`, `max_output_blocks`, `max_output_bytes`, `cleanup_timeout`.

The policy file has no supplied defaults. The GUI separately requires a stable Windows endpoint ID and WASAPI device index. Loading rejects duplicate keys, non-standard JSON constants, unknown/missing fields, and oversized files, then constructs a closed pipeline without importing PyAV, querying the endpoint, importing sounddevice or opening a stream. Selecting the live route can later open the endpoint during playback; timing, endpoint behavior and channel order still require physical qualification.

Each viewer installs a cancellable local plan, then POSTs `/api/v1/quest-audio/start-ready`
with exactly `epoch`, `session`, `ticket_generation`, `client_clock_id`,
`arming_deadline_monotonic_ns`, and `deadline_monotonic_ns`. Both receipts must
arrive before the cutoff and match the retained client clock identities. Retried
receipts keep the original deadline. At the cutoff, the server consumes and
commits the primed route itself. Missing receipts or a missed commit window
revoke the ticket. A reservation retry returns the same preparing ticket.

A local plan stays held until its exact ticket reports `output_committed=true`.
Consumers must check revocation and deadline freshness before actual output.
The single-deadline host seam remains available to older callers. Production
receiver/PCM worker and endpoint callback integration now exist as an opt-in
source path, but the configured timing limits, exact sender media/stream binding,
matched package, monotonic-domain behavior, and headset/output qualification
remain open. The coordinated route has only prior fake-decoder/discard evidence;
this continuation did not run tests, build, open a listener/device, or use ADB.

Each live participant must repeat `/muted` approximately every second, and only
while its actual native mute remains confirmed. Every acknowledgement expires
after four seconds. Commit requires all acknowledgements to be fresh; after
commit an independent watchdog revokes and pauses if any expires, even without
an HTTP poll. A late renewal cannot revive an expired committed lease. This bounds
failure detection in normal scheduler operation, but is not instantaneous or a
hardware mute guarantee. Authenticated session snapshots include
`quest_audio.mode` for live leases so followers can distinguish the mode; the
stream credential remains leader-only. The live snapshot fields `leader` and
`participant` are computed for the requesting bearer, not other participants.

### Silent Quest session integration test

#### Debug ADB auto-join helper

quest_autojoin_setup.py is an opt-in helper for an already selected, paused preload. It targets
only com.tucavr.q1beta 0.6.9-q1beta/code 619; there is no package override. It checks the explicit ADB hardware serial
and confirms the package is debuggable before force-stopping it. It then publishes a one-shot
private command without replacing any existing unconsumed, claimed, or temporary marker and
launches the app. It does not install an APK, start the server, select media, or start playback.
Do not use it while the target app is in use. The server and media ID must already be selected by
the normal authorized host API on a trusted isolated LAN.

~~~powershell
.\.conda\python.exe shared_server\quest_autojoin_setup.py --adb '<path-to-adb.exe>' --serial '<adb-endpoint>' --expected-hardware-serial '<Quest-hardware-serial>' --origin 'http://<server-ip>:18775' --media-id '<64-lowercase-hex-id>' --confirm-force-stop-and-trusted-lan
~~~

The helper tests mock ADB and do not execute the private-file publication on Quest; its first
hardware use remains a separate device QC step.

#### Standalone observer harness

`quest_silent_session_runner.py` targets an **already running**, paired debug
Quest in verified-preload mode. It does not install, launch or stop the app,
start a server, alter PC audio settings, or play audio itself. Start the server
with silent Quest mode explicitly enabled and PC audio disabled; select media
and wait until the Quest has opened it paused and the session reports preload
ready. Before launching the server GUI, explicitly set a separate random observer
token in `QUEST_AUDIO_OBSERVER_TOKEN`. It must be 64 lowercase hexadecimal
characters (32 random bytes). This activates only the silent-mode read-only
observer endpoint; it is not a pairing token and cannot control the session.

On an isolated trusted LAN, once the bearer is available in the current process:

```powershell
$env:QUEST_AUDIO_OBSERVER_TOKEN = python -c "import secrets; print(secrets.token_hex(32))"
# Start the server GUI from this same PowerShell process, enable silent mode,
# disable PC audio, then pair and prepare the Quest as described above.
python shared_server/quest_silent_session_runner.py --server http://127.0.0.1:<port> --adb '<path-to-adb.exe>' --serial '<Quest-serial>' --confirm-silent-trusted-lan --pause-after
Remove-Item Env:QUEST_AUDIO_OBSERVER_TOKEN
```

The harness defaults to package `com.tucavr.q1beta`; use `--package com.tucavr`
only for that installed debug build. It checks ADB device, running app and debug
`run-as`, then exclusively creates the one-shot private opt-in marker. The CLI
requires 512 received packets by default, rather than treating the first packet
as a sustained send; `--minimum-packets` changes that threshold. The bounded
capture stores at most 1 MiB, so `truncated=true` can be expected after a longer
run while the total packet counter keeps increasing. Output is aggregate JSON.
`--pause-after` obtains a loopback-only local-control token, sets playback
paused to revoke the test route, and releases that token. It requires the runner
to execute on the server PC. Without that option the test session stays active.
On timeout, the marker is removed by the runner's `finally` path, but the live
route may need to be paused manually. This does not establish headset mute,
physical silence or sync; ensure wearer output is muted separately.

`GET /api/v1/quest-audio/observe` accepts only the configured observer bearer;
its response includes session readiness, playing/active flags and, when active,
the non-secret route epoch, phase, readiness and aggregate capture counts. It
never returns media IDs, bearer, lease session, stream token, packet contents or
control access. It is disabled unless silent mode and the separate token are
explicitly configured before startup. Credentials and status are plaintext;
trusted isolated LAN only. Environment variables can be visible to local users.

The GUI's Quest audio checkbox is off by default. To test, disable PC audio,
explicitly select the **silent** test and confirm the trusted-LAN warning. It
creates no speaker output and does not establish physical mute or A/V sync.
HTTP and the TQA2 stream, including their credentials, are plaintext: use only
an isolated trusted LAN. The current Quest client does not yet drive these HTTP
controls automatically.

With a selected, paused, ready preload and registered seek readiness, the
selected authenticated bearer POSTs `{}` to `/api/v1/quest-audio/request`.
The response includes `epoch`, `session`, one-use `token`, `port`, `source`,
`media_id`, `revision`, `preload_epoch`, and `mode: "silent_capture_v1"`. Connect TQA2 to the HTTP host at
that port. POST `{ "epoch": ..., "session": ... }` to
`/api/v1/quest-audio/bootstrap` to begin a seek barrier while paused. All enrolled
participants must acknowledge the normal `/api/v1/readiness` landing. Poll
`quest_audio.phase`: `landing` becomes `await_attach` without starting playback.
The selected leader attaches its sender to the current post-seek native stream,
then POSTs the lease to `/api/v1/quest-audio/attached`. The server rechecks the
lease, roster and readiness and starts playback without another seek. This is a
client assertion, not proof that native attachment succeeded. The legacy
`/api/v1/quest-audio/start` path still initiates the ordinary auto-release barrier;
it is incompatible with senders invalidated by that seek. POST the lease
to `/api/v1/quest-audio/cancel` to revoke. Poll `/api/v1/session` for
`quest_audio` becoming null. Seek, pause, media/roster changes, disconnection,
and timeout revoke the lease. Once playback is running and the local receiver is
ready, the server automatically commits the current lease for silent capture;
no operator commit is required. The selected bearer may still POST the lease to
`/api/v1/quest-audio/test-commit`, which is idempotent after automatic commit.
This bypasses headset mute gating **only** for a hardwired bounded in-memory sink; it does not attest that any headset is
muted. POST the same lease to `/api/v1/quest-audio/status` to obtain `ready`,
`committed`, `packets`, `bytes` (retained bytes, max 1 MiB) and `truncated`.
No captured content, hash or credential is exposed. Status is valid only while
the lease remains active. The receiver can discard an in-flight packet at
commit, and queued packets may predate commit; counts are not proof of timing,
audio output, silence, or synchronization. This is not a production route.

Preload-ready heartbeats expire six seconds after the last report. Do not report
ready while native reopening is incomplete. The silent route's preparation and
listener accept windows are each approximately ten seconds from lease request;
a slow reopen or barrier can expire the lease. Expiry cancels pending playback
and requires a fresh ready roster and a new request. An HTTP request timeout can
leave a lease unknown to the client until that bounded expiry.

Run `python shared_server/gui.py`. Add folders, start the server, then create a
new pairing code for each client. Sources are snapshotted on start; restart to
apply changes. LAN, discovery and calibration sharing are checked on every launch;
no-code join and PC audio are off by default. The server remains stopped until Start is pressed.
Preload minimum participants defaults to 2 on every GUI launch; select 1 before
starting for a single-headset test. Changing the radio buttons while running does
not change the running server: stop and start it to apply the choice. A single
headset cannot satisfy the default two-token gate. This is a minimum, not a cap:
every enrolled token must remain ready and acknowledge the seek barrier, including
late joiners. An explicit play is still required after readiness. Session snapshots
report `preload_participants_required` and `preload_participants_enrolled`; the
latter includes expired or pending roster entries until reset. `preload_not_ready`
remains the generic gate error. Tokens do not establish physical device identity.
Use LAN only on a trusted network
or behind an authenticated TLS tunnel: HTTP exposes the code, bearer token,
controls and media to network observers. The two-digit code (00–99) is inherently
weak: even with the five-incorrect-guess limit, an attacker has up to a 5% chance
per code, can deny pairing by exhausting attempts, and may observe plaintext HTTP.
An authenticated TLS tunnel protects transport but does not strengthen a guessable
code against someone who can reach the pairing endpoint. Do not expose the endpoint
to untrusted clients; pair promptly on a trusted network and stop the server when
not needed. The one-use code expires after two hours or five incorrect guesses;
generating another code replaces it and resets the limit. Tokens are generated
with 32 random bytes, memory-only and all are revoked
on restart. Anyone with a token can browse all configured folders, stream files,
and control the session. Only pair trusted clients. Config, including the
stable ID key and folder names, is stored in `%LOCALAPPDATA%` and relies on OS
user file permissions.
For two headsets, enable LAN on a trusted network, start the server, generate a
separate one-use code for each Quest, and connect both to the PC's LAN address
and configured port. Both paired clients have full access and session control.
The GUI displays detected non-loopback IPv4 addresses; select the address on the
same network as the headset. Some virtual adapters may be listed and detection
does not guarantee reachability. HTTP connections are closed after each request.

**Allow no-code join** is off by default. If you explicitly enable it, it requires
**Allow LAN** and a warning confirmation on Start. Anyone who can reach the HTTP
port can obtain a token without a code, then browse, stream and control shared
media; server selection and discovery do not authenticate either party. HTTP
exposes tokens and media to observers. Use only on an isolated trusted LAN, never
the Internet or an untrusted network. Stop the server to revoke all tokens. The
mode is capped at 64 no-code tokens per server run. An attacker can exhaust this
limit. The original pairing endpoint remains available.

LAN discovery is on by default and requires both **Allow LAN**
and **Enable LAN discovery** before Start. UDP port 38773 must be reachable
through the Windows firewall. A client sends the exact ASCII datagram
`3DSYNC_DISCOVER_V1`; the server unicasts JSON containing only `service` (`3dsync`),
`version` (1), and the HTTP `port`. Use the UDP sender's IPv4 address as host.
Responses are limited globally to five per second; discovery is unauthenticated
and spoofable, not proof of server identity. It contains no code, token, folder
or media data. Stop or close the GUI to stop discovery. Network changes may
require restarting the server. Use only on a trusted LAN; discovery does not
protect the plaintext HTTP pairing or media traffic.

The GUI shares `calibration/Audio_Video_Sync_Test.mp4` by default
as a single top-level library file, without sharing its parent directory. Choose
another file or disable the checkbox before starting. No automatic selection or
playback occurs. From a paired headset, open the library and select the file.
Calibration clips may contain flashing images and loud audio: reduce volume and
use caution. Changes take effect on restart. The file must exist when starting.
An existing saved file choice takes precedence over the default; use **Choose
file** to select another clip explicitly.

Endpoints and examples:

* `POST /api/v1/pair` JSON `{"code":"07","client_name":"Quest"}` returns `{"token":"..."}`. Send exactly two digits as a string, preserving leading zeros.
* When explicitly enabled, `POST /api/v1/join` with `Content-Type: application/json` and JSON `{"client_name":"Quest"}` returns `{"token":"..."}`; disabled or exhausted returns 403. The name is informational and not authenticated. Browser Origin requests are rejected.
* Paired playback participants may use `POST /api/v1/clock/exchange` with
  `{"client_clock_id":"<32 lowercase hex>","client_send_ns":123}` to obtain
  server receive/send monotonic timestamps and the current server clock-domain
  ID. The client may POST the exact echoed t1 and returned t2/t3 plus its t4 as
  `client_receive_ns` to `/api/v1/clock/receipt`; only the latest matching
  exchange for that bearer is retained. Each token is bound to one client clock
  ID at a time; changing it clears that token's prior history. At most eight
  samples per token are kept in memory. `GET /api/v1/clock/roster` returns raw
  samples only while exactly two playback participant tokens exist and both
  have registered client clock IDs; otherwise it returns 409. Local-control
  tokens cannot exchange, submit receipts, or read the roster. Receipt
  submission and roster-refresh cadence are caller-controlled. These endpoints
  select no offset, do not validate client-supplied t4 against an independent
  source, and do not release playback. Samples are diagnostic candidates, not
  trusted permits; HTTP remains plaintext and must be confined to a trusted LAN
  or authenticated tunnel. Participant leave clears its samples.
* `GET /api/v1/media/{id}/identity` returns `{"media_id":"...","name":"movie.mp4","size":123,"sha256":"..."}`: basename, byte length, and lowercase SHA-256 of the complete file. First request reads the entire file and may take a long time. Concurrent requests for the same identity share a bounded in-memory cache; changes observed in file identity, size or timestamps invalidate it. A detected change during hashing returns 409 `{"error":"media_changed"}`. Invalid/unavailable IDs return 400. No path is exposed.
  This is a point-in-time identity, not a snapshot or a guarantee about later range requests. Clients must verify both complete byte count and SHA-256 before using a preload, discard mismatches and obtain a fresh identity. Filesystems with unreliable timestamps/IDs, timestamp-preserving writes, hostile writers, and pathname races can defeat change detection; do not allow untrusted writers in shared trees. Hashing and verification cannot authenticate a plaintext HTTP server or defend against a network attacker; use a trusted network or authenticated TLS tunnel. Ordinary streaming is unchanged.
* `GET /api/v1/library` lists roots; `GET /api/v1/library/{id}` lists children,
  each as `{"entries":[{"id":"...","name":"...","type":"directory"}]}`.
  IDs are stable for unchanged configured roots and paths when the config key
  survives, but an item must be browsed before it can be resolved after restart.
* `GET`/`HEAD /api/v1/media/{id}` supports a single `Range: bytes=...`.
* `GET /api/v1/session` returns `media_id` (null or ID), `media_name` (basename
  only, or null), `position` (seconds,
  projected to `server_time` Unix seconds), `playing`, `revision`, `updated_at`
  (Unix seconds), and `rate` (1.0). `POST` accepts partial `media_id`,
  `position`, `playing` plus optional `expected_revision`. A mismatch gives
  HTTP 409 `{"error":"revision_conflict"}`. Changing media resets position
  to zero and pauses unless overridden; playing without media is rejected.

### Experimental seek landing barrier

### Experimental preload gate

Opt in atomically on selection with `POST /api/v1/session` containing
`{"media_id":"...","preload_required":true,"playing":false}`. The session
returns `preload_required`, integer `preload_epoch`, `preload_ready`, and
`preload_error`. Each participating client must use its own bearer token and
send `POST /api/v1/preload` once per second with
`{"mode":"pending","media_id":"...","epoch":123}` while downloading;
after verifying the complete file and submitting playback, send
`{"mode":"ready","media_id":"...","epoch":123,"size":123,"sha256":"..."}`.
The server validates ready against the current media identity. Epoch/media/policy
changes reject stale reports with 409. At least two distinct enrolled tokens must
be ready with matching identities and six-second fresh leases; any enrolled
pending, expired, or revoked token holds the gate closed. A pending report or
expiry also stops ongoing playback/audio and cancels a seek barrier. Ready never
auto-starts: a controller must explicitly request play. Switching to streaming
requires `preload_required:false`; any authorized controller can change policy.

To replace an expired or unwanted participant, an authorized controller can GET
the session and POST `/api/v1/preload/reset` with exactly
`{"epoch": <preload_epoch>, "expected_revision": <revision>}`. This explicit,
optimistic-concurrency-checked operation pauses playback, cancels any seek,
increments the preload epoch and revision, and clears the entire roster and seek
registrations. Stale reset requests return 409. All intended participants must
reenroll and report fresh seek readiness before a new explicit play; old preload
reports and seek acknowledgments cannot restore the old roster. No token is
automatically removed on expiry. Any authorized token can perform the reset.
In the server GUI, **Reset preload participants** offers the same operation after
confirmation. It uses the session epoch and revision observed before confirmation;
if the session changes while the dialog is open, the reset is rejected, not
retried. A rejected reset does not pause playback: review the current session and
try again. A successful reset pauses and does not automatically resume. This
control does not revoke bearer tokens or identify physical headsets.

This is not a fixed device roster: two tokens are not proof of two physical
headsets, clients can lie, and an unregistered intended headset is unknown. A
client must enroll before work and keep heartbeating. There is a timer-granularity
delay before lease expiry is acted on. Ready means verified local file and
submitted playback, not an opened decoder, displayed frame or acoustic sync.
In preload mode the separate seek barrier below always applies, even without PC
audio or `readiness_required`. Its required participants are exactly the
enrolled preload tokens, each of which must also have a fresh seek heartbeat.
A newly enrolled token during play or an active barrier pauses/cancels it and
requires a new explicit play. Ready heartbeats from existing participants leave
the barrier intact. Serialize pending/ready reports per token: this protocol has
no sequence number and concurrent requests could arrive out of order.
HTTP/token and filesystem security limitations above still apply.

`POST /api/v1/session` accepts `readiness_required` (boolean), also returned in
session snapshots. It defaults to false on server start and persists in memory
until explicitly changed. An authenticated controller must set it true before or
atomically with the first selection/play to require opt-in readiness; existing
GUI and legacy controllers do not enable it automatically. With this policy enabled,
if playback is requested without a fresh participant, the selection is committed
paused with `seek_barrier_error: "seek_readiness_no_participants"`. A later
registration does not start playback; explicitly request play again. This also
applies with PC audio disabled. Setting it false restores legacy behavior.

An active participating client sends `POST /api/v1/readiness` with bearer token
and `{"capability":"seek_landing_v1"}` at least every six seconds. For a
play/seek with fresh participants, the session freezes paused and reports
`seek_barrier` containing `epoch`, `token`, `target_seconds`. After decoding a
frame for that exact seek, each required participant posts these three fields plus
the capability and `landed_pts_seconds` at or up to two seconds after target.
PC audio starts only after all participants in the initial snapshot acknowledge.
Ten-second deadline or six-second participant lease expiry fails paused; user
pause or a new control command cancels the old barrier. In streaming mode late
joiners are not required and their acknowledgment is rejected; one fresh participant
is sufficient. In preload mode the separately enrolled preload set defines the
required tokens, and newly enrolling participants cancel an active barrier. Neither
mode identifies physical devices or guarantees both intended headsets are present.
A decoded landing is not a display or acoustic timestamp.

While `readiness_required` playback is active, a server watchdog also pauses the
session when any playback participant's six-second readiness lease expires or the
playback roster becomes empty, including outside a seek barrier. Expiration is checked
again before accepting a heartbeat renewal, so a late heartbeat cannot revive an
already-expired active lease; it receives HTTP 409 after the session is paused. Pairing
or no-code joining a new playback participant during active readiness-required playback
also pauses before the roster changes. A fresh Play request is required to re-arm against
the current roster. These checks are software bearer/lease semantics and do not prove a
particular physical headset is present or muted.

PC audio is disabled in the GUI by default; explicitly opt in before starting
to enable it. This uses the existing `IndependentAudioReference` and ffplay,
which must be on PATH. It launches or
restarts ffplay on play and seek; pause and server stop terminate the process.
The launch-anchored monotonic reference is not an acoustic timestamp and does
not guarantee synchronization; diagnostics indicate health, not audible output.
The headset may also play audio unless its audio is muted separately. Existing
`SYNCPLAYER_AUDIO_VOLUME` and `SYNCPLAYER_AUDIO_DELAY_MS` settings apply.

Session responses additionally include `audio_enabled`; with audio enabled they
also include `reference_clock_valid`, `audio_process_running`, and `audio_error`.
The host-only State worker seam additionally exposes `audio_command_accepted`,
which means only that the sink accepted startup for the current command; it is
independent of process-running/progress status and does not establish audible output.
The PCM worker's clean decoder EOF is not a device-drained acknowledgement.
During warmup or stale ffplay diagnostics, `reference_clock_valid` is false even
if `playing` is true; conservative clients should pause video until valid.
Unexpected ffplay termination pauses the session and increments its revision on
the next snapshot. A launch error returns HTTP 503 `audio_unavailable`, commits a
paused session and increments revision; clients must GET the latest session.
Audio control is serialized with session updates, and slow process termination
can delay concurrent requests. No transcoding,
format metadata, durable sessions, TLS, or per-client permissions.
Do not expose directly to the Internet. Files are resolved within configured
roots; avoid sharing folders writable by untrusted users, since a concurrent
filesystem replacement can race pathname validation on Windows.
