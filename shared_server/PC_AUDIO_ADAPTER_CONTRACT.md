# Shared-session PC audio adapter contract (design)

**Status:** proposed host-side interface; not implemented or connected to the GUI.
No audio endpoint is opened by this document or its tests. The current optional
`IndependentAudioReference`/ffplay path remains experimental and does not satisfy
this contract.

## Safety boundary

There is one authoritative `State` per server session and at most one PC audio
adapter lease for that state. `audio_owner="none"` creates no adapter and must
remain the default. `audio_owner="pc"` is an explicit opt-in, but does not by
itself authorize audible or physical testing. Quest ownership remains unavailable
until every participant has an authenticated, revision-bound mute acknowledgement
and teardown path; never infer mute from session membership or a local callback.

The adapter is an output mechanism, not a second session clock. The session owns
the selected media, selected audio stream, playback intent, position, revision,
and route lease. The adapter must not independently resume after a failed,
cancelled, stale, or superseded command.

## Proposed command and acknowledgement

Every adapter operation is associated with an immutable command containing:

| Field | Meaning / validation |
|---|---|
| `session_id` | Opaque server-generated identifier for this in-memory session; never log or expose as a credential. |
| `revision` | Exact authoritative revision this command targets. Revisions increase on accepted state changes and on fail-closed invalidation. |
| `media_id` | Opaque library ID; adapter receives only the server-resolved file handle/path needed to open the source. |
| `audio_stream_index` | Explicit, zero-based audio stream chosen from a server-produced probe result. Must be in range; `None` is allowed only for an intentional no-audio selection. Never use FFplay's implicit default stream selection. |
| `position_seconds` | Finite, non-negative media timeline target. |
| `intent` | `play`, `pause`, or `stop`; pause/stop must terminate or quiesce audible output even when timing feedback is invalid. |
| `route_lease` | Opaque generation tied to the current exclusive output owner. Replaced on route change and invalidated on stop, participant loss, server close, or adapter failure. |
| `cancel_event` | Host-only cooperative cancellation signal. A newer reserved revision or close sets it for the prior command. Adapters must observe it during blocking startup/apply and return only after their owned output is quiescent; it is not a hard thread/process kill or proof of acoustic silence. |

Commands are serialized by the session owner. Before applying a command, the
adapter must verify that its revision and lease are still current. It must reject
stale work and cancel/stop any process or queued output it owns. The session
publishes successful state only after the adapter acknowledges command acceptance;
on timeout, process/device error, or ambiguous acknowledgement, it invalidates
the lease, stops best-effort, records a bounded error category, and remains paused.
No retry may replay an old `play` command: recovery requires a fresh command at the
current revision.

An acknowledgement reports separate facts, never a single overloaded `playing`
flag. The host worker distinguishes **command acceptance** from **running/output
progress**:

* `SinkStartResult(accepted=True)` means only that this revision's sink startup
  operation was accepted within its bounded startup handoff. It does not mean a
  process is healthy, samples were delivered, a device accepted them, or output is
  audible. A rejected/ambiguous startup fails closed with a whitelisted category.
* A first delivered-output progress callback is a separate event. For a PCM decoder
  it proves decoded PCM reached its consumer callback only; it is not endpoint
  presentation or acoustic arrival. `audio_process_running` is reported only when
  the supervised process reports progress, not when its supervisor thread starts.
  Cancellation observed while a blocking output write is in flight suppresses that
  write's later progress callback.
* Clean EOF is a terminal event and may be reported as successful only after the
  output queue/device has drained. Decoder EOF alone is not drained device EOF.
  The host fake-output integration must observe the sink's successful `stop()` drain
  before the PCM worker publishes `(intent, None)`; drain failure becomes a bounded
  error, never clean EOF. Endpoint loss detected during drain also invalidates clean
  EOF even if the synchronous drain call subsequently returns; endpoint loss observed
  by the monitor during stream close also invalidates completion after monitor join.
* A `stop` acknowledgement is accepted only when its session, revision, and route
  lease match the current command, it reports `accepted=True` and
  `process_running=False`, and adapter close returns successfully. A stale, rejected,
  malformed, or still-running acknowledgement poisons the owner. This acknowledgement
  remains a backend contract assertion; it is not by itself proof of device drain or
  acoustic silence.
* Process/device health and bounded failure category;
* selected stream, negotiated sample format/channel count, and stable endpoint ID;
* clock kind, timestamp provenance, media position, and monotonic sample time;
that compatibility is not sufficient for a production adapter.

