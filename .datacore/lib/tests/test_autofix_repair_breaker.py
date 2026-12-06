"""The repair loop has a breaker across days, knows why a job failed, and learns.

Measured 2026-10-09..23 (automation review, 2-datacore ops report 2026-10-23):
676 failed repair attempts against about 43 successes. Each failing job got a
FRESH repair item every day (`autofix-<job>-<date>`), so the three-attempt
dead-letter bounded one item and never the job: the same 15 jobs failed about
three times a day for up to 30 days. On 21 Oct about 60 attempts failed on the
Claude weekly usage limit and were counted as failed repairs. Host-state faults
(a store over its size ceiling, a checkout behind upstream) were handed to an
agent that could not fix them from a fresh copy. And the agent was told only
the item title -- "Repair X: failing on box since ..." -- never the error.

In the task ledger a repair is one task under the key autofix:<job>:<fingerprint>,
and the overnight runner counts its failed checks. This pins:

  1. a job whose repair failed three attempts gets no new repair until its
     definition or code changes (fingerprint);
  2. the usage-limit line is classified as a usage limit, not a code fault;
  3. a host-state failure is escalated to the owner once, not delegated;
  4. the repair task carries the job's real error text;
  5. the owner can reset a tripped breaker.
"""
from __future__ import annotations

import os
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

LIB = Path(__file__).resolve().parents[1]
for p in (LIB, LIB / "jobs"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

#: The line the dispatcher journalled ~60 times on 2026-10-21, as truncated.
USAGE_LINE = ("claude-code: claude reported error: api_error_status=429; "
              "terminal_reason=completed; You've hit your weekly li")


def _job(root: Path, name="box-x", machine="box", artifact=None, **extra):
    arts = [types.SimpleNamespace(path=str(artifact), max_age_hours=None)] if artifact else []
    return types.SimpleNamespace(name=name, machine=machine, delegate=True,
                                 cmd="~/Data/.datacore/lib/producer.sh", schedule="0 * * * *",
                                 artifacts=arts, **extra)


@pytest.fixture
def unit(tmp_path, monkeypatch):
    """autofix against a real task ledger in a scratch root (a switched system space)."""
    from jobs import autofix
    import actor_identity
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "winston@box")
    monkeypatch.setattr(actor_identity, "this_actor", lambda *a, **k: "winston")
    monkeypatch.setattr(autofix, "contract_sha", lambda name, manifest: "abc")
    roster = tmp_path / "infrastructure.yaml"
    roster.write_text("servers:\n"
                      "  winston: {kind: server, manifest_machine: box, ledger_actors: [winston], "
                      "access: {actor: winston}}\n")
    space = tmp_path / "2-datacore"
    (space / ".datacore").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    monkeypatch.setattr(autofix, "_space", lambda root: space)
    producer = tmp_path / ".datacore" / "lib" / "producer.sh"
    producer.parent.mkdir(parents=True)
    producer.write_text("#!/bin/sh\necho v1\n")
    return types.SimpleNamespace(autofix=autofix, root=tmp_path, space=space, roster=roster, producer=producer)


def _repairs(u, job="box-x"):
    import taskledger
    return [t for t in taskledger.state_of(u.space)[0].values()
            if str(t.get("key") or "").startswith(f"autofix:{job}:")]


def _failed_repair(u, fp: str, failures: int, *, job="box-x", state="TODO"):
    """One repair task under its key whose check the runner has failed `failures` times."""
    import taskledger
    led = taskledger.Ledger(u.space, "winston@box")
    tid = led.add(f"Repair {job}", key=f"autofix:{job}:{fp}", assignee="winston", job=job, machine="box",
                  contract_sha="abc", fingerprint=fp)
    led.set(tid, failures=failures, **({"state": state} if state != "TODO" else {}))
    return tid


def _delegate(u, job, failures=("box-x.log: regex '^OK$' did not match",)):
    return u.autofix.delegate(job, list(failures), {"first_failed": "2026-10-01", "consecutive": 3},
                              root=u.root, assignee="winston", roster=u.roster)


