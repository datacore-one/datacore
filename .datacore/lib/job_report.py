"""Replacement reporting, nightly batch capping, and undelivered-alert collectors (DAY-6, MEM-66, MSG-10).

Pure Functional Core helpers plus thin Imperative Shell adapters so Step-13
deletion of legacy morning_repair/jobs.autofix preserves every promise contract.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_ITEMS = 10
CHECK_OF = {"unit": "units-unreadable", "v2": "v2-verify-unreadable"}

TRANSPORT_REASON_RE = re.compile(
    r"URLError|HTTPError|TimeoutError|Connection\w*Error|OSError|SSL\w*Error|"
    r"timed out|network is unreachable|temporary failure|name or service not known",
    re.I,
)


def collect_failed_units(run_cmd=None) -> list[dict]:
    """Return failed systemd units, or an explicit check-failed finding if systemctl fails (DAY-6)."""
    runner = run_cmd or subprocess.run
    try:
        r = runner(
            ["systemctl", "list-units", "--failed", "--no-legend", "--plain"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [{
            "id": "units-unreadable",
            "kind": "check",
            "title": "failed-unit check could not run",
            "evidence": f"could not tell: systemctl error: {exc}",
        }]
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()[:200]
        return [{
            "id": "units-unreadable",
            "kind": "check",
            "title": "failed-unit check could not run",
            "evidence": f"could not tell: systemctl rc {r.returncode}: {detail}",
        }]
    units = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        unit = parts[0]
        units.append({"id": f"unit:{unit}", "kind": "unit", "title": f"{unit} failed", "evidence": line.strip()})
    return units


def reconcile_recheck(
    swept: list[dict],
    current: list[dict],
    check_of: dict[str, str],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Partition swept findings into (repaired, could_not_tell, still_failing) (DAY-6)."""
    cur_ids = {f.get("id") for f in current if isinstance(f, dict)}
    repaired, unknown, failing = [], [], []
    for finding in swept:
        fid = finding.get("id")
        if fid in cur_ids:
            failing.append(dict(finding))
            continue
        check_id = check_of.get(str(finding.get("kind") or ""))
        if check_id and check_id in cur_ids:
            unknown.append({**finding, "could_not_tell": True})
        else:
            repaired.append(dict(finding))
    return repaired, unknown, failing


def write_repairs_fragment(
    day: str,
    repaired: list[dict],
    still_failing: list[dict],
    in_repair: list[dict],
    fragments_dir: Path,
) -> Path:
    """Atomically write schema v1 `<fragments_dir>/<day>/repairs.json` (DAY-6)."""
    if not DAY_RE.match(str(day)):
        raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day!r}")
    target = Path(fragments_dir) / day / "repairs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "date": day,
        "repaired": list(repaired),
        "still_failing": list(still_failing),
        "in_repair": list(in_repair),
    }
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def plan_nightly_batch(
    found: list[dict],
    earlier_handed: set[str],
    existing_open: dict[str, str],
    cap: int = 10,
) -> tuple[list[dict], list[dict]]:
    """Select up to `cap` nightly delegations across repeated/reordered sweeps (MEM-66).

    Returns `(to_delegate, excess)` where `existing_open` entries are reused
    without consuming budget, `earlier_handed` counts against `cap`, and every
    over-budget finding carries `over_budget=True`, `item=''`, and a person-needed note.
    """
    budget = max(0, cap - len(earlier_handed))
    delegated, excess, seen_ids = [], [], set()
    for finding in found:
        fid = str(finding.get("id") or "")
        if fid and fid in seen_ids:
            continue
        if fid:
            seen_ids.add(fid)
        if fid in existing_open:
            delegated.append({**finding, "item": existing_open[fid], "reused": True})
        elif fid in earlier_handed:
            delegated.append({**finding, "reused": True})
        elif budget > 0:
            delegated.append(dict(finding))
            budget -= 1
        else:
            excess.append({
                **finding,
                "over_budget": True,
                "item": "",
                "needs": "a person: nothing could be delegated",
            })
    return delegated, excess


