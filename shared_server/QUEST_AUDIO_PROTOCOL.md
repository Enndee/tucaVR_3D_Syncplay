# In-process route credential experiment

The experimental live sink treats a PortAudio output-underflow callback as a
discontinuity: it outputs silence and marks the sink failed. The live lab passes
an optional failure event to the sink; the staged receiver watches that event
outside the audio callback, cancels the socket, and uses its epoch-fenced failure
path even if no further packets arrive. The watcher uses a 50 ms wait and socket
shutdown is best effort; scheduling and teardown have no real-time guarantee.
Normal sink close does not signal failure. Already submitted device/AVR audio
cannot be recalled. This does not enable shared-session audible output or provide
a playout clock.

## Host-only Q3 packet timing handoff

The test-only `StagedReceiver` offers an optional sink capability:
`write_packet(data, *, route_epoch, generation, pts, dts, time_base_num,
time_base_den)`. After the existing commit gate, it forwards the encoded frame,
the original TQA2 generation and PTS/DTS, the CONFIG time base, and the local
receiver epoch as separate values. The local epoch is not present on TQA2 and is
not a wire-authenticated generation.

This is metadata propagation only, not a scheduler or playout guarantee. The
live sink keeps the validated encoded bytes and immutable packet timing together
in its bounded encoded queue, including frame count and the distinct local route
epoch. Legacy `write(data)` entries are explicitly untimed. The feeder preserves
that tuple while dequeuing/writing the corresponding record to FFmpeg stdin, then
discards its timing metadata: this decoder invocation does not establish an
AC-3-packet-to-decoded-PCM mapping. A real FFmpeg streaming fixture yielded **46
decoded PCM blocks for 47 encoded syncframes** before close. The exact cause was
not isolated, but this falsifies the one-frame/one-block assumption for this
invocation; no PTS is attached to PCM blocks or the PortAudio callback. No derived
per-sample deadline, local monotonic deadline, endpoint submission time, or
speaker presentation time is claimed. Scheduling requires a decoder API that
exposes verified timestamp/priming correspondence, or another explicitly
validated framing strategy, plus seek/generation replacement, preroll, and an
approved buffering policy. The fakeable receiver-to-live-lab tests verify only
the encoded-record handoff.

## Proposed post-commit packet admission (not wired)

`audio_commit_wire_lab.py` exercises a separate, incompatible `TQX3` **silent
test protocol** over a caller-provided local socket. After commit, it sends a
fresh epoch/permit record; the next AC-3 record must contain that epoch and
permit. Local socket tests verify that a pre-buffered record without the permit
is rejected and a valid post-commit record reaches a fake sink. This lab has no
listener, authentication handshake, Android sender, or production integration.
It does not protect against a sender re-labeling old queued audio, eavesdropping,
replay, or sound already in output buffers. It only processes one packet.

The Rust `media-logic::commit_packet_queue` experiment captures an epoch stamp at
packet observation, clears the queue at commit, and rejects old stamps,
timestamps before the new target and regressions. It bounds both record count
and retained bytes (default 256 KiB per packet and 1 MiB aggregate); popping
releases the accounted byte budget, while commit/revoke clears it. Any bound
overflow revokes and clears the queue. Its unit tests are registered with the
hardware-free Rust crate, but the helper is still not used by playback or the
sender. Integration must ensure
that the stamp is captured at the real packet-observation boundary; stamping an
already-buffered old packet after commit would defeat this protection. A target
PTS alone is not proof that decoder or hardware buffers have been flushed.

`audio_commit_gate.py` is an isolated experiment for the TCP buffering boundary:
generate a fresh 32-byte permit only at receiver commit, deliver it to the
authenticated sender, and require the matching epoch and permit on each admitted
packet. Data constructed before the permit exists cannot legitimately carry it;
revocation fences the old epoch. Tests cover the gate only. Neither the TQA2
sender nor receiver implements this proposal, and the live lab is unchanged.

The staged Python receiver has an explicit, test-only `fence_inflight` mode. It
snapshots local route state before reading each record and drops that record if
the read began before commit. It remains disabled by default: enabling it
globally can drop the first packet after commit when that packet's read was
already pending. Leaving it disabled instead does not prove that bytes first
read after commit were produced after commit; they may have waited in the sender,
kernel, or network. This local experiment is not a substitute for carrying and
validating epoch/permit at packet admission on the wire.