Acceptance, progress, clean drained EOF, process health, decoder position, endpoint
health, and acoustic arrival are distinct. The current host-only PCM worker reports
thread-entry acceptance, decoder progress, decoder EOF, and bounded exceptions; it
has no qualified device drain acknowledgement and is not a production sink.
Only a genuinely measured presentation timestamp may be labeled as such. An ffplay
status line, launch monotonic clock, server receive time, decoded frame landing,
or callback time is not an acoustic/presentation timestamp.

## Lifecycle rules

1. **Select/change media:** resolve and probe first; stop the old lease; create a
   new media/stream generation. Never carry a stream index between media items.
2. **Play:** require an explicit stream selection and current owner lease. If an
   actual stream cannot be opened on the requested endpoint/format, fail paused.
3. **Pause/stop:** synchronously request quiescence; invalidate pending starts even
   if the adapter clock is unavailable. Stop is terminal for that lease.
4. **Seek:** invalidate prior queued output, seek/recreate deterministically, and
   accept timing feedback only from the new generation. Do not extrapolate a stale
   pre-seek clock.
5. **Revision race:** a late acknowledgement from an earlier revision/lease is
   ignored and cannot change state, restart output, or clear a newer error.
6. **Failure/close:** pause authoritative playback, invalidate the lease, bound
   teardown, and preserve only a whitelisted error category. Teardown failure
   poisons the owner until a fresh session is constructed; no automatic restart.

## `State` / HTTP handoff design gate (before production wiring)

The current `State.update()` path is **not** a safe place to call the experimental
coordinator directly: the legacy FFplay factory, `set()`, and some `close()` calls
run while `State.lock` is held. An adapter may block, and an HTTP handler currently
waits for `State.update()` to return. Do not add adapter/probe/backend calls to that
critical section or claim that the existing HTTP path stays responsive.

The production handoff must use a two-phase design:

1. **Commit and fence under `State.lock`.** Validate the HTTP update and expected
   revision; commit the authoritative playback state and increment its revision.
   Create an immutable, path-free audio intent (session ID, revision, media ID,
   selected stream, position, intent, route lease). Advance/invalidate the lease
   for every superseding update, stop, media replacement, participant-loss policy,
   and close. Publish the intent to a bounded latest-wins dispatcher without waiting
   for probe, process, endpoint, or adapter work. HTTP returns the committed state;
   backend acceptance/health is exposed separately and never represented as a
   successful session mutation.
2. **Resolve and execute outside `State.lock`.** The dispatcher resolves the media
   ID through the server library and probes/selects only against the current media
   generation. It serializes backend operations on one worker. Immediately before
   apply, it verifies the captured revision/lease is still current; it checks again
   after apply before publishing status. Stale work is discarded, and stale play
   must cause a stop/quiesce request rather than a retry. No arbitrary media path,
   endpoint label, or exception text is returned to HTTP clients or persisted.
3. **Bound and fail closed.** Factory/start/apply/stop/close each need a documented
   finite deadline and a cancellation/termination mechanism. A timed-out or ambiguous
   call invalidates the lease and reports a bounded error while the authoritative
   session remains paused (or remains at its already committed non-playing intent).
   A worker/backend that does not stop by its deadline is quarantined: do not start a
   replacement that could overlap it. Recovery requires a fresh current-revision
   command after the old output is known quiescent. Never block `State.lock` waiting
   for worker completion.

There is an unavoidable boundary to the guarantee: if a backend call is already
inside a non-cancellable driver/process operation, setting `cancel_event` cannot
retroactively prevent a brief stale output interval. The backend must cooperatively
observe cancellation and provide a bounded stop, and the acceptance test must measure
the software quiescence bound. Until that contract is implemented and proven, keep PC audio
disabled; do not describe this design as instantaneous mute, acoustic sync, or
physical route enforcement. HTTP cancellation/disconnect does not cancel a
committed session command; it only stops waiting for its response.

The request/worker boundary also needs an explicit overload rule: at most one
pending desired-state intent per session (newer revision replaces older pending
work), one in-flight backend operation, and no unbounded thread/task creation per
HTTP request. Stop/close must invalidate pending play before asking the worker to
quiesce output. Shutdown must have a bounded join and report an unresolved worker
without silently creating another output owner.

### Handoff acceptance tests (still required)

Before integration, use a fake backend gated by events and real local HTTP clients
to establish all of the following without opening an endpoint:

