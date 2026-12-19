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
from datetime import datetime, timezone
from pathlib import Path

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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
        os.chmod(tmp, 0o600)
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


def collect_undelivered(log_path: Path, since_ts: float) -> list[dict]:
    """Read undelivered JSONL entries since `since_ts`, grouped by sender (MSG-10)."""
    path = Path(log_path)
    if not path.is_file():
        return []
    out = []
    for sender, rows in sorted(_read_undelivered_rows(path, since_ts).items()):
        reasons = sorted({str(r.get("reason") or "") for r in rows if r.get("reason")})
        code = any(_is_code_delivery_failure(r) for r in reasons)
        out.append({
            "id": f"undelivered:{sender}",
            "kind": "delivery",
            "sender": sender,
            "count": len(rows),
            "code": code,
            "item": "" if not code else None,
            "title": f"{sender} reached nobody ({len(rows)} message(s))",
            "evidence": "; ".join(reasons) or "delivery failed",
            "reasons": reasons,
        })
    return out
