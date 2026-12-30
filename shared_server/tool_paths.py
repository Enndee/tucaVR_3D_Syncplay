"""Resolve bundled or system-installed CLI binaries (ffmpeg / ffprobe)."""
from pathlib import Path
import shutil
import sys


def find_tool(name: str) -> str | None:
    """Look beside a frozen executable first, then fall back to PATH."""
    if getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (f'{name}.exe', name):
            path = exe_dir / candidate
            if path.is_file():
                return str(path)
    return shutil.which(name)