* Hold a fake play/apply call; concurrently commit pause, seek, media replacement,
  participant loss, and close. Each HTTP update must complete within its bound,
  state revisions must remain monotonic, and the delayed play acknowledgement must
  not overwrite the newer state/status. **Partial host-only HTTP coverage:** real
  loopback clients now cover pause, seek, media replacement, and close while fake
  playback is held; a disconnected requester’s committed pause is also covered.
  Explicit participant leave is now covered over loopback HTTP while a fake
  worker play is held: the leave request promptly commits pause/revocation, then
  late progress/exit callbacks are rejected without changing the paused revision
  or exposing private error detail. This exercises the explicit leave operation,
  not silent disconnect detection or physical backend quiescence.
* Verify the worker observes the newest intent, invalidates old leases, requests
  bounded cancellation/quiescence, and never overlaps a replacement backend with a
  timed-out/quarantined one.
* **Host-only covered:** exercise a disconnected HTTP requester: its already committed
  pause remains authoritative and cancels the held fake play; after the play is released,
  late progress and exit callbacks are rejected and cannot alter the paused revision/status
  or leak private error detail. No per-request worker exists. This does not test output
  hardware quiescence.
* Verify probe/path resolution runs outside `State.lock`, only the current media
  generation can install a probe result, and explicit stream selection is checked
  against that exact result before play. A gated host-only regression also replaces
  the file at the same library path while selection probing is in flight; it verifies
  source-signature revalidation rejects the stale result even though media ID and
  generation are unchanged. A loopback HTTP selection regression now verifies that
  this race returns only `409 {"error":"stale_media"}` and leaves the selection unset.
  A fake probe failure containing path/token/stderr sentinel text is also exercised
  over loopback HTTP while a fake playback intent is active; clients receive only
  `503 {"error":"audio_probe_unavailable"}`, and playing state/revision remain unchanged
  with no selection installed. A concurrent loopback metadata request while the
  first probe is event-gated receives only `503 {"error":"audio_probe_busy"}`; the
  probe is invoked once and the held request completes normally after release.
  Offline decode coverage uses a synthetic file with two distinct tones and verifies
  explicit source-index mapping yields the expected PCM frequencies; this proves decode
  selection only, not endpoint output or audibility. A loopback HTTP regression now
  selects a non-contiguous source index from fake probe metadata and verifies that exact
  index reaches the State worker's fake playback intent; it does not start a decoder or
  output backend.
* Exercise queue overload/repeated updates, process exit during apply, backend
  timeout, shutdown, and stale completion. Assert bounded status/error categories
  and no path, endpoint name, token, or arbitrary exception leakage.
  A loopback regression now holds a fake sink's close, commits a pause while teardown
  is blocked, then releases close with a private-detail failure. The current paused
  revision reports only `audio_teardown_unresolved`, is not reported running/accepted,
  and the unresolved sink is not retried or replaced. This is a fake sink teardown
  contract check, not evidence of a physical device drain. A second loopback regression
  holds fake `play()` across an HTTP pause, then releases it to report late progress and
  a private-detail exit; both callbacks are rejected and cannot change the paused
  revision/status or leak the detail. A corresponding media-replacement regression
  verifies a held old-media worker cannot publish progress/exit or alter the replacement
  snapshot. A seek regression similarly holds the old play across an HTTP seek and checks
  that its late progress/exit do not alter the new playing revision or its requested
  position. All three focused callback cases plus the existing six-action held-play HTTP
  race passed (**4 tests**); strict-warning compilation passed. The full HTTP suite
  exceeded the execution window, so that suite result remains unverified.
  The close branch of the held-play HTTP race now also releases the fake play after
  `State.close()` and proves post-close progress/exit callbacks are rejected; close
  remains bounded and exposes only `audio_teardown_unresolved` when the worker is still
  held. The six-action race passed with this assertion enabled.
  A loopback clean-EOF regression verifies a current fake worker's clean completion
  pauses the session with exactly one revision advance, then rejects duplicate EOF and
  late progress callbacks. This is decoder/session terminal-state coverage only: it does
  not establish hardware-buffer drain or acoustic silence.
  A restart race now holds the old fake worker's duplicate EOF/progress callbacks until
  clean EOF has committed and a newer HTTP Play intent has started. The old callbacks are
  rejected without pausing or changing the newer revision. This verifies stale-intent
  fencing across restart, not physical output drain.
  A parallel failure/restart race found and fixed a state issue: a fresh effective Play
  now clears the prior terminal audio error when that new revision is committed. The old
  failed intent's delayed private error/progress callbacks remain rejected after the new
  Play starts. Error/restart, EOF/restart, bounded worker-error, and clean-EOF HTTP tests
  passed (**4/4**); worker suite **15/15** and strict-warning compilation passed. This is
  host-only state/error handling and does not qualify output or hardware drain.
  The same error-reset rule applies when readiness barrier or validated scheduled-start
  release actually makes playback effective; blocked/deferred requests retain the prior
  error until release. A worker regression confirms that boundary, readiness/session tests
  passed (**18/18**), scheduled-start tests **2/2**, and error/restart HTTP tests **3/3**;
  strict-warning compilation passed. This remains software-only qualification.
  A PCM startup-timeout case is also exercised over loopback HTTP by deferring only
  the named fake consumer thread's start: the play request stays responsive, timeout
  produces a paused/non-running/non-accepted snapshot with only `audio_unavailable`,
  and the late consumer observes cancellation when safely started during cleanup.
  **Queue-overload host-only coverage:** a real loopback client submits several
  seeks while the prior fake play is held; after release, only the latest pending
  revision may start. Helper error classification for exit without completion and stall
  timeout is covered through the isolated-worker adapter over loopback HTTP with event-gated
  fake helper results; process containment is separately exercised in helper tests. Neither
  simulates a physical backend timeout or proves endpoint behavior.

