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


def _candidate_roots(root: Path | None) -> list[Path]:
    if root is not None:
        return [Path(root)]
    env_root = os.environ.get("DATACORE_ROOT", "").strip()
    return ([Path(env_root)] if env_root else []) + [ROOT, Path.home() / "Data"]


def _default_sender(root: Path | None) -> Path:
    bases = _candidate_roots(root)
    rel_candidates = (
        Path(".datacore/modules/chief-of-staff/cos/send.py"),
        Path(".datacore/modules/telegram/lib/tg_format.py"),
        Path(".datacore/modules/chief-of-staff/server/lib/winston_send.py"),
    )
    for base in bases:
        for rel in rel_candidates:
            cand = base / rel
            if cand.exists():
                return cand
    return bases[0] / rel_candidates[0]


def _telegram_cmd(target: Path, *, alert: bool = True) -> tuple[list[str], dict[str, str] | None]:
    if target.name == "send.py" and target.parent.name == "cos":
        env = dict(os.environ)
        cos_root = str(target.parents[1])
        env["PYTHONPATH"] = f"{cos_root}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else cos_root
        args = ["send", "--alert"] if alert else ["send"]
        return [sys.executable, "-m", "cos", *args], env
    if target.name == "tg_format.py":
        return [sys.executable, str(target), "--deliver", "alert_route"], None
    return ([sys.executable, str(target), "--alert"] if alert else [sys.executable, str(target)]), None


def send_telegram(
    message: str,
    *,
    root: Path | None = None,
    sender: Path | None = None,
) -> bool:
    """Best-effort Telegram group alert via cos send --alert, tg_format --deliver, or custom sender."""
    target = sender if sender is not None else _default_sender(root)
    if not target.exists():
        return False
    cmd, env = _telegram_cmd(target)
    try:
        result = subprocess.run(
            cmd,
            input=message,
            capture_output=True,
            text=True,
            env=env,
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
