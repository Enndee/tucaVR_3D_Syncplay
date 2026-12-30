"""Shared read-only preflight validation and runtime receipts for the shared server.

This module validates a saved profile, strict live-audio policy JSON, stable
Windows WASAPI endpoint identity, and TCP/UDP port availability without
opening any audio stream, mutating configuration, or disrupting a running
listener. Explicit backup-preserving endpoint updates are opt-in helpers.
"""

from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sys

try:
    from .discovery import PORT as DISCOVERY_PORT
    from .live_audio_pipeline_config import load_ticketed_live_audio_pipeline
    from .wasapi_live_endpoints import list_six_channel_wasapi_endpoints
except ImportError:
    from discovery import PORT as DISCOVERY_PORT
    from live_audio_pipeline_config import load_ticketed_live_audio_pipeline
    from wasapi_live_endpoints import list_six_channel_wasapi_endpoints


SERVER_BUILD_ID = "shared-server-2026-12-29-phase-ab"


def endpoint_id_fingerprint(endpoint_id):
    """Return a redacted deterministic fingerprint for a Windows endpoint ID."""
    if not isinstance(endpoint_id, str) or not endpoint_id.strip():
        return None
    normalized = endpoint_id.strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    # Keep the trailing 12 alphanumeric characters only when shaped like a GUID
    # suffix so operators can correlate with Windows diagnostics without logging
    # the full endpoint identifier.
    stripped = normalized.rstrip("}")
    tail = stripped[-12:] if len(stripped) >= 12 else stripped
    return {"sha256_16": digest, "id_tail": tail}


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _parse_saved_index(value):
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value.strip())
    return None


def _address_in_use(exc):
    return (getattr(exc, "winerror", None) == 10048 or
            getattr(exc, "errno", None) in (errno.EADDRINUSE, 10048))