These host-only loopback tests cover selected update, explicit leave, disconnect, overload, stale
callback fencing, bounded backend-error, `PCMWorkerSink` decoder-error, and isolated-helper
error cases, but the entire acceptance list above is not complete. Ordinary `readiness_required`
playback now has a policy-scoped State watchdog: it checks the six-second participant readiness
leases while playing, pauses and advances the revision on loss, and queues the normal fenced
worker pause. Lease expiry is enforced synchronously on late readiness renewal, so timer scheduling
delay cannot allow an already-expired lease to be revived. Timer callbacks carry a generation fence
so a canceled callback cannot affect a renewed session timer. It is canceled/rearmed on session
state transitions and canceled on close; sessions with readiness disabled do not start it.
Pairing or no-code join pauses playback or a pending readiness barrier before changing the
playback roster under this policy; legacy readiness-disabled playback is unchanged. A late
renewal is rejected with HTTP 409 after the pause. Deterministic State, fake-worker cancellation,
and loopback HTTP tests exercise expiry and roster changes. Control-only tokens are excluded from
the playback readiness roster. This remains a software heartbeat policy—not proof of headset
presence, physical silence, or bounded real backend teardown. Physical backend timeout
secrecy and actual endpoint behavior remain unqualified. Do not connect
probing to playback or select a real output backend until the remaining software and
physical qualification gates are complete. The host-only `State` lifecycle has since
been moved behind `StateAudioWorker`; the ordinary server/GUI PC-audio path remains
disabled.

### Legacy FFplay migration boundary (host-only State handoff completed)

The required migration boundary was broader than `State.update()`. The audit identified
the following call sites, all now routed through `StateAudioWorker` for the test-only
worker path (production PC audio remains disabled):

| State path | Migrated behavior |
|---|---|---|
| `State.update()` | Commits revision/media generation and enqueues immutable play/pause/stop intent; backend factory/control/teardown is worker-owned. |
| `_preload_hold()` and preload timer/client/roster paths | Commit paused state and enqueue a fenced pause intent. |
| `readiness()` barrier release | Commits target position/revision and enqueues play intent; later intents supersede it. |
| `snapshot()` | Reads cached worker status; current worker exit/error callbacks are fenced by intent revision and media generation. |
| `State.close()` | Marks closed and invalidates state under lock, requests worker shutdown, then bounded-joins outside the lock and reports unresolved teardown. |

`FFplayMaster.set()` is not a suitable implementation of the new adapter contract:
it serializes stop/start under its own lock, may wait up to two three-second process
waits during termination, spawns a diagnostic reader thread on each play, and its
snapshot performs a process poll while `State.snapshot()` currently treats returned
process health as authoritative. More importantly, the shared-session `ffplay` route
does not provide explicit stream/endpoint selection. Do not preserve it as an
implicit fallback behind the new dispatcher. Keep PC output disabled until the
legacy owner is removed from shared-session state or isolated behind an explicitly
temporary, separately opted-in path that cannot coexist with the new owner.

Recommended implementation order:

1. `audio_adapter.py` now contains a pure playback/readiness-subset planner,
   `plan_session_audio_transition()`. It checks expected revision, resolves omitted
   playback and readiness fields using current `State.update()` defaults, models
   freshness/preload gates and whether a seek barrier is needed, and emits an immutable
   play/pause/stop intent. It rejects play without an explicit stream. It does not
   mutate `State`, validate/resolve participant identities or preload file hashes,
   allocate barrier tokens/deadlines or production leases, handle bootstrap special
   cases, resolve media IDs/paths, or perform I/O. Its caller must pass snapshots of
   authenticated fresh participant/preload data and populate the barrier details.
   Add tests against actual `State` outputs before using it in production.