# ── 1. the breaker: three failed attempts across days, then no new items ──────

def test_three_failed_repair_attempts_stop_new_repair_tasks(unit):
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    _failed_repair(unit, fp, 3)

    state, why = _delegate(unit, job)

    assert len(_repairs(unit)) == 1, f"a second repair was filed for a job whose repair failed three times: {why}"
    assert state == "escalate", (state, why)
    assert "3" in why and "until" in why, why


def test_two_failed_attempts_on_a_finished_repair_still_delegate(unit):
    """Control: the breaker is not a hair trigger, and a finished repair blocks nothing."""
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    _failed_repair(unit, fp, 2, state="DONE")
    state, why = _delegate(unit, job)
    assert state == "delegated", why
    new = [t for t in _repairs(unit) if t["state"] == "TODO"]
    assert len(new) == 1 and new[0]["fingerprint"] == fp, "the repair task does not carry the fingerprint"


def test_an_open_repair_is_the_repair(unit):
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    tid = _failed_repair(unit, fp, 1)
    state, why = _delegate(unit, job)
    assert state == "exists" and tid in why, (state, why)
    assert len(_repairs(unit)) == 1


def test_a_change_to_the_producer_reopens_the_breaker(unit):
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    _failed_repair(unit, fp, 3)
    assert _delegate(unit, job)[0] == "escalate"

    unit.producer.write_text("#!/bin/sh\necho v2 fixed\n")

    assert unit.autofix.fingerprint(job, unit.root) != fp
    state, why = _delegate(unit, job)
    assert state == "delegated", f"the job's code changed but the breaker stayed open: {why}"


def test_a_change_to_the_contract_reopens_the_breaker(unit, monkeypatch):
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    _failed_repair(unit, fp, 3)
    monkeypatch.setattr(unit.autofix, "contract_sha", lambda name, manifest: "def")
    assert _delegate(unit, job)[0] == "delegated"


# ── 2. a usage limit pauses repairs and is not a code fault ───────────────────

def test_the_weekly_limit_line_is_a_usage_limit_not_a_code_fault():
    from jobs import autofix
    import claim_backoff
    assert claim_backoff.is_usage_limit(USAGE_LINE)
    assert not claim_backoff.is_usage_limit("rate limit exceeded, retry in 20s")
    assert autofix.classify_failure(USAGE_LINE) == "usage_limit"


# ── 3. a host-state failure goes to the owner, once ───────────────────────────

@pytest.mark.parametrize("failure", [
    "~/Data/2-datacore: repo is 4 commit(s) behind upstream -- unverifiable",
    "~/.datacore/state/lens.log: last line does not match '^OK$' (said: store 2.24 GB over its 2 GB size ceiling)",
    "~/.datacore/state/x.log: OSError: [Errno 28] No space left on device",
])
def test_host_state_failures_are_classified(failure):
    from jobs import autofix
    assert autofix.classify_failure(failure) == "host_state"


def test_code_faults_and_declared_host_jobs():
    from jobs import autofix
    assert autofix.classify_failure("x.log: regex '^OK$' did not match (said: Traceback ...)") == "code_fault"
    assert autofix.classify_failure("x.log: regex did not match",
                                    types.SimpleNamespace(repair="host")) == "host_state"


def test_the_manifest_can_declare_a_host_job(tmp_path):
    from jobs.manifest import ManifestError, load_manifest
    base = {"name": "d", "machine": "mac", "schedule": "0 * * * *", "cmd": "true",
            "artifacts": [{"path": "/tmp/d.log"}]}
    p = tmp_path / "m.yaml"
    p.write_text(yaml.safe_dump({"version": 1, "jobs": [{**base, "repair": "host"}]}))
    assert load_manifest(p)[0].repair == "host"
    p.write_text(yaml.safe_dump({"version": 1, "jobs": [base]}))
    assert load_manifest(p)[0].repair == "agent"
    p.write_text(yaml.safe_dump({"version": 1, "jobs": [{**base, "repair": "sometimes"}]}))
    with pytest.raises(ManifestError):
        load_manifest(p)


