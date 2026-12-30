"""Reusable, strict QC validation and independent trial expiry helpers.

Extracted from the code642 trial scripts and hardened so missing, stale, or
contradictory lifecycle observations can never be mistaken for healthy idle or
safe teardown. All functions are pure except ``TrialExpiryGuard``, which runs
an independent monotonic deadline thread.
"""

from dataclasses import dataclass
import math
import re
import threading
import time


_LIFECYCLE_KEYS = ("phase", "teardown_pending", "poisoned")
_TICKET_GENERATION_RE = re.compile(r"\bgeneration=(\d+)\b")
_EPOCH_RE = re.compile(r"\bepoch=(\d+)\b")
_ATTACH_RESULT_RE = re.compile(
    r"live prestart sender attach result=(-?\d+) generation=(\d+)")


@dataclass(frozen=True)
class LifecycleCheck:
    ok: bool
    lifecycle: dict | None
    source: str | None
    error: str | None


def extract_lifecycle(snapshot):
    """Read top-level ``quest_audio_lifecycle`` and nested ``quest_audio.route_lifecycle``.

    Rejects missing or contradictory evidence across the two locations.
    """
    if not isinstance(snapshot, dict):
        return LifecycleCheck(False, None, None, "session snapshot must be a dict")
    top = snapshot.get("quest_audio_lifecycle")
    route = snapshot.get("quest_audio")
    nested = route.get("route_lifecycle") if isinstance(route, dict) else None

    if top is not None and not isinstance(top, dict):
        return LifecycleCheck(False, None, "top_level", "quest_audio_lifecycle is malformed")
    if nested is not None and not isinstance(nested, dict):
        return LifecycleCheck(False, None, "nested", "quest_audio.route_lifecycle is malformed")

    if top is None and nested is None:
        return LifecycleCheck(False, None, None, "route lifecycle evidence is missing")

    if top is not None and nested is not None:
        contradictions = []
        for key in _LIFECYCLE_KEYS:
            if key in top and key in nested and top[key] != nested[key]:
                contradictions.append(f"{key}: top={top[key]!r} vs nested={nested[key]!r}")
        if contradictions:
            return LifecycleCheck(
                False, None, "both",
                "contradictory lifecycle evidence: " + "; ".join(contradictions))
        merged = dict(nested)
        merged.update(top)
        return LifecycleCheck(True, merged, "both", None)

    if top is not None:
        return LifecycleCheck(True, dict(top), "top_level", None)
    return LifecycleCheck(True, dict(nested), "nested", None)


def check_healthy_idle(
        snapshot, *,
        expected_media_name=None,
        expected_media_generation=None,
        expected_position=None,
        position_tolerance=0.05,
        expected_stream=None,
        require_lifecycle=True,
        require_paired_ready=True,
        expected_participants=2):
    """Verify a session snapshot represents a healthy, idle, teardown-clean state."""
    errors = []
    if not isinstance(snapshot, dict):
        return {"ok": False, "errors": ["session snapshot must be a dict"], "lifecycle": None}

    if snapshot.get("playing") is not False:
        errors.append(f"session is not paused (playing={snapshot.get('playing')!r})")
    if snapshot.get("audio_enabled") is True:
        errors.append("PC-local audio is enabled")
    if snapshot.get("audio_error"):
        errors.append("audio_error is set")
    if snapshot.get("seek_barrier") is not None:
        errors.append("seek_barrier is still active")

    lc_check = extract_lifecycle(snapshot)
    if require_lifecycle and not lc_check.ok:
        errors.append(lc_check.error)
    elif lc_check.ok:
        lc = lc_check.lifecycle
        if lc.get("phase") != "idle":
            errors.append(f"route lifecycle phase is {lc.get('phase')!r}, expected 'idle'")
        if lc.get("teardown_pending") is not False:
            errors.append(f"teardown_pending is {lc.get('teardown_pending')!r}")
        if lc.get("poisoned") is not False:
            errors.append(f"route is poisoned ({lc.get('poisoned')!r})")

    route = snapshot.get("quest_audio")
    if isinstance(route, dict):
        route_phase = route.get("phase")
        if route_phase not in (None, "idle"):
            errors.append(f"quest_audio.phase is {route_phase!r}, expected 'idle'")
        ticket = route.get("live_start_ticket")
        if isinstance(ticket, dict) and ticket.get("phase") is not None:
            errors.append(f"active live_start_ticket remains (phase={ticket.get('phase')!r})")
    elif route is not None:
        errors.append("quest_audio field is malformed")

    if expected_media_name is not None and snapshot.get("media_name") != expected_media_name:
        errors.append(
            f"media_name mismatch: got {snapshot.get('media_name')!r}, expected {expected_media_name!r}")
    if (expected_media_generation is not None and
            snapshot.get("media_generation") != expected_media_generation):
        errors.append(
            f"media_generation mismatch: got {snapshot.get('media_generation')!r}, "
            f"expected {expected_media_generation!r}")
    if expected_stream is not None and snapshot.get("selected_audio_stream") != expected_stream:
        errors.append(
            f"selected_audio_stream mismatch: got {snapshot.get('selected_audio_stream')!r}, "
            f"expected {expected_stream!r}")
    if expected_position is not None:
        position = snapshot.get("position")
        if (type(position) not in (int, float) or not math.isfinite(position) or
                abs(position - expected_position) > position_tolerance):
            errors.append(
                f"position mismatch: got {position!r}, expected {expected_position!r}")

    if require_paired_ready:
        if snapshot.get("preload_ready") is not True:
            errors.append("preload_ready is not True")
        if snapshot.get("preload_participants_required") != expected_participants:
            errors.append(
                f"preload_participants_required={snapshot.get('preload_participants_required')!r}, "
                f"expected {expected_participants!r}")
        if snapshot.get("preload_participants_enrolled") != expected_participants:
            errors.append(
                f"preload_participants_enrolled={snapshot.get('preload_participants_enrolled')!r}, "
                f"expected {expected_participants!r}")

    return {
        "ok": not errors,
        "errors": errors,
        "lifecycle": lc_check.lifecycle,
        "lifecycle_source": lc_check.source,
    }