Before using it, specify a versioned wire handshake, bind the permit to the
current route and verified sender, ensure the sender discards pre-commit queued
audio instead of relabeling it, synchronize authorization with sink writes and
teardown, and test delayed/in-flight packets on actual sockets. Plaintext LAN
permits can be observed and replayed; they do not secure the connection or prove
physical output silence, 5.1 routing, or A/V synchronization.

## Silent shared-session fence (experimental API only)

`session_audio_lab.py` provides a single-use `SessionAudioLab`, explicitly enabled
and injected into `State` using `test_audio_route` and `test_only_audio_route=True`,
with PC audio disabled. `run_shared_lab` binds a selected playing media ID and
revision, then uses the existing bounded ADB loopback runner and silent capture.
Any session update or close revokes the receiver, and the runner checks route and
client health and stops the debug client and reverse mapping. It never opens an
audio device. Caller must independently probe/hash the corresponding media and
authenticate the Quest adapter; the current debug client plays a separate local
file, so this is **not** a shared-client integration or synchronized output.
No HTTP endpoint or GUI switch is exposed. It cannot exclude other processes or
other headsets, and a callback mute is not proof of physical silence. Explicit
audible output, automatic fallback, and production use remain prohibited.

## Explicit Windows output diagnostic

`output_51_test.py` is a separate opt-in diagnostic, not the live Quest
receiver. By default it generates six sequential 250 ms low-level tones, encodes them as
AC-3 5.1(side), decodes to PCM, then submits them to an explicitly selected
PortAudio Windows WASAPI shared-mode device. It requires the optional Python
`sounddevice` package and FFmpeg. Without `--confirm-audible-test` it exits
before opening an endpoint. For an intentional audible test only, turn down the
AVR and identify the correct device index using `python -m sounddevice`, then:

```
python shared_server/output_51_test.py --endpoint "{0.0.0.00000000}.{89be0380-7dfa-4660-a59a-89e70f1c1398}" --device-index INDEX --confirm-audible-test
```

This endpoint ID is specific to this Windows installation. The check requires an
active registry endpoint configured as 48 kHz, 24 valid bits in 32-bit PCM,
6 channels and mask 0x60f, and an exact, unambiguous matching WASAPI device
name. PortAudio does not provide an endpoint ID here; a name match is not a
cryptographic or direct endpoint identity guarantee, and truncated device names
may cause a safe rejection. Configuration can change between inspection and
stream opening. OutputStream requests 48 kHz six-channel float PCM; PortAudio
and the Windows shared audio engine may convert it. The script does not measure
the actually negotiated hardware format or verify physical speaker positions,
volume, AV sync, or AC-3 bitstream passthrough. An operator must listen for FL,
FR, FC, LFE, SL, SR and verify routing. No automatic replay.

For a separately authorized capture playback, after confirming the six synthetic
channels and reducing AVR volume, add `--capture-ac3 <file> --capture-sha256
<sha256>` to that command. Use the hash from the successful `--save-ac3` result;
the program reads and checks the entire bounded file, validates every 48 kHz
5.1 AC-3 frame, decodes to PCM, attenuates it by 20 dB and clips at +/-0.1.
Snapshots are capped at 512000 bytes and 156 frames (4.992 seconds); longer
captures are rejected, not truncated. This is not a loudness guarantee. It does
not establish capture provenance, ownership, speaker layout, or A/V sync and
is not a live route. The output may persist briefly in Windows/AVR buffers.

For a separately authorized future run, `--diagnostics <new-file.jsonl>` is required. The runner exclusively creates this file and flushes bounded (maximum 2048 records) JSON Lines containing relative monotonic elapsed milliseconds, lifecycle stages, and per-poll boolean binding/mute/sender checks plus sequence freshness. It never writes raw status, token, session, source, serial, or media paths to the diagnostic file. `adb_error` covers missing status and other ADB failures; it is not proof of a particular cause. Preserve that file together with redacted, fresh `TucaAudioLab` / `audio_lab` device logcat; device logs may contain paths and must be reviewed before sharing. Do not overwrite previous evidence. The Quest lifecycle timing fix and extra stage logs require a newly built compatible APK; they are not present in the prior installed build. No retry has been performed.