def test_a_host_state_failure_is_escalated_once_and_never_delegated(unit, monkeypatch, tmp_path):
    import job_verify as jv
    from jobs import recurrence
    monkeypatch.setattr(jv, "_NO_EMIT", False)
    monkeypatch.setattr(jv, "DATACORE_ROOT", unit.root)
    monkeypatch.setattr(jv, "_file_task", lambda job, rec, failures: None)
    monkeypatch.setattr(recurrence, "should_alert", lambda rec: True)   # every run a new day
    import roster as _roster
    monkeypatch.setattr(_roster, "person_on", lambda machine: None)
    monkeypatch.setattr(_roster, "resident_agent", lambda machine: "winston")
    monkeypatch.setattr(unit.autofix, "ROSTER", unit.roster)
    sent = []
    monkeypatch.setattr(jv, "_send_telegram", lambda message: sent.append(message) or True)
    log = tmp_path / "box-x.log"
    failure = f"{log}: repo is 4 commit(s) behind upstream -- unverifiable"
    for n in range(4):
        log.write_text(f"run {n}\n")                        # a new artifact each run
        os.utime(log, (time.time() + n * 3600, time.time() + n * 3600))
        jv._dispatch_alert("telegram", "box-x", [failure], job=_job(unit.root, artifact=log))

    assert _repairs(unit) == [], "a host-state fault was handed to an agent"
    assert len(sent) == 1, f"escalated {len(sent)} times, not once: {sent}"
    assert "owner" in sent[0].lower() or "host" in sent[0].lower(), sent[0]
    assert "behind upstream" in sent[0], "the escalation does not carry the real failure"


# ── 4. the repairer is told the real error ────────────────────────────────────

def test_the_repair_body_carries_the_jobs_own_output(unit, tmp_path):
    log = tmp_path / "box-x.log"
    log.write_text("starting\nTraceback (most recent call last):\nKeyError: 'lane'\n")
    state, why = _delegate(unit, _job(unit.root, artifact=log),
                           failures=(f"{log}: last line does not match '^OK$'",))
    assert state == "delegated", why
    body = _repairs(unit)[0]["body"]
    assert "KeyError: 'lane'" in body, f"the repair item omits the job's own error: {body}"


# ── 5. every repair outcome is a learning candidate ───────────────────────────

def _candidates(root: Path) -> list[dict]:
    p = root / ".datacore" / "state" / "learning_candidates.yaml"
    return (yaml.safe_load(p.read_text()) or []) if p.exists() else []




# ── 6. the owner can reset a tripped breaker (owner decision, 2026-10-23) ─────

def test_an_owner_reset_reopens_the_breaker_and_is_recorded(unit):
    """A breaker otherwise reopens only on a change. After the owner fixes the host by hand, one reset gives the
    job a fresh three attempts on its open repair; the reset is a line in the log, so every host sees it."""
    import taskledger
    job = _job(unit.root)
    fp = unit.autofix.fingerprint(job, unit.root)
    tid = _failed_repair(unit, fp, 3, state="WAITING")
    assert _delegate(unit, job)[0] == "escalate"

    unit.autofix.reset_breaker(unit.root, "box-x", reason="host fixed by hand", actor="winston")

    assert any(e["type"] == "job.breaker_reset" and e["data"]["job"] == "box-x"
               for e in taskledger.log_entries(unit.space))
    assert taskledger.state_of(unit.space)[0][tid]["state"] == "NEXT"
    assert unit.autofix.breaker(unit.root, "box-x", fp)["attempts"] == 0
    state, why = _delegate(unit, job)
    assert state == "exists" and tid in why, f"the reset task is the repair again: {why}"


def test_a_reset_needs_a_reason(unit):
    with pytest.raises(ValueError):
        unit.autofix.reset_breaker(unit.root, "box-x", reason=" ", actor="winston")
