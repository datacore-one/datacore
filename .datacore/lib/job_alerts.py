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


def default_alert_state() -> Path:
    base = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")
    return base / "job-alert-cooldown.json"


def default_withheld_state() -> Path:
    base = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")
    return base / "job-withheld-alerts.json"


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


def is_alert_due(
    state_path: Path | None,
    job_name: str,
    *,
    now: float | None = None,
    cooldown_s: float = 86400.0,
) -> bool:
    """Read-only check whether `job_name` is eligible for an alert without mutating state."""
    path = state_path or default_alert_state()
    ts = time.time() if now is None else float(now)
    rec = _read_state(path).get(job_name)
    last = rec.get("last_alerted") if isinstance(rec, dict) else None
    return not isinstance(last, (int, float)) or isinstance(last, bool) or (ts - float(last)) >= cooldown_s


def mark_alert_sent(
    state_path: Path | None,
    job_name: str,
    *,
    artifact_sig: str = "",
    now: float | None = None,
) -> None:
    """Commit `last_alerted` after an alert has actually been delivered."""
    path = state_path or default_alert_state()
    ts = time.time() if now is None else float(now)
    state = _read_state(path)
    rec = state.get(job_name) if isinstance(state.get(job_name), dict) else {}
    state[job_name] = {"first_failed": rec.get("first_failed", ts), "last_alerted": ts, "sig": artifact_sig}
    _safe_write(path, state)


def record_and_should_alert(
    state_path: Path | None,
    job_name: str,
    *,
    failed: bool,
    artifact_sig: str = "",
    now: float | None = None,
    cooldown_s: float = 86400.0,
) -> bool:
    """Enforce per-job alert cooldown with daily reminders while a failure persists (MSG-3)."""
    path = state_path or default_alert_state()
    ts = time.time() if now is None else float(now)
    state = _read_state(path)
    if not failed:
        if job_name in state:
            state.pop(job_name, None)
            _safe_write(path, state)
        return False
    due = is_alert_due(path, job_name, now=ts, cooldown_s=cooldown_s)
    if due:
        mark_alert_sent(path, job_name, artifact_sig=artifact_sig, now=ts)
    return due


def observe_withheld(
    state_path: Path | None,
    job_name: str,
    *,
    failed: bool,
    withheld: bool,
    now: float | None = None,
    window_s: float = 86400.0,
) -> bool:
    """Record first-seen timestamp for a withheld failure and return True when past `window_s` (does not stamp alerted_at)."""
    path = state_path or default_withheld_state()
    ts = time.time() if now is None else float(now)
    state = _read_state(path)
    if not failed or not withheld:
        if job_name in state:
            state.pop(job_name, None)
            _safe_write(path, state)
        return False
    rec = state.get(job_name) if isinstance(state.get(job_name), dict) else None
    if rec is None:
        state[job_name] = {"first_failed_time": ts, "alerted_at": None}
        _safe_write(path, state)
        return False
    return withheld_due(rec, ts, window_s=window_s)


def mark_withheld_alerted(
    state_path: Path | None,
    job_name: str,
    *,
    now: float | None = None,
) -> None:
    """Commit `alerted_at` for a withheld failure after delivery succeeds."""
    path = state_path or default_withheld_state()
    ts = time.time() if now is None else float(now)
    state = _read_state(path)
    rec = state.get(job_name) if isinstance(state.get(job_name), dict) else {"first_failed_time": ts}
    state[job_name] = {**rec, "alerted_at": ts}
    _safe_write(path, state)


def check_withheld_and_alert(
    state_path: Path | None,
    job_name: str,
    *,
    failed: bool,
    withheld: bool,
    now: float | None = None,
    window_s: float = 86400.0,
) -> bool:
    """Track a repair-withheld failure and return True once after `window_s` elapses (MSG-13)."""
    due = observe_withheld(state_path, job_name, failed=failed, withheld=withheld, now=now, window_s=window_s)
    if due:
        mark_withheld_alerted(state_path, job_name, now=now)
    return due


def _safe_write(path: Path, data: dict) -> None:
    try:
        _write_state(path, data)
    except OSError:
        pass


def format_machine_alert(machine: str, items: list[dict]) -> str:
    """Format one or more failing jobs on a machine into a single operator alert (MSG-11)."""
    if len(items) == 1:
        it = items[0]
        detail = it.get("reason") or "; ".join(it.get("failures") or []) or "check failed"
        return f"job.verify FAILED on {machine}: {it['job']} — {detail}"
    names = ", ".join(it["job"] for it in items)
    reasons = sorted({str(it.get("reason") or (it.get("failures") or ["check failed"])[0]) for it in items})
    lines = [f"job.verify FAILED on {machine} ({len(items)} jobs: {names}):"]
    lines.extend(f"- {r}" for r in reasons[:4])
    return "\n".join(lines)


def _deliver_channel(channel: str, message: str, send_fn=None) -> bool:
    if send_fn is not None:
        return bool(send_fn(channel, message))
    import alert_route
    if channel == "command":
        return alert_route.send_command(message)
    if channel == "telegram":
        return alert_route.send_telegram(message)
    return False


def _commit_sent_items(group: list[dict], state_path: Path | None, withheld_path: Path | None, ts: float) -> None:
    for item in group:
        if item.get("withheld"):
            mark_withheld_alerted(withheld_path, item["job"], now=ts)
        else:
            mark_alert_sent(state_path, item["job"], artifact_sig=str(item.get("sig") or ""), now=ts)


def dispatch_machine_alerts(
    machine: str,
    items: list[dict],
    *,
    state_path: Path | None = None,
    withheld_path: Path | None = None,
    now: float | None = None,
    cooldown_s: float = 86400.0,
    send_fn=None,
) -> list[str]:
    """Check cooldown, send one batched alert per (channel, machine), commit state ONLY after delivery succeeds."""
    ts = time.time() if now is None else float(now)
    by_channel: dict[str, list[dict]] = {}
    for item in items:
        channel = str(item.get("channel") or "log")
        if channel == "log":
            continue
        if item.get("withheld") or item.get("bypass_cooldown") or is_alert_due(
            state_path, item["job"], now=ts, cooldown_s=cooldown_s
        ):
            by_channel.setdefault(channel, []).append(item)
    sent: list[str] = []
    for channel, group in sorted(by_channel.items()):
        msg = format_machine_alert(machine, group)
        if _deliver_channel(channel, msg, send_fn=send_fn):
            _commit_sent_items(group, state_path, withheld_path, ts)
            sent.append(msg)
    return sent
