"""Escalation deduplication and withheld-repair alerting helpers (MSG-3, MSG-11, MSG-13).

Replaces legacy `jobs.autofix` escalation state with a small, atomic JSON store
and adds direct task-ledger scanning for paused/withheld repair tasks past 24h.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


def default_escalation_state() -> Path:
    base = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")
    return base / "job-escalations.json"


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def should_escalate_once(state_path: Path | None, job_name: str, key: str) -> bool:
    """Return True the first time `(job_name, key)` escalates; False on repeats."""
    path = state_path or default_escalation_state()
    state = _read_state(path)
    if state.get(job_name) == key:
        return False
    state[job_name] = key
    try:
        _write_state(path, state)
    except OSError:
        return True
    return True


def clear_escalation(state_path: Path | None, job_name: str) -> None:
    """Clear stored escalation key when a job recovers."""
    path = state_path or default_escalation_state()
    state = _read_state(path)
    if job_name not in state:
        return
    state.pop(job_name, None)
    try:
        _write_state(path, state)
    except OSError:
        pass


def withheld_due(record: dict, now: float, window_s: float = 86400.0) -> bool:
    """Return True when a withheld failure has exceeded `window_s` without alerting (MSG-13)."""
    first = record.get("first_failed_time")
    if first is None or isinstance(first, bool) or record.get("last_alerted") or record.get("alerted_at"):
        return False
    try:
        return (now - float(first)) > window_s
    except (TypeError, ValueError):
        return False


def _iso_to_epoch(val) -> float | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _withheld_entry(tid: str, task: dict, now: float, window_s: float) -> dict | None:
    key = str(task.get("key") or "")
    if not key.startswith("repair:") or task.get("state") not in ("WAITING", "TODO", "NEXT"):
        return None
    since = _iso_to_epoch(task.get("reopened_at") or task.get("created"))
    if since is None or (now - since) <= window_s:
        return None
    return {
        "id": tid,
        "job": task.get("job") or key.split(":", 1)[1],
        "machine": task.get("machine") or "",
        "reason": task.get("waiting_for") or "repair stalled past window",
    }


def scan_withheld_repairs(
    space: Path,
    now: float | None = None,
    window_s: float = 86400.0,
) -> list[dict]:
    """Return repair tasks paused/waiting past `window_s` that still need owner attention (MSG-13)."""
    import taskledger as L
    now = time.time() if now is None else now
    tasks = L.state_of(Path(space))[0]
    entries = (_withheld_entry(tid, task, now, window_s) for tid, task in sorted(tasks.items()))
    return [entry for entry in entries if entry is not None]