def _check_tcp_bindable(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.bind((host, port))
        return False, None
    except OSError as exc:
        if _address_in_use(exc):
            return True, f"TCP {host}:{port} already in use"
        return True, f"TCP {host}:{port} bind check failed: {exc}"
    finally:
        sock.close()


def _check_udp_bindable(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.bind((host, port))
        return False, None
    except OSError as exc:
        if _address_in_use(exc):
            return True, f"UDP {host}:{port} already in use"
        return True, f"UDP {host}:{port} bind check failed: {exc}"
    finally:
        sock.close()


def _is_existing_shared_server(port):
    """Best-effort read-only check whether an active TCP port serves /api/v1/session."""
    from urllib.error import HTTPError, URLError
    from urllib.request import urlopen

    try:
        with urlopen(f"http://127.0.0.1:{port}/api/v1/session", timeout=1.0) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
                if isinstance(payload, dict) and "revision" in payload:
                    return True
    except HTTPError as exc:
        # 401/403 from an authenticated shared server still proves HTTP presence.
        if exc.code in (401, 403):
            return True
    except (URLError, OSError, ValueError, json.JSONDecodeError):
        pass
    return False


def check_listener_ports(bind_host, http_port, *, check_discovery=True,
                         discovery_port=DISCOVERY_PORT):
    """Check whether TCP HTTP and UDP discovery ports are currently free."""
    http_in_use, http_error = _check_tcp_bindable(bind_host, http_port)
    discovery_in_use = False
    discovery_error = None
    if check_discovery:
        discovery_in_use, discovery_error = _check_udp_bindable("0.0.0.0", discovery_port)
    conflicts = []
    if http_in_use:
        shared_server_detected = _is_existing_shared_server(http_port)
        conflicts.append({
            "resource": "http",
            "host": bind_host,
            "port": http_port,
            "detail": http_error,
            "existing_shared_server": shared_server_detected,
        })
    if discovery_in_use:
        conflicts.append({
            "resource": "discovery",
            "host": "0.0.0.0",
            "port": discovery_port,
            "detail": discovery_error,
        })
    return {
        "ok": not conflicts,
        "http_port_in_use": http_in_use,
        "discovery_port_in_use": discovery_in_use,
        "conflicts": conflicts,
    }


def check_profile_paths(profile):
    """Validate configured shared roots and optional calibration file exist."""
    missing_roots = []
    for root in profile.get("roots", ()):
        if not Path(root).is_dir():
            missing_roots.append(root)
    calibration = profile.get("calibration")
    calibration_missing = calibration is not None and not Path(calibration).is_file()
    errors = []
    if missing_roots:
        errors.append("missing shared root(s): " + ", ".join(missing_roots))
    if calibration_missing:
        errors.append("calibration file is missing: " + str(calibration))
    return {
        "ok": not errors,
        "missing_roots": missing_roots,
        "calibration_missing": calibration_missing,
        "errors": errors,
    }


def check_policy_and_build_pipeline(profile):
    """Validate strict live-audio policy JSON and construct closed pipeline.

    Returns ``(report_dict, pipeline_or_none)``. When ``quest_live`` is False,
    succeeds with ``required=False``. Never opens an audio endpoint.
    """
    if not profile.get("quest_live"):
        return {
            "required": False,
            "ok": True,
            "policy_sha256": None,
            "effective_clock_limits": None,
            "error": None,
        }, None

    policy_file = str(profile.get("quest_audio_policy_file", "")).strip()
    if not policy_file:
        return {
            "required": True,
            "ok": False,
            "policy_sha256": None,
            "effective_clock_limits": None,
            "error": "ticketed live audio requires quest_audio_policy_file",
        }, None

    endpoint_id = str(profile.get("quest_endpoint", "")).strip()
    if not endpoint_id:
        return {
            "required": True,
            "ok": False,
            "policy_sha256": None,
            "effective_clock_limits": None,
            "error": "ticketed live audio requires an explicit quest_endpoint",
        }, None

    saved_index = _parse_saved_index(profile.get("quest_device_index"))
    if saved_index is None:
        return {
            "required": True,
            "ok": False,
            "policy_sha256": None,
            "effective_clock_limits": None,
            "error": "ticketed live audio requires an explicit nonnegative quest_device_index",
        }, None

    try:
        resolved_path = Path(policy_file).resolve(strict=True)
        policy_sha256 = _sha256_file(resolved_path)
        raw_policy = json.loads(resolved_path.read_text(encoding="utf-8"))
        pipeline = load_ticketed_live_audio_pipeline(
            str(resolved_path), endpoint_id=endpoint_id, device_index=saved_index)
    except (OSError, ValueError, TypeError, RuntimeError, json.JSONDecodeError) as exc:
        return {
            "required": True,
            "ok": False,
            "policy_sha256": None,
            "effective_clock_limits": None,
            "error": str(exc),
        }, None

    effective_clock_limits = {
        "portaudio_clock_policy": raw_policy.get("portaudio_clock_policy"),
        "live_start_clock_policy": raw_policy.get("live_start_clock_policy"),
        "live_start_pipeline_policy": raw_policy.get("live_start_pipeline_policy"),
        "output": raw_policy.get("output"),
        "pipeline_timing": {
            key: raw_policy.get("pipeline", {}).get(key)
            for key in (
                "presentation_lead_ns",
                "arming_window_ns",
                "submit_ahead_ns",
                "queue_owner_poll_seconds",
                "max_lateness_ns",
                "startup_timeout_seconds",
                "drain_timeout_seconds",
            )
        },
    }
    return {
        "required": True,
        "ok": True,
        "policy_sha256": policy_sha256,
        "effective_clock_limits": effective_clock_limits,
        "error": None,
    }, pipeline


def _safe_candidate_summary(candidate):
    return {
        "name": candidate.get("name"),
        "device_index": candidate.get("device_index"),
        "fingerprint": endpoint_id_fingerprint(candidate.get("endpoint_id")),
        "max_output_channels": candidate.get("max_output_channels"),
        "sample_rate": candidate.get("sample_rate"),
        "dtype": candidate.get("dtype"),
        "channels": candidate.get("channels"),
    }


def check_wasapi_endpoint(profile, *, endpoint_lister=None):
    """Compare the saved stable endpoint ID against live 6-channel WASAPI discovery.

    Matches by full endpoint ID, never by name or Windows default output. If
    only the enumeration index shifted, returns ``ok=True`` with
    ``status='index_shifted'`` and the resolved index.
    """
    if not profile.get("quest_live"):
        return {
            "required": False,
            "ok": True,
            "status": "not_required",
            "saved_device_index": None,
            "resolved_device_index": None,
            "saved_fingerprint": None,
            "candidates": [],
            "error": None,
        }

    saved_endpoint_id = str(profile.get("quest_endpoint", "")).strip()
    saved_index = _parse_saved_index(profile.get("quest_device_index"))
    saved_fp = endpoint_id_fingerprint(saved_endpoint_id)

    lister = endpoint_lister or list_six_channel_wasapi_endpoints
    try:
        candidates = list(lister())
    except Exception as exc:
        return {
            "required": True,
            "ok": False,
            "status": "discovery_failed",
            "saved_device_index": saved_index,
            "resolved_device_index": None,
            "saved_fingerprint": saved_fp,
            "candidates": [],
            "error": f"WASAPI enumeration failed: {exc}",
        }

    summaries = [_safe_candidate_summary(item) for item in candidates]
    if not candidates:
        return {
            "required": True,
            "ok": False,
            "status": "no_compatible_endpoint",
            "saved_device_index": saved_index,
            "resolved_device_index": None,
            "saved_fingerprint": saved_fp,
            "candidates": [],
            "error": "no unique 48 kHz float32 6-channel WASAPI output found",
        }

    matches = [item for item in candidates if item.get("endpoint_id") == saved_endpoint_id]
    if len(matches) > 1:
        return {
            "required": True,
            "ok": False,
            "status": "ambiguous_endpoint_id",
            "saved_device_index": saved_index,
            "resolved_device_index": None,
            "saved_fingerprint": saved_fp,
            "candidates": summaries,
            "error": "multiple WASAPI candidates reported the same endpoint ID",
        }

    if len(matches) == 1:
        match = matches[0]
        resolved_index = match.get("device_index")
        if type(resolved_index) is not int or resolved_index < 0:
            return {
                "required": True,
                "ok": False,
                "status": "invalid_resolved_index",
                "saved_device_index": saved_index,
                "resolved_device_index": None,
                "saved_fingerprint": saved_fp,
                "candidates": summaries,
                "error": "matched endpoint reported an invalid WASAPI index",
            }
        status = "exact_match" if resolved_index == saved_index else "index_shifted"
        return {
            "required": True,
            "ok": True,
            "status": status,
            "saved_device_index": saved_index,
            "resolved_device_index": resolved_index,
            "saved_fingerprint": saved_fp,
            "resolved_name": match.get("name"),
            "candidates": summaries,
            "error": None,
        }

    # No full-ID match: explain explicitly if the same index now has a different ID.
    same_index = [item for item in candidates if item.get("device_index") == saved_index]
    if same_index:
        actual_fp = endpoint_id_fingerprint(same_index[0].get("endpoint_id"))
        return {
            "required": True,
            "ok": False,
            "status": "endpoint_identity_changed_at_index",
            "saved_device_index": saved_index,
            "resolved_device_index": None,
            "saved_fingerprint": saved_fp,
            "candidates": summaries,
            "error": (
                f"saved WASAPI index {saved_index} now identifies a different endpoint "
                f"(saved tail={saved_fp['id_tail'] if saved_fp else None}, "
                f"live tail={actual_fp['id_tail'] if actual_fp else None}); "
                "explicit reselection required"
            ),
        }

    return {
        "required": True,
        "ok": False,
        "status": "saved_endpoint_unavailable",
        "saved_device_index": saved_index,
        "resolved_device_index": None,
        "saved_fingerprint": saved_fp,
        "candidates": summaries,
        "error": (
            f"saved endpoint (tail={saved_fp['id_tail'] if saved_fp else None}) "
            "is not present among compatible 6-channel WASAPI outputs"
        ),
    }


def run_preflight(profile, *, endpoint_lister=None, port_checker=None):
    """Run all read-only preflight checks and return ``(report, pipeline_or_none)``."""
    bind_host = "0.0.0.0" if profile["allow_lan"] else "127.0.0.1"
    paths_report = check_profile_paths(profile)
    policy_report, pipeline = check_policy_and_build_pipeline(profile)
    endpoint_report = check_wasapi_endpoint(profile, endpoint_lister=endpoint_lister)
    if port_checker is not None:
        listener_report = port_checker(bind_host, profile["port"], profile["discovery"])
    else:
        listener_report = check_listener_ports(
            bind_host, profile["port"], check_discovery=profile["discovery"])

    mode = ("Quest silent receiver" if profile["quest_silent"] else
            ("ticketed Quest PCM" if profile["quest_live"] else "no Quest audio"))
    profile_report = {
        "ok": paths_report["ok"],
        "bind_host": bind_host,
        "port": profile["port"],
        "roots": profile["roots"],
        "calibration_shared": profile["calibration"] is not None,
        "lan_discovery": profile["discovery"],
        "no_code_join": profile["allow_no_code"],
        "preload_participants": profile["preload_participants"],
        "audio_mode": mode,
        "paths": paths_report,
    }
    report = {
        "ok": bool(profile_report["ok"] and policy_report["ok"] and endpoint_report["ok"]),
        "profile": profile_report,
        "policy": policy_report,
        "endpoint": endpoint_report,
        "listener": listener_report,
    }
    return report, pipeline


def build_runtime_receipt(profile, preflight_report, *, process_start_utc=None,
                          build_id=SERVER_BUILD_ID):
    """Build a redacted runtime receipt comparing active config and resolved output."""
    if process_start_utc is None:
        process_start_utc = datetime.now(timezone.utc).isoformat()
    policy = preflight_report.get("policy") or {}
    endpoint = preflight_report.get("endpoint") or {}
    prof = preflight_report.get("profile") or {}
    return {
        "process_start_utc": process_start_utc,
        "build_id": build_id,
        "audio_mode": prof.get("audio_mode"),
        "bind_host": prof.get("bind_host"),
        "port": prof.get("port"),
        "preload_participants": prof.get("preload_participants"),
        "lan_discovery": prof.get("lan_discovery"),
        "no_code_join": prof.get("no_code_join"),
        "loaded_policy_sha256": policy.get("policy_sha256"),
        "effective_clock_limits": policy.get("effective_clock_limits"),
        "endpoint_status": endpoint.get("status"),
        "endpoint_fingerprint": endpoint.get("saved_fingerprint"),
        "saved_device_index": endpoint.get("saved_device_index"),
        "resolved_device_index": endpoint.get("resolved_device_index"),
    }


def save_endpoint_selection_with_backup(config_path, candidate):
    """Persist a verified endpoint selection after backing up the prior config."""
    path = Path(config_path)
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("server configuration must be a JSON object")
    endpoint_id = candidate.get("endpoint_id")
    device_index = candidate.get("device_index")
    if not isinstance(endpoint_id, str) or not endpoint_id.strip():
        raise ValueError("candidate endpoint_id must be a non-empty string")
    if type(device_index) is not int or device_index < 0:
        raise ValueError("candidate device_index must be a nonnegative integer")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = path.with_name(f"{path.stem}.backup-{timestamp}{path.suffix}")
    shutil.copy2(path, backup_path)

    data["quest_endpoint"] = endpoint_id.strip()
    data["quest_device_index"] = str(device_index)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return backup_path


__all__ = [
    "SERVER_BUILD_ID",
    "build_runtime_receipt",
    "check_listener_ports",
    "check_policy_and_build_pipeline",
    "check_profile_paths",
    "check_wasapi_endpoint",
    "endpoint_id_fingerprint",
    "run_preflight",
    "save_endpoint_selection_with_backup",
]
