"""OPS-12: A job that fails 3 runs in a row is fixed or retired within 2 days. It is never
just alerted about again and again.

Kind: production. Read the current jobcheck job.verify attestations in the local
replicated task-ledger logs for this machine, grouped by job. A later passing verdict
resets the streak; jobs removed from the current manifest are retired.

"Fixed" means the job passed again, which resets its count. "Retired" means it left
the manifest, which drops its record (job_verify prunes jobs no longer declared).
Anything else, left recurring past the limit, is the failure this promise is about.

Why (2026-09-30): the promise scoreboard was ~210/214 green while the chief-of-staff
host had one job failing 187 runs in a row and two more near 80. The Mac had two more
failing since 09-26 and 09-28. Each was alerted, cooled down, and alerted again. No
promise covered it. Added red, owner-approved.
"""
import datetime
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: The owner's limit: a recurring failure has this many days to be fixed or retired.
DECIDE_WITHIN_DAYS = 2


def _overdue(rows: list[dict], today: datetime.date) -> list[str]:
    out = []
    for r in rows:
        first = r.get("first_failed")
        try:
            since = datetime.date.fromisoformat(str(first)[:10])
        except ValueError:
            out.append(f"{r['job']}: recurring ({r.get('consecutive')} runs) with no first-failure date")
            continue
        age = (today - since).days
        if age > DECIDE_WITHIN_DAYS:
            out.append(f"{r['job']}: failing {r.get('consecutive')} runs in a row since {since} "
                       f"({age} days)")
    return out


def test_the_limit_is_judged_by_age_not_by_count():
    """The rule itself, on fixed rows: a new streak is not yet overdue, an old one is."""
    today = datetime.date(2026, 9, 30)
    rows = [{"job": "fresh", "consecutive": 40, "first_failed": "2026-09-29"},
            {"job": "at-limit", "consecutive": 3, "first_failed": "2026-09-28"},
            {"job": "stale", "consecutive": 3, "first_failed": "2026-09-27"},
            {"job": "undated", "consecutive": 5, "first_failed": None}]
    got = {line.split(":")[0] for line in _overdue(rows, today)}
    assert got == {"stale", "undated"}, got


def _streaks(entries, current, local_machine):
    streaks = {}
    for event in sorted(entries, key=lambda e: (e.get("at", ""), e.get("n", 0))):
        data = event.get("data") or {}
        if event.get("type") != "metric.attest" or data.get("metric") != "job.verify":
            continue
        machine = event["writer"].split("@", 1)[-1]
        key = (machine, data.get("job"))
        if machine != local_machine or key not in current:
            continue
        if data.get("ok") is True:
            streaks.pop(key, None)
        elif data.get("ok") is False:
            row = streaks.setdefault(key, {"job": f"{machine}/{key[1]}", "consecutive": 0,
                                          "first_failed": event.get("at")})
            row["consecutive"] += 1
    return [r for r in streaks.values() if r["consecutive"] >= 3]


def test_current_log_streaks_reset_on_success_and_exclude_retired_jobs(tmp_path, monkeypatch):
    import taskledger as L
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Real log records, with an explicit historical clock; no hand-built recurrence JSON.
    for name in ("ongoing", "fixed", "retired", "two-only"):
        for day in range(24, 27 if name != "two-only" else 26):
            L.Log(tmp_path, "jobcheck@fixture", clock=lambda d=day: f"2026-09-{d}T00:00:00+00:00").write(
                "metric.attest", {"metric": "job.verify", "job": name, "ok": False})
    L.Log(tmp_path, "jobcheck@fixture", clock=lambda: "2026-09-27T00:00:00+00:00").write(
        "metric.attest", {"metric": "job.verify", "job": "fixed", "ok": True})
    for day in range(24, 27):
        L.Log(tmp_path, "jobcheck@elsewhere", clock=lambda d=day: f"2026-09-{d}T00:00:00+00:00").write(
            "metric.attest", {"metric": "job.verify", "job": "other-host", "ok": False})
    current = {("fixture", n) for n in ("ongoing", "fixed", "two-only")} | {("elsewhere", "other-host")}
    rows = _streaks(L.log_entries(tmp_path), current, "fixture")
    assert rows == [{"job": "fixture/ongoing", "consecutive": 3, "first_failed": "2026-09-24T00:00:00+00:00"}]
    assert len(_overdue(rows, datetime.date(2026, 9, 30))) == 1


@pytest.mark.production
def test_no_recurring_failure_on_this_machine_outlives_the_limit():
    import jobcheck
    import taskledger as L
    from jobs.manifest import actor_to_machine
    root = Path(os.environ.get("DATACORE_ROOT") or Path(__file__).resolve().parents[3])
    current = {(j["machine"], j["name"]) for j in jobcheck.load_list(root / ".datacore/lib/jobs/manifest.yaml")[0]}
    spaces = {p.resolve() for p in root.glob("[0-9]*-*") if p.is_dir() and L.switched(p)}
    records = [e for p in sorted(spaces) for e in L.log_entries(p)]
    declared = os.environ.get("DATACORE_MACHINE") or socket.gethostname().split(".")[0].lower()
    machine = actor_to_machine(declared)
    assert machine, f"this host ({declared}) has no canonical machine in the roster"
    assert any(e.get("writer", "").endswith("@" + machine) and (e.get("data") or {}).get("metric") == "job.verify"
               for e in records), f"no current jobcheck verdicts recorded for {machine}"
    rows = _streaks(records, current, machine)
    overdue = _overdue(rows, datetime.date.today())
    assert not overdue, (
        f"{len(overdue)} job(s) on this machine have kept failing past {DECIDE_WITHIN_DAYS} days "
        "without being fixed or retired: " + "; ".join(overdue))