def _parse_ts(val) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_code_delivery_failure(reason: str) -> bool:
    return reason.startswith("exception:") and not TRANSPORT_REASON_RE.search(reason)


def _read_undelivered_rows(path: Path, since_ts: float) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return grouped
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = _parse_ts(rec.get("at")) if isinstance(rec, dict) else None
        if ts is None or ts <= since_ts:
            continue
        sender = str(rec.get("sender") or "unknown")
        grouped.setdefault(sender, []).append(rec)
    return grouped


def _default_undelivered_log() -> Path:
    return Path(
        os.environ.get("DATACORE_UNDELIVERED_LOG")
        or (Path.home() / ".datacore" / "state" / "undelivered-alerts.jsonl")
    )


def _undelivered_finding(sender: str, rows: list[dict]) -> dict:
    reasons = sorted({str(r.get("reason") or "") for r in rows if r.get("reason")})
    code = any(_is_code_delivery_failure(r) for r in reasons)
    detail = "; ".join(reasons) or "delivery failed"
    return {
        "id": f"undelivered:{sender}",
        "kind": "delivery",
        "sender": sender,
        "count": len(rows),
        "code": code,
        "item": None if code else "",
        "title": f"{sender} reached nobody ({len(rows)} message(s))",
        "evidence": detail,
        "needs": "" if code else f"a person: reached nobody ({detail})",
        "reasons": reasons,
    }


def collect_undelivered(
    log_path: Path | None = None,
    since_ts: float | None = None,
    *,
    now: float | None = None,
) -> list[dict]:
    """Read undelivered JSONL entries since `since_ts`, grouped by sender (MSG-10)."""
    path = Path(log_path) if log_path is not None else _default_undelivered_log()
    if not path.is_file():
        return []
    base_now = time.time() if now is None else float(now)
    cutoff = (base_now - 86400.0) if since_ts is None else float(since_ts)
    grouped = _read_undelivered_rows(path, cutoff)
    return [_undelivered_finding(sender, rows) for sender, rows in sorted(grouped.items())]