## Silent one-device ADB lab (candidate, not device-verified)

Optional `--save-ac3 <new-file.ac3>` preserves the committed encoded packet prefix, without decoding or opening a speaker. It writes only after successful receiver, app and reverse teardown; existing files are never overwritten. The JSON result contains byte count, packet count and SHA-256 for that exact bounded snapshot. A failure while writing can leave a partial file: do not use it without a successful result and a matching independent hash. Captures may contain copyrighted/private audio; store and delete appropriately. The earlier successful attempt retained only its hash, not its audio; a new separately authorized capture is necessary.

The saved file is **not** an authorization to play and this runner does not invoke any output tool. Preflight metadata describes the first selected source audio track, not a proof of actual endpoint mapping or an immutable stream selection over time. Before any separately instructed audible test, stop competing PC audio, establish the Quest mute and ownership lifecycle, select and verify a specific 48 kHz six-channel endpoint and distinguish side versus back speaker masks, check per-channel mapping with a quiet bounded test, and plan immediate stop/flush. An FFplay default endpoint, a six-channel decode, or a reset ACK proves neither physical speaker routing nor silence. No live synchronized Quest-to-speaker path is established.

`python shared_server/quest_audio_lab_runner.py --adb <adb.exe> --serial <serial> --media <PC-file> --device-path /sdcard/Movies/test.mkv --confirm-stop-app --diagnostics <new-file.jsonl>` probes one AC-3 48 kHz 5.1(side) audio track, checks that the device file has the same SHA-256, uses a newly allocated ADB reverse port to a loopback-only silent receiver, and captures validated encoded packets in bounded memory. `--first-audio` explicitly allows multiple tracks and validates the first, matching the current debug player source's initial selection; track changes invalidate this assumption. It starts the debug app and **force-stops it** after closing the receiver. It does not install, push, or delete media, and does not open a PC audio endpoint. The app must already be stopped, and a compatible debuggable build with the private command/status contract must be installed. Use an explicit serial; do not treat duplicate ADB transports as distinct devices.

The status contract requires epoch, random source and session, `muted: true`, `sender: 3`, and a monotonically increasing integer `sequence` refreshed while the sender runs. A stale, malformed or mismatched report fails closed. ADB and `run-as` are trusted; the token is sent on stdin, not in process arguments. Media paths are restricted to simple `/sdcard/` names and hashes can be expensive for large files. Force-stop/process inspection, reverse mapping semantics, APK compatibility and the end-to-end run have **not** been verified on a Quest. This tests software callback mute, not physical silence or endpoint channels. Stop other audio processes separately. Reverse cleanup is best effort and has a list/remove race; inspect mappings if cleanup reports failure.

This is not a wire activation API or a listener. `ExperimentalRouteControl` must be
explicitly enabled by a trusted test host using an exclusive PC adapter and staged
receiver. The host selects an authenticated principal and current session; these
must not be trusted merely because a client supplied them in JSON. Request a Quest
lease, issue its stream credential once, and deliver it only to the selected source
over an authenticated confidential channel. Call `receive(epoch, source, session,
credential, socket)` on the accepted connection. The same credential must appear
in TQA2 CONFIG. The host owns the socket, including closing it on rejection.

Claim is one-use, bounded in time, source/session/epoch-bound and scoped to the
controller's in-memory lifetime. Receiver registration independently checks the
epoch after admission. Readiness is checked locally; mute reports must come from
the authenticated selected source. Commit requires both. Invalidation, source
loss, media/session changes, pause, seek and shutdown must be serialized by the
host and revoke the lease. Stop uncertainty poisons the route; there is no automatic
PC fallback or headset unmute. The implementation does not establish a live lease,
authenticated transport, endpoint-buffer flush or physical silence, and does not
wire the controller to State or expose an HTTP/GUI route. Plaintext TQA2 credentials
are observable and must not be treated as secure on an untrusted network.
# Experimental Quest encoded audio receiver

