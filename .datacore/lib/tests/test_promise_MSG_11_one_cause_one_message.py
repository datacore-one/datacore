"""MSG-11: One problem reaches me as one item, however many checks notice it, and when
one cause stops many jobs -- a usage limit, a machine offline -- I get one message
naming it and the jobs it stopped.

Kind: deterministic. The real 3.0 `jobcheck.run` + `job_alerts.dispatch_machine_alerts`
over a manifest of three host-repair jobs on one machine, all failing because the
machine's disk mount is gone. The outward send seam is captured, never hitting Telegram.

Graded: one run in which three jobs on one machine fail for the same cause sends ONE
message, and that message names all three jobs.
"""
from __future__ import annotations

from types import SimpleNamespace

import jobcheck

JOBS = ("box-backup", "box-checkpoint", "box-setup-verify")
CAUSE = "the data disk is not mounted on box"


def test_one_host_fault_that_stops_three_jobs_is_one_message_naming_them(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("DATACORE_ACTOR", "test-actor")
    gone = tmp_path / "mnt" / "data"                      # the mount that disappeared
    jobs = [
        {
            "name": n,
            "machine": "box",
            "schedule": "30 2 * * *",
            "cmd": "true",
            "repair": "host",
            "on_fail": "telegram",
            "artifacts": [{"path": str(gone / f"{n}.log")}],
        }
        for n in JOBS
    ]
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    roster = SimpleNamespace(
        person_on=lambda m: None,
        resident_agent=lambda m: "winston",
        repairer=lambda m: "miles",
        owner=lambda: "owner",
    )
    sent: list[str] = []
    out = jobcheck.run(
        jobs,
        "box",
        space,
        roster,
        send_fn=lambda ch, msg: sent.append(msg) or True,
    )
    assert out["failing"] == len(JOBS)
    assert len(sent) == 1, (
        f"one cause ({CAUSE}) stopped {len(JOBS)} jobs and the owner got {len(sent)} separate messages, "
        f"one per job: {[m.splitlines()[0][:90] for m in sent]}")
    missing = [j for j in JOBS if j not in sent[0]]
    assert not missing, f"the one message does not name every job the cause stopped: missing {missing}"