def check_committed_hold(
        snapshot, *,
        expected_epoch=None,
        expected_ticket_generation=None,
        expected_media_generation=None,
        expected_participants=2):
    """Validate all commitment and hold invariants on one atomic snapshot."""
    errors = []
    if not isinstance(snapshot, dict):
        return {"ok": False, "errors": ["session snapshot must be a dict"]}

    if snapshot.get("playing") is not True:
        errors.append("session is not playing")
    if snapshot.get("audio_error"):
        errors.append("audio_error is set")
    if snapshot.get("preload_ready") is not True:
        errors.append("preload_ready is not True")
    if snapshot.get("preload_participants_enrolled") != expected_participants:
        errors.append(
            f"enrolled={snapshot.get('preload_participants_enrolled')!r}, "
            f"expected {expected_participants!r}")
    if snapshot.get("preload_participants_required") != expected_participants:
        errors.append(
            f"required={snapshot.get('preload_participants_required')!r}, "
            f"expected {expected_participants!r}")
    if (expected_media_generation is not None and
            snapshot.get("media_generation") != expected_media_generation):
        errors.append(
            f"media_generation mismatch: got {snapshot.get('media_generation')!r}, "
            f"expected {expected_media_generation!r}")

    lc_check = extract_lifecycle(snapshot)
    if not lc_check.ok:
        errors.append(lc_check.error)
    else:
        lc = lc_check.lifecycle
        if lc.get("poisoned") is True:
            errors.append("route is poisoned")
        if lc.get("teardown_pending") is True:
            errors.append("teardown is pending")

    route = snapshot.get("quest_audio")
    if not isinstance(route, dict):
        errors.append("quest_audio is missing")
        return {"ok": False, "errors": errors}

    if route.get("mode") != "live_pcm_51_v1":
        errors.append(f"unexpected route mode: {route.get('mode')!r}")
    if route.get("phase") != "playing":
        errors.append(f"unexpected route phase: {route.get('phase')!r}")
    if expected_epoch is not None and route.get("epoch") != expected_epoch:
        errors.append(f"route epoch mismatch: got {route.get('epoch')!r}, expected {expected_epoch!r}")

    ticket = route.get("live_start_ticket")
    if not isinstance(ticket, dict):
        errors.append("live_start_ticket is missing")
    else:
        if ticket.get("phase") not in ("released", "consumed"):
            errors.append(f"unexpected ticket phase: {ticket.get('phase')!r}")
        if ticket.get("output_committed") is not True:
            errors.append("ticket output_committed is not True")
        if (expected_ticket_generation is not None and
                ticket.get("generation") != expected_ticket_generation):
            errors.append(
                f"ticket generation mismatch: got {ticket.get('generation')!r}, "
                f"expected {expected_ticket_generation!r}")

    return {"ok": not errors, "errors": errors}