This is a standalone prototype, **not connected to the player or shared GUI**.
It supports only complete AC-3 48 kHz 3/2+LFE syncframes (5.1(side)); it
rejects other codecs/layouts. Stream timestamps are validated but not scheduled.
RESET terminates the decoder once the record is processed; it cannot guarantee
that old samples already handed to an audio endpoint are flushed. END and errors
also terminate the decoder. No
headset/PC synchronization, acoustic timing, or lossless bitstream passthrough
is provided. `ffplay` decodes; `SDL_AUDIO_CHANNELS=6` requests six output
channels, but SDL, Windows or the device may remix/downmix. This program cannot
verify the physical output layout; configure and test a six-channel device.

## Integration gate: not available as an audio mode

### Proposed staged preload reload (not a production protocol)

The next-load exporter cannot attach to an already open demuxer. A debug-only,
silent experiment can instead freeze the shared session paused and fence a
single selected bearer to the exact media ID, session revision and preload
epoch. After acquiring a short-lived, one-use lease, the selected Quest must
reopen the *already verified cached file* through the normal paused-preload
open request, configuring the export for that exact path immediately before
the open. A mismatch, failed open, stale result or lease cancellation consumes
the configuration and requires a fresh lease and reload; it must never spill
over to another load. The other participants remain on the existing media.

The sender currently waits for playback and a nonempty muted audio callback
before connecting. Consequently a paused reload alone cannot yield sender
READY: the test must separately authorize the fenced playback transition before
waiting for the mute callback and connection. That transition must be explicit
and revision/roster checked, not an arbitrary revision exemption. In the silent
experiment the receiver must discard all samples, including after READY; neither
the handshake nor this reload authorizes an audible sink. Session changes,
seek, pause after start, source/track changes, failed opens, disconnects and
timeouts revoke the lease and stop the sender. Keep the local mute until remote
stop is confirmed; a timed-out stop is not confirmation. Do not log bearer,
stream token, session secret or media URL.

The current `silent_preload_fence.py` and Quest
`DebugPreloadAudioReload` are isolated one-shot building blocks, **not** that
end-to-end protocol. The fence does not acquire the State lock or start
playback; the reload helper has no Android, native, or network caller. The
caller must serialize native opens and clear a configured-but-unconsumed
export on failure before using either building block. In particular, the
boolean `verifiedCachedFile` is an assertion by the caller, not a file hash.
No endpoint exposes this handshake.

This proposal is not yet a deployable or synchronized audio route. Real output
also requires a continuously enforced, identity-bound mute fence covering all
enrolled headsets and joins, verified teardown, authenticated confidential
transport, a coherent playback start boundary and timestamp scheduling. A
callback confirmation does not prove physical speaker or endpoint silence.

An isolated Python-only `StagedReceiver` experiment requires `test_only=True`;
it is not wired to the GUI, server, or standalone CLI. Its local coordinator
contract is `prepare(epoch)`, run `receive(epoch, socket)` on a worker,
`wait_ready(epoch, timeout)`, `commit(epoch)`, and `stop(epoch, timeout)`.
Epochs are strictly increasing local fences and differ from the TQA2 generation.
READY requires authenticated CONFIG, initial RESET and creation of a silent
sink, but does not verify endpoint negotiation. Frames before COMMIT are dropped,
not queued. A reset, END, error, or disconnect closes the sink and invokes the
failure callback with the epoch; a fresh epoch/connection is required. The sink
must be silent at creation, abort concurrent writes on close, and reject writes
after close. Stop closes transport and sink and waits for the worker; timeout is
failure, not a flush acknowledgement. These guarantees do not establish physical
silence, secure identity, exclusive ownership or synchronized output.
Stop is idempotent for the current stopped epoch and is a no-op for an older
epoch (including the initial epoch 0); a future epoch is rejected. Failure
callbacks run asynchronously after worker cleanup and must be fenced by epoch;
they may arrive after stop or a newer preparation.
Each preparation owns a fresh read-cancellation event; stop sets it before
socket shutdown so timed reads can exit even if shutdown does not wake them.
The teardown timeout still applies to blocked sink creation or sink operations.

