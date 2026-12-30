"""Durable, process-disjoint route epoch ranges for the paired Quest mute gate."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import time


MAX_ROUTE_EPOCH = (1 << 63) - 1
DEFAULT_RANGE_SIZE = 1 << 32
_PROCESS_LOCK = threading.Lock()


def default_state_path():
    local_app_data = os.environ.get("LOCALAPPDATA")
    root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return root / "tucaVR" / "shared-server-route-epochs.json"


@contextmanager
def _exclusive_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            unlock = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            unlock = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        try:
            yield
        finally:
            unlock()


def reserve_route_epoch_range(state_path=None, *, clock_ns=None,
                              range_size=DEFAULT_RANGE_SIZE):
    """Persist and return ``(start, end_exclusive)`` for one server process.

    Route IDs stay within signed 64-bit range for Android/JNI. A large range is
    reserved atomically at startup, so the route coordinator never performs
    filesystem I/O while holding the session lock. A later process starts at or
    above the previous range's exclusive end even if the wall clock moved back.
    """
    path = Path(state_path) if state_path is not None else default_state_path()
    if type(range_size) is not int or range_size <= 1:
        raise ValueError("route epoch range size must be an integer greater than one")
    now = time.time_ns() if clock_ns is None else clock_ns
    if type(now) is not int or not 1 <= now <= MAX_ROUTE_EPOCH:
        raise ValueError("route epoch clock must be a positive signed 64-bit integer")

    with _PROCESS_LOCK:
        with _exclusive_lock(path.with_suffix(path.suffix + ".lock")):
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))["next_epoch"]
            except FileNotFoundError:
                previous = 0
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
                raise RuntimeError("persisted route epoch state is unreadable") from exc
            if type(previous) is not int or not 0 <= previous <= MAX_ROUTE_EPOCH + 1:
                raise RuntimeError("persisted route epoch state is invalid")

            start = max(now, previous)
            end = start + range_size
            if end > MAX_ROUTE_EPOCH + 1:
                raise RuntimeError("signed 64-bit route epoch space is exhausted")
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                             dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                    json.dump({"next_epoch": end}, stream, separators=(",", ":"))
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, path)
            finally:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
            return start, end
