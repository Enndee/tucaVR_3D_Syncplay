"""Hardened paired-Quest rejoin and bounded audible Denon trial runner.

Uses ``preflight.py`` and ``qc_harness.py`` so missing/contradictory lifecycle
evidence, stale log lines, endpoint mismatches, or stalled polling can never
produce a false-pass verdict or unbounded output.

Usage:
    # 1. Rejoin both headsets to the paused Warcraft HOU session (no playback):
    ..\\.conda\\python.exe qc_bounded_trial.py --rejoin-only

    # 2. Run one bounded audible Denon trial (only when operator is ready):
    ..\\.conda\\python.exe qc_bounded_trial.py --run-audible --confirm-avr-low --confirm-headsets-tracking
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import preflight
import qc_harness
import run_server


BASE = "http://127.0.0.1:18775"
ORIGIN = "http://192.168.178.54:18775"
DEFAULT_ADB = r"E:\KI\Android\platform-tools\adb.exe"
PKG = "com.tucavr.q1beta"
COMPONENT = "com.tucavr.q1beta/com.tucavr.VRActivity"
EXPECTED_VERSION_CODE = 669
EXPECTED_VERSION_NAME = "0.6.59-q1beta"
HARDWARE_TARGETS = {
    "H1": "2G0YC1ZF7V00FX",
    "H2": "2G0YC5ZG4H09BQ",
}
PREFERRED_SERIALS = {
    "H1": "192.168.178.41:5555",
    "H2": "192.168.178.43:5555",
}
MEDIA = "Warcraft.The.Beginning.3D.HOU.Testfile.mp4"
STREAM = 1
PROFILE = ("ac3", 6, 48000, "5.1(side)")
AUTOJOIN_FILE = "files/shared_autojoin.json"
START_FILE = "files/quest_audio_shared_live_start.optin"
START_BYTES = b'{"allow_plaintext_lan":true,"allow_live_output":true}'


def api(method, path, body=None, token=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with urlopen(Request(BASE + path, data=data, headers=headers, method=method), timeout=6) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else {}
    except HTTPError as exc:
        detail = exc.read(1024).decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path}: HTTP {exc.code} {detail}") from None
    except URLError as exc:
        raise RuntimeError(f"{method} {path}: {exc.reason}") from None


def adb(adb_path, serial, *args, input_bytes=None, check=True, timeout=20):
    proc = subprocess.run(
        [adb_path, "-s", serial, *args],
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    out = proc.stdout.decode("utf-8", "replace").strip()
    if check and proc.returncode != 0:
        raise RuntimeError(f"ADB failed on {serial}: {out[-300:]}")
    return proc.returncode, out


def discover_devices(adb_path):
    """Resolve H1/H2 serials by stable hardware serial, preferring :5555 on duplicates."""
    proc = subprocess.run(
        [adb_path, "devices"], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    online = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            online.append(parts[0])
    resolved = {}
    for label, expected_hw in HARDWARE_TARGETS.items():
        matches = []
        for serial in online:
            try:
                _, hw = adb(adb_path, serial, "shell", "getprop", "ro.serialno", timeout=8)
            except (RuntimeError, subprocess.SubprocessError):
                continue
            if hw == expected_hw:
                matches.append(serial)
        if not matches:
            raise RuntimeError(f"{label}: no online ADB device matches hardware ID {expected_hw}")
        preferred = PREFERRED_SERIALS.get(label)
        if preferred in matches:
            resolved[label] = preferred
        elif len(matches) == 1:
            resolved[label] = matches[0]
        else:
            raise RuntimeError(f"{label}: ambiguous ADB transports {matches}")
    if len(set(resolved.values())) != len(resolved):
        raise RuntimeError("ADB resolved both labels to the same transport")
    return resolved


def volume(adb_path, serial):
    _, out = adb(adb_path, serial, "shell", "cmd", "media_session", "volume", "--stream", "3", "--get")
    match = re.search(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]", out)
    if not match:
        raise RuntimeError(f"Could not read volume on {serial}: {out}")
    return tuple(map(int, match.groups()))


def verify_device(adb_path, serial, *, require_running, require_no_start_marker):
    _, listing = adb(adb_path, serial, "shell", "pm", "list", "packages")
    players = sorted(line.strip() for line in listing.splitlines()
                     if "tucavr" in line.lower() or "syncplayer" in line.lower())
    if players != [f"package:{PKG}"]:
        raise RuntimeError(f"{serial}: unexpected player packages: {players}")
    _, pkg_dump = adb(adb_path, serial, "shell", "dumpsys", "package", PKG)
    if (not re.search(rf"versionCode={EXPECTED_VERSION_CODE}\b", pkg_dump) or
            f"versionName={EXPECTED_VERSION_NAME}" not in pkg_dump):
        raise RuntimeError(f"{serial}: expected q1beta code {EXPECTED_VERSION_CODE}")
    _, pid = adb(adb_path, serial, "shell", "pidof", PKG, check=False)
    if require_running and not pid:
        raise RuntimeError(f"{serial}: {PKG} is not running")
    for req_file in ("files/quest_audio_shared_live.optin", "files/quest_audio_live_start_clock_policy.json"):
        adb(adb_path, serial, "shell", "run-as", PKG, "test", "-s", req_file)
    if require_no_start_marker:
        rc, _ = adb(adb_path, serial, "shell", "run-as", PKG, "test", "-e", START_FILE, check=False)
        if rc == 0:
            raise RuntimeError(f"{serial}: stale start marker exists; refusing overwrite")
    return {"serial": serial, "pid": pid or None}


def publish_file(adb_path, serial, dest, payload):
    tmp = f"files/.{Path(dest).name}.{uuid.uuid4().hex}.tmp"
    script = (
        "set -eu\n"
        "umask 077\n"
        f"dest='{dest}'\n"
        f"tmp='{tmp}'\n"
        'test ! -e "$dest"\n'
        'test ! -e "$tmp"\n'
        'cat > "$tmp"\n'
        'mv -n "$tmp" "$dest"\n'
        'test -e "$dest"\n'
        'test ! -e "$tmp"\n'
    )
    adb(adb_path, serial, "shell", "run-as", PKG, "sh", "-c", shlex.quote(script), input_bytes=payload)


def remove_owned_file(adb_path, serial, dest, expected_bytes):
    rc, content = adb(adb_path, serial, "shell", "run-as", PKG, "cat", dest, check=False)
    if rc == 0 and content.encode("utf-8") == expected_bytes:
        adb(adb_path, serial, "shell", "run-as", PKG, "rm", dest, check=False)


def pause_and_wait_idle(token, timeout=12.0):
    s = api("GET", "/api/v1/session", token=token)
    for _ in range(3):
        idle = qc_harness.check_healthy_idle(s, require_paired_ready=False)
        if idle["ok"]:
            return s, idle
        try:
            s = api("POST", "/api/v1/session",
                    {"playing": False, "expected_revision": s["revision"]}, token)
        except RuntimeError as exc:
            if "revision_conflict" not in str(exc):
                raise
            s = api("GET", "/api/v1/session", token=token)
    deadline = time.monotonic() + timeout
    last_idle = qc_harness.check_healthy_idle(s, require_paired_ready=False)
    while time.monotonic() < deadline:
        s = api("GET", "/api/v1/session", token=token)
        last_idle = qc_harness.check_healthy_idle(s, require_paired_ready=False)
        if last_idle["ok"]:
            return s, last_idle
        time.sleep(0.2)
    return s, last_idle


def do_rejoin(adb_path, devs, token, out_dir, *, media_name=MEDIA):
    s = api("GET", "/api/v1/session", token=token)
    pre_idle = qc_harness.check_healthy_idle(
        s, expected_media_name=media_name, expected_position=0.0,
        expected_stream=STREAM, require_paired_ready=False)
    if not pre_idle["ok"]:
        raise RuntimeError(f"Pre-rejoin healthy-idle check failed: {pre_idle['errors']}")
    if s.get("preload_participants_enrolled") == 2 and s.get("preload_ready") is True:
        print(json.dumps({"status": "already_ready_2_of_2", "idle": pre_idle}, indent=2))
        return 0
    if s.get("preload_participants_enrolled") != 0:
        raise RuntimeError(
            f"Expected 0 enrolled before autojoin, found {s.get('preload_participants_enrolled')}")

    media_id = s["media_id"]
    payload = json.dumps(
        {"origin": ORIGIN, "allow_http": True, "media_id": media_id, "mode": "preloaded"},
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")

    for label, serial in devs.items():
        verify_device(adb_path, serial, require_running=False, require_no_start_marker=True)
        for p in (AUTOJOIN_FILE, AUTOJOIN_FILE + ".claimed"):
            rc, _ = adb(adb_path, serial, "shell", "run-as", PKG, "test", "-e", p, check=False)
            if rc == 0:
                raise RuntimeError(f"{label}: existing {p}; refusing overwrite")

    published = []
    try:
        for label, serial in devs.items():
            publish_file(adb_path, serial, AUTOJOIN_FILE, payload)
            published.append(serial)
        for label, serial in devs.items():
            adb(adb_path, serial, "shell", "am", "start", "-W", "-n", COMPONENT, timeout=35)
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            s = api("GET", "/api/v1/session", token=token)
            if s.get("playing") is not False:
                raise RuntimeError("Session unexpectedly started playing during rejoin")
            if s.get("preload_participants_enrolled") == 2 and s.get("preload_ready") is True:
                check = qc_harness.check_healthy_idle(
                    s, expected_media_name=media_name, expected_position=0.0,
                    expected_stream=STREAM, require_paired_ready=True)
                receipt = {
                    "created_at_utc": datetime.now(timezone.utc).isoformat(),
                    "status": "rejoined_ready_2_of_2" if check["ok"] else "rejoined_not_clean",
                    "devices": devs,
                    "idle_check": check,
                }
                path = out_dir / f"rejoin-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
                path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
                print(json.dumps({"receipt": str(path), **receipt}, indent=2))
                return 0 if check["ok"] else 1
            time.sleep(1.0)
        raise RuntimeError(
            f"Timed out waiting for 2/2 ready (enrolled={s.get('preload_participants_enrolled')}, "
            f"ready={s.get('preload_ready')}, error={s.get('preload_error')})")
    except Exception:
        for serial in published:
            try:
                remove_owned_file(adb_path, serial, AUTOJOIN_FILE, payload)
            except Exception:
                pass
        raise


def do_audible_trial(adb_path, devs, token, out_dir, *, prepare_seconds, arm_seconds, hold_seconds, max_total_seconds, media_name=MEDIA):
    profile = run_server.load_profile()
    endpoint_report = preflight.check_wasapi_endpoint(profile)
    if not endpoint_report["ok"]:
        raise RuntimeError(f"Endpoint preflight failed: {endpoint_report['error']}")

    s = api("GET", "/api/v1/session", token=token)
    pre_idle = qc_harness.check_healthy_idle(
        s, expected_media_name=media_name, expected_position=0.0,
        expected_stream=STREAM, require_paired_ready=True)
    if not pre_idle["ok"]:
        raise RuntimeError(f"Pre-trial healthy-idle check failed: {pre_idle['errors']}")
    initial_media_gen = s.get("media_generation")

    tracks = api("GET", "/api/v1/session/audio-tracks", token=token)
    if tracks.get("selected_audio_stream") != STREAM:
        raise RuntimeError("stream 1 is not selected")
    selected = next((x for x in tracks.get("streams", []) if x.get("index") == STREAM), None)
    if not selected or (selected.get("codec_name"), selected.get("channels"),
                        selected.get("sample_rate"), selected.get("channel_layout")) != PROFILE:
        raise RuntimeError("selected stream is not AC-3 5.1(side), 48 kHz")

    before_vol = {}
    for label, serial in devs.items():
        verify_device(adb_path, serial, require_running=True, require_no_start_marker=True)
        before_vol[label] = volume(adb_path, serial)[0]

    captures = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    attempt_marker = "start marker claimed live_output=true"
    for label, serial in devs.items():
        log_path = out_dir / f"audible-log-{label}-{stamp}.log"
        handle = log_path.open("wb")
        proc = subprocess.Popen(
            [adb_path, "-s", serial, "logcat", "-v", "threadtime", "-T", "1", "-s", "SharedAudioDiag:I"],
            stdout=handle, stderr=subprocess.STDOUT)
        captures.append({"label": label, "serial": serial, "path": log_path, "handle": handle, "proc": proc})

    expiry_event = threading.Event()

    def _on_independent_expiry(_reason):
        expiry_event.set()
        try:
            exp_tok = api("POST", "/api/v1/local-control", {})["token"]
            try:
                cur = api("GET", "/api/v1/session", token=exp_tok)
                if cur.get("playing") is True:
                    api("POST", "/api/v1/session",
                        {"playing": False, "expected_revision": cur["revision"]}, exp_tok)
            finally:
                api("POST", "/api/v1/local-control/release", {}, exp_tok)
        except Exception:
            pass

    marker_published = False
    play_observed = False
    committed = False
    error = None
    route_events = []
    prestart_events = []
    last_summary = None
    observed_epoch = None
    observed_ticket_gen = None
    final_snapshot = None
    final_idle = None
    after_vol = {}

    def _read_diag(label_filter=None):
        result = {}
        for cap in captures:
            if label_filter and cap["label"] != label_filter:
                continue
            try:
                lines = cap["path"].read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            result[cap["label"]] = {
                "correlated": qc_harness.correlate_client_events(
                    lines,
                    expected_epoch=observed_epoch,
                    expected_generation=observed_ticket_gen,
                    attempt_start_marker=attempt_marker if cap["label"] == "H1" else None,
                ),
                "events": [line for line in lines if "SharedAudioDiag:" in line][-80:],
            }
        return result

    try:
        with qc_harness.TrialExpiryGuard(max_total_seconds, _on_independent_expiry) as guard:
            # Re-verify healthy idle immediately before publishing the marker.
            s_check = api("GET", "/api/v1/session", token=token)
            pre_pub = qc_harness.check_healthy_idle(
                s_check, expected_media_name=media_name, expected_media_generation=initial_media_gen,
                expected_position=0.0, expected_stream=STREAM, require_paired_ready=True)
            if not pre_pub["ok"]:
                raise RuntimeError(f"Pre-publish idle check failed: {pre_pub['errors']}")

            publish_file(adb_path, devs["H1"], START_FILE, START_BYTES)
            marker_published = True

            t0 = time.monotonic()
            prep_deadline = t0 + prepare_seconds
            route_prepared = False
            while time.monotonic() < prep_deadline and not expiry_event.is_set():
                s = api("GET", "/api/v1/session", token=token)
                route = s.get("quest_audio") or {}
                ticket = route.get("live_start_ticket") or {}
                if observed_epoch is None and route.get("epoch") is not None:
                    observed_epoch = route.get("epoch")
                if observed_ticket_gen is None and ticket.get("generation") is not None:
                    observed_ticket_gen = ticket.get("generation")
                snap = {
                    "elapsed": round(time.monotonic() - t0, 3),
                    "phase": route.get("phase"),
                    "mode": route.get("mode"),
                    "epoch": route.get("epoch"),
                    "ticket_phase": ticket.get("phase"),
                    "ticket_gen": ticket.get("generation"),
                    "output_committed": ticket.get("output_committed"),
                    "playing": s.get("playing"),
                    "enrolled": s.get("preload_participants_enrolled"),
                    "ready": s.get("preload_ready"),
                    "audio_error": bool(s.get("audio_error")),
                }
                if snap != last_summary:
                    prestart_events.append(snap)
                    last_summary = snap
                if (route.get("mode") == "live_pcm_51_v1" and
                        route.get("phase") in ("await_attach", "playing") and
                        ticket.get("phase") in ("preparing", "scheduled", "released", "consumed")):
                    route_prepared = True
                diag = _read_diag()
                h1c = diag["H1"]["correlated"]
                h2c = diag["H2"]["correlated"]
                if h1c["sender_preattach_failed"] or h2c["sender_preattach_failed"]:
                    raise RuntimeError("prestart native sender attach failed")
                if h1c["armed_ack_failed"] or h1c["muted_ack_failed"] or h2c["armed_ack_failed"] or h2c["muted_ack_failed"]:
                    raise RuntimeError("headset arm or mute acknowledgement failed")
                if route.get("phase") == "revoking":
                    raise RuntimeError("route revoked during preparation")
                if (route_prepared and h1c["armed_ack_accepted"] and h2c["armed_ack_accepted"] and
                        h1c["muted_ack_accepted"] and h2c["muted_ack_accepted"] and
                        h1c["sender_preattach_succeeded"]):
                    if s.get("playing") is True:
                        play_observed = True
                    break
                if s.get("playing") is not False:
                    raise RuntimeError("session started playing before arm/mute/attach verification")
                time.sleep(0.1)
            else:
                if expiry_event.is_set():
                    raise RuntimeError("independent trial expiry fired during preparation")
                raise RuntimeError("paired mute gates and H1 sender pre-attach did not complete in time")

            arm_deadline = time.monotonic() + arm_seconds
            while time.monotonic() < arm_deadline and not expiry_event.is_set():
                s = api("GET", "/api/v1/session", token=token)
                route = s.get("quest_audio") or {}
                ticket = route.get("live_start_ticket") or {}
                if s.get("playing") is True:
                    play_observed = True
                event = {
                    "elapsed": round(time.monotonic() - t0, 3),
                    "phase": route.get("phase"),
                    "mode": route.get("mode"),
                    "ticket_phase": ticket.get("phase"),
                    "output_committed": ticket.get("output_committed"),
                    "playing": s.get("playing"),
                    "enrolled": s.get("preload_participants_enrolled"),
                    "ready": s.get("preload_ready"),
                    "audio_error": bool(s.get("audio_error")),
                }
                if event != last_summary:
                    route_events.append(event)
                    last_summary = event
                hold_check = qc_harness.check_committed_hold(
                    s,
                    expected_epoch=observed_epoch,
                    expected_ticket_generation=observed_ticket_gen,
                    expected_media_generation=initial_media_gen,
                )
                if hold_check["ok"]:
                    committed = True
                    break
                if (s.get("preload_ready") is not True or
                        s.get("preload_participants_enrolled") != 2 or
                        s.get("audio_error") or
                        route.get("phase") == "revoking" or
                        route.get("mode") != "live_pcm_51_v1"):
                    error = "route revoked or readiness lost before output commit"
                    break
                time.sleep(0.1)

            if not committed and not error:
                error = ("independent trial expiry fired before commit"
                         if expiry_event.is_set()
                         else "app-scheduled start did not commit output within arm window")

            if committed:
                hold_deadline = time.monotonic() + hold_seconds
                while time.monotonic() < hold_deadline and not expiry_event.is_set():
                    s = api("GET", "/api/v1/session", token=token)
                    hold_check = qc_harness.check_committed_hold(
                        s,
                        expected_epoch=observed_epoch,
                        expected_ticket_generation=observed_ticket_gen,
                        expected_media_generation=initial_media_gen,
                    )
                    if not hold_check["ok"]:
                        error = f"committed hold broken: {hold_check['errors']}"
                        break
                    time.sleep(0.1)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            final_snapshot, final_idle = pause_and_wait_idle(token)
        except Exception as exc:
            error = error or f"pause/teardown error: {exc}"
        for serial in devs.values():
            try:
                remove_owned_file(adb_path, serial, START_FILE, START_BYTES)
            except Exception as exc:
                error = error or f"marker cleanup error: {exc}"
        for label, serial in devs.items():
            try:
                after_vol[label] = volume(adb_path, serial)[0]
            except Exception as exc:
                error = error or f"volume readback error: {exc}"
        for cap in captures:
            try:
                if cap["proc"].poll() is None:
                    cap["proc"].terminate()
                cap["proc"].wait(timeout=3)
            except Exception:
                try:
                    cap["proc"].kill()
                except Exception:
                    pass
            try:
                cap["handle"].close()
            except Exception:
                pass

    diag_final = _read_diag()
    teardown_ok = bool(final_idle and final_idle["ok"])
    receipt = {
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "endpoint": endpoint_report,
        "observed_epoch": observed_epoch,
        "observed_ticket_generation": observed_ticket_gen,
        "marker_published": marker_published,
        "app_scheduled_play_observed": play_observed,
        "output_committed": committed,
        "hold_seconds": hold_seconds,
        "independent_expiry_fired": expiry_event.is_set(),
        "prestart_events": prestart_events,
        "route_events": route_events,
        "final_idle_check": final_idle,
        "teardown_clean": teardown_ok,
        "headset_volume_before": before_vol,
        "headset_volume_after": after_vol,
        "headset_volume_unchanged": before_vol == after_vol and bool(before_vol),
        "client_diag": diag_final,
        "error": error,
    }
    path = out_dir / f"bounded-audible-trial-{stamp}.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"receipt": str(path), **receipt}, indent=2))
    return 0 if (error is None and committed and teardown_ok) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default=DEFAULT_ADB)
    parser.add_argument("--out-dir", default=str(Path(__file__).resolve().parent.parent / "diagnostics" / "trials"))
    parser.add_argument("--rejoin-only", action="store_true")
    parser.add_argument("--run-audible", action="store_true")
    parser.add_argument("--confirm-avr-low", action="store_true")
    parser.add_argument("--confirm-headsets-tracking", action="store_true")
    parser.add_argument("--prepare-seconds", type=float, default=12.0)
    parser.add_argument("--arm-seconds", type=float, default=25.0)
    parser.add_argument("--hold-seconds", type=float, default=8.0)
    parser.add_argument("--max-total-seconds", type=float, default=45.0)
    parser.add_argument("--media", default=MEDIA)
    args = parser.parse_args(argv)

    if args.rejoin_only == args.run_audible:
        parser.error("choose exactly one of --rejoin-only or --run-audible")
    if args.run_audible and (not args.confirm_avr_low or not args.confirm_headsets_tracking):
        parser.error("--run-audible requires --confirm-avr-low and --confirm-headsets-tracking")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    devs = discover_devices(args.adb)
    token = api("POST", "/api/v1/local-control", {})["token"]
    try:
        if args.rejoin_only:
            return do_rejoin(args.adb, devs, token, out_dir, media_name=args.media)
        return do_audible_trial(
            args.adb, devs, token, out_dir,
            prepare_seconds=args.prepare_seconds,
            arm_seconds=args.arm_seconds,
            hold_seconds=args.hold_seconds,
            max_total_seconds=args.max_total_seconds,
            media_name=args.media,
        )
    finally:
        try:
            api("POST", "/api/v1/local-control/release", {}, token)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