def collect_v2_log(log_path: Path) -> list[dict]:
    """Parse v2-verify log lines; missing/unreadable log yields an explicit check finding (DAY-6)."""
    path = Path(log_path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [{
            "id": "v2-verify-unreadable",
            "kind": "check",
            "title": "v2-verify check could not run",
            "evidence": f"could not tell: {path.name} unreadable ({exc})",
        }]
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*FAIL\s+(\S+)\s*(.*)$", line)
        if not m:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", m.group(1).lower()).strip("-")
        detail = m.group(2).strip() or "FAIL"
        out.append({"id": f"v2-{slug}", "kind": "v2", "title": f"v2-verify: {m.group(1)}", "evidence": detail})
    return out


def _atomic_json(path: Path, payload: dict) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def last_sweep_ts(state_dir: Path) -> float | None:
    """Return latest `swept_at` timestamp persisted in `state_dir`, or None."""
    d = Path(state_dir)
    if not d.is_dir():
        return None
    stamps = []
    for f in sorted(d.glob("*.json")):
        val = _load_json(f).get("swept_at")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            stamps.append(float(val))
    return max(stamps) if stamps else None


def _today_str(now: float | None = None) -> str:
    dt = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(float(now), timezone.utc)
    return dt.date().isoformat()


def _validated_day(day: str | None, now: float | None = None) -> str:
    chosen = day or _today_str(now)
    if not DAY_RE.match(str(chosen)):
        raise ValueError(f"invalid day format (expected YYYY-MM-DD): {chosen!r}")
    return str(chosen)


def collect_findings(
    *,
    state_dir: Path | None = None,
    v2_log: Path | None = None,
    undelivered_log: Path | None = None,
    run_units=None,
    run_v2: bool = True,
    now: float | None = None,
) -> list[dict]:
    """Aggregate morning repair collectors: failed units, v2 log, and undelivered alerts (MSG-10)."""
    out = list(collect_failed_units(run_cmd=run_units))
    if run_v2 and v2_log is not None:
        out.extend(collect_v2_log(v2_log))
    since = last_sweep_ts(state_dir) if state_dir is not None else None
    out.extend(collect_undelivered(undelivered_log, since, now=now))
    return out


def _prior_delegations(state_file: Path) -> tuple[set[str], dict[str, str]]:
    prev = _load_json(state_file).get("findings")
    rows = [
        f for f in prev
        if isinstance(f, dict) and f.get("item") and f.get("id")
    ] if isinstance(prev, list) else []
    open_map = {str(f["id"]): str(f["item"]) for f in rows}
    return set(open_map), open_map


def _is_non_code_delivery(finding: dict) -> bool:
    return finding.get("kind") == "delivery" and not finding.get("code")


def sweep(
    *,
    state_dir: Path,
    findings_fn=None,
    delegate_fn,
    cap: int = MAX_ITEMS,
    day: str | None = None,
    now: float | None = None,
) -> dict:
    """Nightly repair sweep with per-night delegation cap and delivery-failure filter (MEM-66, MSG-10)."""
    ts = time.time() if now is None else float(now)
    day = _validated_day(day, ts)
    state_file = Path(state_dir) / f"{day}.json"
    earlier, open_map = _prior_delegations(state_file)
    found = list(findings_fn() if findings_fn is not None else collect_findings(state_dir=state_dir, now=ts))
    non_code_delivery = [dict(f) for f in found if _is_non_code_delivery(f)]
    delegatable = [f for f in found if not _is_non_code_delivery(f)]
    selected, excess = plan_nightly_batch(delegatable, earlier, open_map, cap=cap)
    recorded = _apply_delegations(selected, delegate_fn, day) + excess + non_code_delivery
    payload = {"date": day, "swept_at": ts, "findings": recorded}
    _atomic_json(state_file, payload)
    return payload


def _apply_delegations(selected: list[dict], delegate_fn, day: str) -> list[dict]:
    out = []
    for item in selected:
        entry = dict(item)
        if not entry.get("reused") and not entry.get("item"):
            entry["item"] = delegate_fn(entry, day)
        out.append(entry)
    return out


def _append_unique(out: list[dict], seen: set, items: list[dict]) -> None:
    for item in items:
        fid = item.get("id")
        if fid and fid in seen:
            continue
        out.append(item)
        if fid:
            seen.add(fid)


def _merge_still_failing(still: list[dict], unknown: list[dict], current: list[dict]) -> list[dict]:
    out = list(still)
    seen = {f.get("id") for f in out if f.get("id")}
    unknown_rows = [{**u, "needs": u.get("needs") or "could not tell: check could not run"} for u in unknown]
    _append_unique(out, seen, unknown_rows)
    _append_unique(out, seen, [dict(cur) for cur in current])
    return out


def recheck(
    *,
    state_dir: Path,
    fragments_dir: Path,
    findings_fn=None,
    alert_fn=None,
    day: str | None = None,
    now: float | None = None,
    check_of: dict[str, str] | None = None,
) -> dict:
    """Morning recheck: partition swept findings, flag unreadable checks, write repairs.json (DAY-6, MEM-66, MSG-10)."""
    day = _validated_day(day, now)
    raw = _load_json(Path(state_dir) / f"{day}.json").get("findings")
    swept = raw if isinstance(raw, list) else []
    current = list(findings_fn() if findings_fn is not None else collect_findings(state_dir=state_dir, now=now))
    repaired, unknown, still = reconcile_recheck(swept, current, check_of or CHECK_OF)
    still_failing = _merge_still_failing(still, unknown, current)
    write_repairs_fragment(day, repaired, still_failing, [], fragments_dir)
    if still_failing and alert_fn is not None:
        alert_fn(f"Overnight repair summary ({day}): {len(still_failing)} item(s) still failing; full list in repairs.json.")
    return {"date": day, "repaired": repaired, "still_failing": still_failing, "in_repair": []}
