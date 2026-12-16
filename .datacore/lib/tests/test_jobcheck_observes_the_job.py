"""The job check observes the job, not a file the repaired agent can write (owner, 16 December 2026).

Spec: .datacore/specs/jobcheck-observes-the-job.md. Red until the scheduler readers are built.
On 15 December a Hermes wrapper overwrote reconcile.last-run with rc=0 every hour, and the repair's
done-check closed the repair as DONE.
"""
import os
import time

import jobcheck as J

NOW = 1_797_400_000.0


def _job(path):
    return {"name": "box-reconcile-timers", "machine": "box", "cmd": "ops_reconcile_timers.sh",
            "artifacts": [{"path": str(path), "check": "regex", "arg": "rc=0", "max_age_hours": 2}]}


def _stamp(path, when):
    path.write_text("2026-12-16T08:20:44Z rc=0\n")
    os.utime(path, (when, when))


def test_a_fresh_stamp_with_no_scheduled_run_since_the_claim_is_not_a_fix(tmp_path):
    p = tmp_path / "reconcile.last-run"
    _stamp(p, NOW - 60)
    job = _job(p)
    claimed = NOW - 3600
    rc = J.check_repair([job], job["name"], "box", J.contract(job), now=NOW,
                        claimed=claimed, runs=lambda j: [])                 # the scheduler never ran it
    assert rc == 1


def test_a_stamp_newer_than_the_last_scheduled_run_was_written_by_someone_else(tmp_path):
    p = tmp_path / "reconcile.last-run"
    _stamp(p, NOW - 60)
    job = _job(p)
    run = (NOW - 1800, NOW - 1790, True)                                    # a run after the claim, before the write
    rc = J.check_repair([job], job["name"], "box", J.contract(job), now=NOW,
                        claimed=NOW - 3600, runs=lambda j: [run])
    assert rc == 1


def test_a_scheduled_run_after_the_claim_that_wrote_the_artifact_is_a_fix(tmp_path):
    p = tmp_path / "reconcile.last-run"
    run = (NOW - 1800, NOW - 1790, True)
    _stamp(p, NOW - 1795)
    job = _job(p)
    rc = J.check_repair([job], job["name"], "box", J.contract(job), now=NOW,
                        claimed=NOW - 3600, runs=lambda j: [run])
    assert rc == 0
