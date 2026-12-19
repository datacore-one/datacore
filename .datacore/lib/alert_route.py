"""Shared alert delivery routes decoupled from legacy job_verify.

Routes alerts through:
1. ``$DATACORE_ALERT_COMMAND`` or ``command:`` in ``$DATACORE_ALERTS_FILE`` /
   ``~/.datacore/alerts.yaml`` (stdin receives the alert text), or
2. ``winston_send.py --alert`` when no alert command is configured.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
ROOT = LIB.parents[1]


def alert_command() -> str:
    """Return the configured alert command, or '' if none is set."""
    cmd = os.environ.get("DATACORE_ALERT_COMMAND", "").strip()
    if cmd:
        return cmd
    try:
        import yaml
        where = os.environ.get("DATACORE_ALERTS_FILE") or str(
            Path.home() / ".datacore" / "alerts.yaml"
        )
        cfg = yaml.safe_load(Path(where).read_text(encoding="utf-8")) or {}
        return str(cfg.get("command") or "").strip() if isinstance(cfg, dict) else ""
    except (OSError, ValueError, ImportError, Exception):
        return ""


def send_command(message: str) -> bool:
    """Deliver an alert through the configured command; False on missing or failure."""
    cmd = alert_command()
    if not cmd:
        return False
    try:
        result = subprocess.run(
            ["bash", "-c", cmd],
            input=message,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _default_sender(root: Path | None) -> Path:
    if root is not None:
        bases = [Path(root)]
    else:
        env_root = os.environ.get("DATACORE_ROOT", "").strip()
        bases = ([Path(env_root)] if env_root else []) + [ROOT, Path.home() / "Data"]
    rel = Path(".datacore/modules/chief-of-staff/server/lib/winston_send.py")
    for base in bases:
        cand = base / rel
        if cand.exists():
            return cand
    return bases[0] / rel


def send_telegram(
    message: str,
    *,
    root: Path | None = None,
    sender: Path | None = None,
) -> bool:
    """Best-effort Telegram alert via winston_send.py --alert."""
    target = sender if sender is not None else _default_sender(root)
    if not target.exists():
        return False
    try:
        result = subprocess.run(
            [sys.executable, str(target), "--alert"],
            input=message,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def send_alert(message: str, *, root: Path | None = None) -> bool:
    """Send an alert via this machine's configured alert command, else Telegram."""
    if alert_command():
        return send_command(message)
    return send_telegram(message, root=root)
