"""Run the shared server from its saved JSON profile without opening the GUI.

Example:
    python shared_server/run_server.py
    python shared_server/run_server.py --config C:/path/to/server.json --check-config

The saved profile is the same one used by ``gui.py``. No configuration is
rewritten by this command. Ticketed live audio requires the explicit
``--confirm-audible`` launch flag; silent Quest audio never opens an output.
"""

import argparse
import faulthandler
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading


CONFIG = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "tucaVR-shared-server.json"
DEFAULT_CALIBRATION = Path(__file__).resolve().parent.parent / "calibration" / "Audio_Video_Sync_Test.mp4"


def _config_bool(config, name, default):
    value = config.get(name, default)
    if type(value) is not bool:
        raise ValueError(name + " must be a JSON boolean")
    return value


def load_profile(config_path=None):
    """Load and validate server options without creating sockets or audio output."""
    path = Path(config_path) if config_path is not None else CONFIG
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("server configuration cannot be read") from exc
    if not isinstance(config, dict):
        raise ValueError("server configuration must be a JSON object")

    try:
        key = bytes.fromhex(config["key"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("server configuration must contain a 32-byte hex key") from None
    if len(key) != 32:
        raise ValueError("server configuration must contain a 32-byte hex key")

    roots = config.get("roots", [])
    if not isinstance(roots, list) or any(not isinstance(root, str) or not root.strip() for root in roots):
        raise ValueError("roots must be an array of non-empty paths")
    roots = [root.strip() for root in roots]

    include_calibration = _config_bool(config, "include_calibration", True)
    calibration_value = config.get("calibration", str(DEFAULT_CALIBRATION))
    if not isinstance(calibration_value, str):
        raise ValueError("calibration must be a path string")
    calibration = calibration_value.strip() if include_calibration else None
    if include_calibration and not calibration:
        raise ValueError("choose a calibration file or disable calibration sharing")
    if not roots and not calibration:
        raise ValueError("add a shared folder or enable a calibration file")

    allow_lan = _config_bool(config, "allow_lan", True)
    discovery = _config_bool(config, "enable_lan_discovery", True)
    allow_no_code = _config_bool(config, "allow_no_code_join", True)
    pc_audio = _config_bool(config, "pc_audio_enabled", False)
    quest_silent = _config_bool(config, "quest_audio_silent", False)
    quest_live = _config_bool(config, "quest_audio_live_enabled", False)
    if pc_audio:
        raise ValueError("shared-session PC audio is disabled until its backend lifecycle is qualified")
    if quest_silent and quest_live:
        raise ValueError("choose exactly one Quest audio route")
    if (discovery or allow_no_code) and not allow_lan:
        raise ValueError("LAN discovery and no-code join require Allow LAN")

    port = config.get("port", 18775)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    participants = config.get("preload_participants", 2)
    if type(participants) is not int or participants not in (1, 2):
        raise ValueError("preload_participants must be 1 or 2")

    return {
        "key": key,
        "roots": roots,
        "calibration": calibration,
        "allow_lan": allow_lan,
        "discovery": discovery,
        "allow_no_code": allow_no_code,
        "pc_audio": pc_audio,
        "quest_silent": quest_silent,
        "quest_live": quest_live,
        "quest_audio_policy_file": config.get("quest_audio_policy_file", ""),
        "quest_endpoint": config.get("quest_endpoint", ""),
        "quest_device_index": config.get("quest_device_index", ""),
        "port": port,
        "preload_participants": participants,
    }


def profile_summary(profile):
    """Return a safe summary that excludes the server key and audio policy."""
    mode = "Quest silent receiver" if profile["quest_silent"] else (
        "ticketed Quest PCM" if profile["quest_live"] else "no Quest audio")
    return {
        "bind_host": "0.0.0.0" if profile["allow_lan"] else "127.0.0.1",
        "port": profile["port"],
        "roots": profile["roots"],
        "calibration_shared": profile["calibration"] is not None,
        "lan_discovery": profile["discovery"],
        "no_code_join": profile["allow_no_code"],
        "preload_participants": profile["preload_participants"],
        "audio_mode": mode,
    }


def create_configured_server(profile, *, confirm_audible=False,
                             endpoint_lister=None, skip_endpoint_check=False):
    """Build the listener and optional discovery responder from a validated profile."""
    try:
        from .server import create_server
        from .discovery import DiscoveryResponder
        from .quest_audio_observer import observer_token_from_key
        from .live_audio_pipeline_config import load_ticketed_live_audio_pipeline
        from .preflight import (
            build_runtime_receipt,
            check_wasapi_endpoint,
            run_preflight,
        )
        from .route_epoch_store import reserve_route_epoch_range
    except ImportError:
        from server import create_server
        from discovery import DiscoveryResponder
        from quest_audio_observer import observer_token_from_key
        from live_audio_pipeline_config import load_ticketed_live_audio_pipeline
        from preflight import (
            build_runtime_receipt,
            check_wasapi_endpoint,
            run_preflight,
        )
        from route_epoch_store import reserve_route_epoch_range

    host = "0.0.0.0" if profile["allow_lan"] else "127.0.0.1"
    observer_token = None
    if profile["quest_silent"]:
        observer_token = os.environ.get("QUEST_AUDIO_OBSERVER_TOKEN") or observer_token_from_key(profile["key"])

    live = None
    live_pipeline = None
    runtime_receipt = None
    if profile["quest_live"]:
        if confirm_audible is not True:
            raise ValueError("ticketed live audio requires the explicit --confirm-audible flag")
        endpoint = profile["quest_endpoint"]
        index_value = profile["quest_device_index"]
        try:
            index = int(index_value)
        except (TypeError, ValueError):
            raise ValueError("ticketed live audio requires an explicit WASAPI index") from None
        if not skip_endpoint_check:
            endpoint_report = check_wasapi_endpoint(
                profile, endpoint_lister=endpoint_lister)
            if not endpoint_report["ok"]:
                raise RuntimeError(
                    "endpoint preflight failed: " + (endpoint_report["error"] or endpoint_report["status"]))
            index = endpoint_report["resolved_device_index"]
        live_pipeline = load_ticketed_live_audio_pipeline(
            profile["quest_audio_policy_file"], endpoint_id=endpoint, device_index=index)
        live = {"endpoint": endpoint, "device_index": index, "confirm_audible": True}
        if not skip_endpoint_check:
            preflight_report = {
                "profile": profile_summary(profile),
                "policy": {"policy_sha256": None, "effective_clock_limits": None},
                "endpoint": endpoint_report,
            }
            runtime_receipt = build_runtime_receipt(profile, preflight_report)

    route_epoch_range = (reserve_route_epoch_range()
                         if profile["quest_silent"] or profile["quest_live"] else None)

    calibration_store_path = Path(CONFIG).with_name("tucaVR-shared-server-calibration.json")
    streaming_audio = None
    if profile["quest_live"]:
        try:
            from .streaming_avr_audio import StreamingAvrAudioPlayer
        except ImportError:
            from streaming_avr_audio import StreamingAvrAudioPlayer
        streaming_audio = StreamingAvrAudioPlayer(
            saved_endpoint_id=profile["quest_endpoint"].strip()
        )
    server = create_server(
        host, profile["port"], profile["roots"], profile["key"],
        enable_audio=profile["pc_audio"],
        calibration_file=profile["calibration"],
        allow_no_code=profile["allow_no_code"],
        preload_participants=profile["preload_participants"],
        audio_owner="pc" if profile["pc_audio"] else "none",
        quest_audio_silent=profile["quest_silent"],
        quest_audio_observer_token=observer_token,
        quest_audio_live=live,
        _ticketed_live_pipeline=live_pipeline,
        _quest_audio_route_epoch_range=route_epoch_range,
        calibration_store_path=calibration_store_path,
        dynamic_roster=True,
        streaming_audio=streaming_audio,
    )
    if runtime_receipt is not None:
        server.runtime_receipt = runtime_receipt
    discovery = None
    try:
        if profile["discovery"]:
            discovery = DiscoveryResponder(server.server_port)
            discovery.start()
    except Exception:
        if discovery is not None:
            discovery.close()
        server.server_close()
        raise
    return server, discovery


def serve_until_stopped(server, discovery=None, *, stop_event=None):
    """Serve on a worker thread and close all listeners after SIGINT/SIGTERM."""
    stopping = stop_event or threading.Event()
    thread = threading.Thread(target=server.serve_forever, name="shared-server", daemon=True)
    thread.start()
    try:
        stopping.wait()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        if discovery is not None:
            discovery.close()
        server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(CONFIG), help="saved server JSON profile")
    parser.add_argument("--check-config", action="store_true", help="validate profile, policy, endpoint and port availability without opening sockets or audio")
    parser.add_argument("--detect-endpoints", action="store_true", help="list compatible 6-channel WASAPI endpoints (read-only)")
    parser.add_argument("--select-endpoint-index", type=int, default=None, help="explicitly persist the verified endpoint at this WASAPI index (creates a backup first)")
    parser.add_argument("--require-free-ports", action="store_true", help="fail --check-config if HTTP or discovery ports are already in use")
    parser.add_argument("--confirm-audible", action="store_true", help="allow an explicitly configured Quest-to-WASAPI live audio route to open output")
    args = parser.parse_args(argv)
    try:
        from .preflight import (
            build_runtime_receipt,
            endpoint_id_fingerprint,
            run_preflight,
            save_endpoint_selection_with_backup,
        )
        from .wasapi_live_endpoints import list_six_channel_wasapi_endpoints
    except ImportError:
        from preflight import (
            build_runtime_receipt,
            endpoint_id_fingerprint,
            run_preflight,
            save_endpoint_selection_with_backup,
        )
        from wasapi_live_endpoints import list_six_channel_wasapi_endpoints
    try:
        if args.detect_endpoints:
            candidates = list_six_channel_wasapi_endpoints()
            redacted = [
                {
                    "name": item.get("name"),
                    "device_index": item.get("device_index"),
                    "fingerprint": endpoint_id_fingerprint(item.get("endpoint_id")),
                    "channels": item.get("channels"),
                    "sample_rate": item.get("sample_rate"),
                    "dtype": item.get("dtype"),
                }
                for item in candidates
            ]
            print(json.dumps({"candidates": redacted}, indent=2, sort_keys=True))
            return 0
        if args.select_endpoint_index is not None:
            candidates = list_six_channel_wasapi_endpoints()
            matches = [item for item in candidates if item.get("device_index") == args.select_endpoint_index]
            if len(matches) != 1:
                raise ValueError(
                    f"expected exactly one compatible WASAPI endpoint at index {args.select_endpoint_index}; found {len(matches)}")
            backup_path = save_endpoint_selection_with_backup(args.config, matches[0])
            print(json.dumps({
                "updated_config": str(Path(args.config)),
                "backup_config": str(backup_path),
                "name": matches[0].get("name"),
                "device_index": matches[0].get("device_index"),
                "fingerprint": endpoint_id_fingerprint(matches[0].get("endpoint_id")),
            }, indent=2, sort_keys=True))
            return 0
        profile = load_profile(args.config)
        if args.check_config:
            report, _ = run_preflight(profile)
            summary = dict(profile_summary(profile), preflight=report)
            print(json.dumps(summary, sort_keys=True))
            ok = report["ok"] and (not args.require_free_ports or report["listener"]["ok"])
            return 0 if ok else 2
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            stream=sys.stderr,
        )
        faulthandler.enable(file=sys.stderr)
        preflight_report, _ = run_preflight(profile)
        if not preflight_report["ok"]:
            print("Shared server preflight failed: " + json.dumps(preflight_report, sort_keys=True),
                  file=sys.stderr)
            return 2
        if not preflight_report["listener"]["ok"]:
            print("Shared server port conflict: " + json.dumps(preflight_report["listener"], sort_keys=True),
                  file=sys.stderr)
            return 2
        server, discovery = create_configured_server(
            profile, confirm_audible=args.confirm_audible, skip_endpoint_check=False)
        summary = profile_summary(profile)
        receipt = build_runtime_receipt(profile, preflight_report)
        server.runtime_receipt = receipt
        print("Shared server starting: " + json.dumps(summary, sort_keys=True), flush=True)
        print("Shared server receipt: " + json.dumps(receipt, sort_keys=True), flush=True)
        stopping = threading.Event()
        previous_handlers = {}
        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
            if sig is None:
                continue
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda _signum, _frame, event=stopping: event.set())
        try:
            serve_until_stopped(server, discovery, stop_event=stopping)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        print("Shared server stopped", flush=True)
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print("Shared server not started: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