The shared GUI exposes an unavailable, fail-closed Quest selection: selecting it
prevents server startup and does not bind a receiver or generate a token. Session
snapshots expose the immutable `audio_owner` (`pc` or `none`); `quest` is rejected
by the server. This does not coordinate separately launched processes or headset
audio, and the standalone receiver must never run alongside the PC source.
TQA2 specifies encoded frames and
decoder RESET/ACK, not session-level audio ownership or an authenticated control
channel. The sender's `configure_next_session` is a Rust-only, one-load option;
there is no Android/JNI configuration or coordinated Windows receiver lifecycle.
The shared GUI independently enables its PC ffplay audio by default. Starting
the receiver alongside it can therefore produce two PC audio streams. Neither
RESET ACK nor sender `ready` confirms that the endpoint is silent or audible.

Before enabling the Quest selection, coordinate a versioned control contract that selects
exactly one authorized Quest source and one audio route per session, explicitly
disables/stops the existing PC player before receiver playback, and fails closed
on disconnect, stop, pause, seek, source/track change, unsupported media or
configuration failure. Define acknowledgements, teardown, timeout and restart
semantics on both sides; do not treat the current RESET ACK as an ownership or
physical-flush acknowledgement. Avoid automatically restarting another route on
failure. Keep secrets out of logs and persisted configuration; require explicit
plaintext-LAN consent and an isolated trusted network unless a separately reviewed
secure transport is supplied. Add cross-end lifecycle, mutual-exclusion and failure
tests, then validate actual device output and timing separately. The present
transport's test-only unscheduled output is not a synchronized production mode.

Create a random token using Python `secrets.token_hex(32)` and set the same
secret in `QUEST_AUDIO_TOKEN` on the PC and in the sender configuration. Start
`python shared_server/quest_audio_receiver.py --test-only-unscheduled-playback`.
Without that explicit test-only flag, the CLI fails before binding or playing.
The Python API also requires an explicitly supplied sink. Default is 127.0.0.1:18776;
Quest access requires an explicit `--bind <PC-IP> --allow-lan`. The token and
audio are plaintext, not encrypted, and can be observed/replayed by LAN
participants. Only use an isolated trusted network; LAN opt-in is not TLS.
One connection is processed at a time, with a 10-second idle timeout.

## Wire v2

TCP starts with ASCII `TQA2` (v1 is rejected); all lengths and integers big endian. Each record
is `u8 type, u32 payload_length, payload`; records are at most 262144 bytes,
CONFIG at most 4096. The experimental Rust sender also bounds pending serialized
records (including their 5-byte headers) to 1 MiB aggregate, in addition to its
32-record channel; a record/byte overflow aborts rather than dropping audio. This
is sender queue resource protection only, not epoch/route/permit admission. First
record type 1 is UTF-8 JSON, exact fields:
`codec` = `ac3`, `sample_rate` = 48000, `channels` = 6, `layout` =
`5.1(side)`, `extradata_hex` = empty string, positive integer `time_base_num`
and `time_base_den` (at most 1000000000), `token` = 64 lowercase hex chars.
First send type 3 RESET containing u64 generation 1, then wait for receiver type 5
ACK containing that same u64, using the same record framing. Type 2 contains u64
generation, signed i64 PTS and DTS (minimum i64 means unknown), followed by one
or more whole AC-3 syncframes. PTS must be known and nondecreasing in a
generation. DTS may be unknown; known DTS values must be nondecreasing even
across intervening unknown DTS values. Equal timestamps are permitted. The
values use the CONFIG time base; they do not drive playback. Subsequent RESET
generation must increase exactly by one, with a fresh timestamp origin and
unchanged CONFIG; receiver closes its prior sink before ACK. Incorrect, stale,
or missing generation fails the connection closed. New track or configuration
requires a new TCP connection and CONFIG. Type 4 is empty END.
RESET is in-band and ordered, not preemptive; ACK confirms only sink close, not
that endpoint buffers are silent. The sender must discard old queued packets and
abort its connection on pause, seek, speed change, or other discontinuity;
the current sender does not attempt a subsequent in-band RESET. A transport
failure aborts the generation. Neither ACK nor TCP prevents already emitted
sound or stale records that preceded a reset from being played.
Each AC-3 frame's sample rate, bitstream version, channel mode, LFE and length
are checked before writing. Any malformed or unsupported input ends the stream.
There is no replay protection or confidentiality.

