"""Termux (Android) integration: wake lock, notifications and start-at-boot."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from hirox.config import get_home_dir
from hirox.security import redact_secrets


def is_termux() -> bool:
    return bool(os.environ.get("TERMUX_VERSION")) or "com.termux" in os.environ.get("PREFIX", "")


def _run(*args: str) -> bool:
    """Run a Termux helper if present. Never raises: these are conveniences."""
    exe = shutil.which(args[0])
    if not exe:
        return False
    try:
        # termux-api commands hang when the Termux:API app is missing, hence the timeout.
        return subprocess.run([exe, *args[1:]], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def wake_lock() -> bool:
    return _run("termux-wake-lock")


def wake_unlock() -> bool:
    return _run("termux-wake-unlock")


def notify(title: str, content: str) -> bool:
    return _run("termux-notification", "--title", title[:80], "--content", redact_secrets(content)[:400])


def boot_script_path() -> Path:
    return Path.home() / ".termux" / "boot" / "hirox-start"


def install_boot_script() -> Path:
    """Write a Termux:Boot script that keeps `hirox start` running after a reboot."""
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    home = get_home_dir()
    home.mkdir(parents=True, exist_ok=True)
    lines = [f"#!{prefix}/bin/sh", "termux-wake-lock"]
    for name in ("HIROX_HOME", "HIROX_CONFIG"):
        if os.environ.get(name):
            lines.append(f"export {name}={shlex.quote(os.environ[name])}")
    lines += [
        f"cd {shlex.quote(str(Path.cwd()))}",
        "while true; do",
        f"  {shlex.quote(sys.executable)} -m hirox start >> {shlex.quote(str(home / 'boot.log'))} 2>&1",
        "  sleep 30",
        "done",
    ]
    path = boot_script_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o700)
    return path