def correlate_client_events(
        lines, *,
        expected_epoch=None,
        expected_generation=None,
        attempt_start_marker=None):
    """Parse ``SharedAudioDiag:`` log lines strictly scoped to the current attempt."""
    scoped = list(lines)
    if attempt_start_marker is not None:
        start_index = None
        for idx, line in enumerate(scoped):
            if attempt_start_marker in line:
                start_index = idx
                break
        scoped = scoped[start_index:] if start_index is not None else []

    armed_ack = False
    armed_failed = False
    muted_ack = False
    muted_failed = False
    sender_attach_ok = False
    sender_attach_failed = False
    stale_rejected = 0

    for line in scoped:
        if "SharedAudioDiag:" not in line:
            continue
        if expected_epoch is not None:
            epoch_match = _EPOCH_RE.search(line)
            if epoch_match and int(epoch_match.group(1)) != expected_epoch:
                stale_rejected += 1
                continue
        if expected_generation is not None:
            gen_match = _TICKET_GENERATION_RE.search(line)
            if gen_match and int(gen_match.group(1)) != expected_generation:
                stale_rejected += 1
                continue

        if "pre-attach armed acknowledgement accepted" in line:
            armed_ack = True
        elif any(needle in line for needle in (
                "pre-attach armed acknowledgement failed",
                "pre-attach native mute arm failed",
                "pre-attach prerequisites failed")):
            armed_failed = True
        if ("pre-attach muted acknowledgement accepted" in line or
                "pre-attach muted acknowledgement confirmed by scheduled ticket" in line):
            muted_ack = True
        elif "pre-attach muted acknowledgement failed" in line:
            muted_failed = True
        attach_match = _ATTACH_RESULT_RE.search(line)
        if attach_match:
            status = int(attach_match.group(1))
            generation = int(attach_match.group(2))
            if status == 1 and generation > 0:
                if expected_generation is not None and generation != expected_generation:
                    stale_rejected += 1
                else:
                    sender_attach_ok = True
            else:
                sender_attach_failed = True

    return {
        "armed_ack_accepted": armed_ack,
        "armed_ack_failed": armed_failed,
        "muted_ack_accepted": muted_ack,
        "muted_ack_failed": muted_failed,
        "sender_preattach_succeeded": sender_attach_ok,
        "sender_preattach_failed": sender_attach_failed,
        "stale_lines_rejected": stale_rejected,
    }


class TrialExpiryGuard:
    """Independent monotonic cutoff timer that invokes cancel even if polling stalls."""

    def __init__(self, max_duration_seconds, on_expire, *, clock=time.monotonic):
        if (type(max_duration_seconds) not in (int, float) or
                not math.isfinite(max_duration_seconds) or max_duration_seconds <= 0):
            raise ValueError("positive trial max_duration_seconds required")
        if not callable(on_expire):
            raise ValueError("on_expire callback required")
        self.max_duration_seconds = float(max_duration_seconds)
        self.on_expire = on_expire
        self.clock = clock
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._started = False
        self._disarmed = False
        self._fired = False
        self._fired_at = None
        self._callback_error = None
        self._thread = None

    @property
    def fired(self):
        with self._lock:
            return self._fired

    @property
    def fired_at(self):
        with self._lock:
            return self._fired_at

    @property
    def callback_error(self):
        with self._lock:
            return self._callback_error

    def start(self):
        with self._lock:
            if self._started:
                raise RuntimeError("trial expiry guard already started")
            self._started = True
            deadline = self.clock() + self.max_duration_seconds
            thread = threading.Thread(
                target=self._run, args=(deadline,),
                name="qc-trial-expiry-guard", daemon=True)
            self._thread = thread
        thread.start()
        return self

    def _run(self, deadline):
        while not self._cancel.is_set():
            remaining = deadline - self.clock()
            if remaining <= 0:
                with self._lock:
                    if self._disarmed or self._fired:
                        return
                    self._fired = True
                    self._fired_at = self.clock()
                try:
                    self.on_expire("independent_trial_expiry")
                except Exception as exc:
                    with self._lock:
                        self._callback_error = f"{type(exc).__name__}: {exc}"
                return
            self._cancel.wait(min(0.05, remaining))

    def disarm(self, join_timeout=2.0):
        with self._lock:
            self._disarmed = True
            thread = self._thread
        self._cancel.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(join_timeout)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.disarm()
        return False


__all__ = [
    "LifecycleCheck",
    "TrialExpiryGuard",
    "check_committed_hold",
    "check_healthy_idle",
    "correlate_client_events",
    "extract_lifecycle",
]