## Coordinated-route Wire v3 (specified; implementation not started)

Keep TQA2 byte-for-byte compatible for the standalone transport. A coordinated
`SessionQuestRoute` must require the distinct `TQA3` magic and reject TQA2; it
must never retry/downgrade to TQA2 after a TQA3 error. An old TQA2-only receiver
rejects TQA3 at the magic check. Record framing and existing CONFIG/RESET/ACK
meanings stay unchanged unless stated below. TQA3 is still plaintext: its token
and permit are not cryptographic authentication or confidentiality. No TQA3
sender or receiver implementation exists. Implementation is blocked pending a
security decision and a separately reviewed secure-transport design; this
specification does not authorize plaintext LAN use, deployment, or audible output.

TQA3 CONFIG is UTF-8 JSON with the exact TQA2 fields plus `wire_version` = 3,
positive `route_epoch` (u64), and 64-lowercase-hex `session` and `source` values.
The server compares these fields to the already authenticated in-process route
binding; peer-supplied JSON does not establish identity. CONFIG still carries
the one-use stream token. RESET generation 1 and its ACK 1 mean only that the
receiver is prepared and its sink is open; the sender MUST NOT send DATA yet.

Only after route quorum/readiness commit, the server creates a fresh random
32-byte connection permit and sends type 6 PERMIT with payload
`route_epoch:u64 || permit:[32]`. The sender accepts exactly one matching
permit for that connection and replies with type 7 PERMIT_ACK carrying the same
40 bytes. The receiver commits admission only after verifying that ACK. Both
records use the common record header. Permit wait/ACK is bounded; missing,
malformed, duplicate, wrong-epoch or wrong-permit control records fail closed.
Invalidate/stop clears permit state and closes the socket; a stale ACK cannot
commit a later route.

TQA3 type 2 DATA payload is exactly
`route_epoch:u64 || permit:[32] || sequence:u64 || generation:u64 || PTS:i64 || DTS:i64 || AC3`.
Sequence starts at 1 and must increase by exactly one for each admitted packet;
generation and timestamp checks from TQA2 still apply. DATA before PERMIT_ACK,
or with a missing/wrong permit, stale route epoch, wrong generation, duplicate or
skipped sequence, malformed frame, or oversized record terminates the stream
without writing that packet. TQA2 DATA layout is unchanged. END remains type 4
and is accepted only for the active committed connection.

Sender admission is two-stage: packet observation records the sender-local
admission generation; queued observations made before PERMIT are discarded,
never assigned the new permit. Only observations after the matching permit is
installed may be serialized as TQA3 DATA. Every queued/in-flight write remains
subject to the existing route guard; revoke aborts the connection, although no
software can retract bytes already submitted to TCP or audio already submitted
to an endpoint. The sender preserves packet/aggregate queue bounds and aborts on
overflow rather than making a sequence gap.

Host acceptance must use shared golden byte vectors plus actual Rust-sender /
Python-receiver loopback tests for: old TQA2 compatibility and coordinated-route
downgrade rejection; CONFIG binding/auth failure; DATA before permit; buffered
pre-commit DATA; sender-side pre-permit observation queued until after permit;
wrong/stale permit and epoch; replayed/gapped sequence; commit/revoke and ACK
races; partial records/timeouts; queue overflow; and pause/seek/disconnect. Assert
that stale records never reach the fake sink and that the first valid post-commit
record does, independent of when the receiver's blocking read began. These tests
cannot establish cryptographic security, Android integration, mute identity,
endpoint drain, acoustic silence, channel routing, or A/V synchronization.

The automated six-channel proof creates distinct isolated test tones in FFmpeg
`5.1(side)` input order FL, FR, FC, LFE, SL, SR, encodes AC-3, validates its
frames, probes decoded metadata, decodes to six-channel float PCM without
requesting a channel remap, and checks each isolated output channel's energy.
This demonstrates this FFmpeg encode/decode software path only; it does not
test ffplay's output negotiation, Windows endpoint mapping, or speakers.