2. **Done for the host-only State worker:** one latest-wins `StateAudioWorker` owns the
   explicitly installed test sink; its no-argument factory / `play(PlaybackIntent)`
   contract is shared with the silent worker harness. Immutable intents carry revision/media generation,
   and stale completion publication is rejected. Enqueue and backend work do not wait
   under `State.lock`; cached status replaces backend polling. Update, barrier release,
   preload hold, callback and close paths use that owner. Tests cover blocked backend
   responsiveness, supersession, failure publication, progress/exit fencing, selected
   stream intent propagation, and bounded teardown. The PC adapter remains unqualified.
   The existing `play()` return is not yet a typed start acknowledgement; worker-running
   health is currently established by sink progress for the PCM helper or by return
   for simple test sinks. Treating supervisor startup as accepted output and process
   health requires an explicit sink result contract and remains open.
3. Before enabling the dispatcher in production, add event-gated tests for all rows in
   the table, queue replacement, timeout quarantine/no replacement overlap, shutdown,
   and disconnected requester. HTTP disconnect only abandons the response; an already
   committed session command remains owned by the session worker.
4. Keep the old `audio_factory` hard-disabled in production shared `State`; the private
   injected factory is a test-only seam. Re-run all shared-server tests with PC audio
   off and prove no factory is invoked by default. Only then choose/implement a
   qualified explicit-endpoint sink. The selected-stream and endpoint contract remains
   unimplemented and no physical output has been tested.

## Format and endpoint policy

The first candidate profile remains stereo PCM on an explicitly identified output
endpoint. The adapter must report what was actually negotiated. Reject unsupported
or ambiguous endpoint identity and format; do not silently fall back to the Windows
default device, implicit channel mapping, encoded passthrough, or a different stream.
Six-channel PCM/passthrough is out of scope until separately negotiated and tested.

Stream enumeration must be performed without opening an output endpoint and must
return stable per-media stream indices plus enough metadata for a deliberate user
selection (codec, language/title when available, channel count/layout, sample rate).
Unknown metadata stays unknown; do not guess a preferred stream from ordering.

## Required host-only acceptance tests

Use fake probes, fake processes/sinks, and deterministic clocks; assert that no test
opens a real output device. Cover:

* no adapter construction or command when owner is `none`;
* explicit stream passed to adapter; absent/out-of-range selection fails paused;
* only one adapter/lease exists through media switch and owner transition;
* revision and lease fencing for delayed start, seek, pause, stop, close, and stale
  process-exit callbacks;
* adapter creation, command, acknowledgement, and teardown timeout bounds;
* pause/stop still stop the process when clock validity is false;
* process/device/format failure leaves the session paused, records a safe category,
  and never implicitly retries or restarts stale output;
* successful command acknowledgement is distinct from process health and timing
  validity; diagnostic clocks cannot be reported as presentation timestamps;
* redaction of media paths, endpoint display names, tokens, arbitrary exceptions,
  and session secrets from persisted/server diagnostics;
* repeated start/pause/seek/stop and media replacement do not create overlapping
  sinks or leak child processes.

These tests establish a software ownership/lifecycle contract only. They cannot prove
the selected endpoint is physically the intended device, output is audible, either
Quest is muted, or PC sound is synchronized acoustically.

## Implementation sequence / exit evidence

1. Add a pure stream-probe result model and validation tests; keep probing separate
   from output construction.
2. Add the adapter command/acknowledgement model and fake adapter lifecycle tests.
3. Integrate `State` using revision/lease fencing and prove all acceptance tests.
4. Implement an explicit-endpoint backend only after choosing and documenting a
   backend that can meet the endpoint, stream, format, teardown, and timing needs.
5. Only after host acceptance, seek separate explicit authorization for any audible
   output; acoustic synchronization requires a common-clock measurement setup.

The pure stream metadata model/selection validation and a bounded shell-free probe
A fakeable revision/lease-fenced command/acknowledgement model and serialized
lifecycle coordinator now exist in `audio_adapter.py`, with host tests in
`test_audio_adapter.py`. The pure `command_from_session_snapshot` bridge is tested
against in-memory `State` snapshots, but it does not drive `State`, the GUI, or an
output backend; it cannot produce sound. The bounded probe runner has now been
exercised against installed ffprobe using a generated temporary WAV; this validates
metadata command compatibility only, not arbitrary media formats. Timeout behavior
for future backend apply/close methods remains unverified. Production integration into `State`, an explicit-endpoint backend,
participant mute enforcement, and acoustic measurement remain open. The existing
FFplay integration cannot be promoted by host tests alone. No physical validation is
claimed or required for this software work.
software work.