"""Stable, domain-separated credentials for the silent Quest observer API."""
import hashlib
import hmac
import json
import os
from pathlib import Path


_DOMAIN = b"tucaVR/shared-server/quest-audio-observer/v1"


def observer_token_from_key(key):
    """Derive a stable observer-only bearer from the server's 32-byte key."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("server key must contain exactly 32 bytes")
    return hmac.new(key, _DOMAIN, hashlib.sha256).hexdigest()


def observer_token_from_config(config_path=None):
    """Read the same local config used by the GUI and derive its observer token."""
    if config_path is None:
        config_path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "tucaVR-shared-server.json"
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("server config must be a JSON object")
    key_text = config.get("key")
    if not isinstance(key_text, str):
        raise ValueError("server config has no key")
    try:
        key = bytes.fromhex(key_text)
    except ValueError as exc:
        raise ValueError("server config key is not hexadecimal") from exc
    return observer_token_from_key(key)
