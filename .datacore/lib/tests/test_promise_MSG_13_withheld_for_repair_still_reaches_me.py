"""MSG-13: a failure held back because "the repair path owns it" still reaches me, once,
when that path is paused, has given up, or has run past its window.

Kind: deterministic. The real 3.0 `jobcheck.run` and `job_alerts` withheld-repair
bookkeeping judge one job whose artifact keeps failing the same way, once an hour for
30 simulated hours on a simulated clock, with the repair task in the real `taskledger`
in `WAITING` (paused on usage limit, or dead-lettered after 3 attempts). The outward
delivery seam is captured, never hitting the network.

Graded: when repairs stay paused, or the repairer has given up, for longer than the
24-hour window, the owner is alerted once -- not never, and not every hour.
"""
from __future__ import annotations

from types import SimpleNamespace

import jobcheck
import taskledger as L

JOB = "sim-backup"
WINDOW_H = 24
HOURS = 30
START = 1_792_900_000.0


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("DATACORE_ACTOR", "test-actor")
    artifact = tmp_path / "backup.log"
    artifact.write_text("backup FAILED: destination is a read-only file system\n")
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    jobs = [{
        "name": JOB,
        "machine": "box",
        "schedule": "30 2 * * *",
        "cmd": "true",
        "on_fail": "telegram",
        "artifacts": [{"path": str(artifact), "check": "regex", "arg": "^backup OK"}],
    }]
    roster = SimpleNamespace(
        person_on=lambda m: None,
        resident_agent=lambda m: "winston",
        repairer=lambda m: "miles",
        owner=lambda: "owner",
    )
    sent: list[str] = []
    return jobs, space, roster, sent


def _run_hourly(jobs, space, roster, sent, hours: int, start: float):
    t = start
    for _ in range(hours):
        jobcheck.run(
            jobs,
            "box",
            space,
            roster,
            now=t,
            send_fn=lambda ch, msg: sent.append(msg) or True,
        )
        t += 3600.0


def test_a_failure_first_seen_while_repairs_are_paused_is_alerted_once_past_the_window(tmp_path, monkeypatch):
    jobs, space, roster, sent = _setup(tmp_path, monkeypatch)
    # Seed a repair task paused on model usage limit (WAITING state)
    led = L.Ledger(space, "miles@worker")
    led.ensure(
        f"Repair {JOB}: failing on box",
        key=f"repair:{JOB}",
        state="WAITING",
        waiting_for="repairs paused: model usage limit",
        assignee="miles",
        job=JOB,
        machine="box",
    )
    _run_hourly(jobs, space, roster, sent, HOURS, START)
    assert len(sent) == 1, (
        f"{JOB} failed on every hourly run for {HOURS}h while repairs stayed paused (window {WINDOW_H}h) and the "
        f"owner was alerted {len(sent)} time(s)")
    assert JOB in sent[0]


def test_a_failure_the_repairer_gave_up_on_is_alerted_once_past_the_window(tmp_path, monkeypatch):
    jobs, space, roster, sent = _setup(tmp_path, monkeypatch)
    # Hour 0: first failure files the repair task to miles (no alert yet, agent owns it)
    jobcheck.run(
        jobs,
        "box",
        space,
        roster,
        now=START,
        send_fn=lambda ch, msg: sent.append(msg) or True,
    )
    assert sent == [], f"freshly delegated repair should not alert immediately: {sent}"
    # Repairer attempts 3 times and gives up (breaker open -> WAITING)
    task = next(t for t in L.state_of(space)[0].values() if t.get("key") == f"repair:{JOB}")
    L.Ledger(space, "miles@worker").set(
        task["id"],
        state="WAITING",
        waiting_for="breaker open: 3 repair attempts dead-lettered; needs a person",
        failures=3,
    )
    _run_hourly(jobs, space, roster, sent, HOURS, START + 3600.0)
    assert len(sent) == 1, (
        f"the repairer gave up on {JOB} and over {HOURS}h the owner was alerted {len(sent)} time(s)")
    assert JOB in sent[0]
