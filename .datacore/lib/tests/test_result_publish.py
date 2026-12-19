"""Tests for lease-authorized fenced saved-result publication (NS-11)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import result_publish as RP
import taskledger as L
import taskrun as R


def _cli(args: list[str], *, stdin: bytes = b"", env: dict[str, str] | None = None) -> tuple[int, dict]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        [sys.executable, str(LIB / "result_publish.py"), *args],
        input=stdin, capture_output=True, env=full_env, check=False,
    )
    return proc.returncode, json.loads(proc.stdout.decode("utf-8"))


def test_two_process_expiry_takeover_and_stale_refusal(tmp_path: Path) -> None:
    space = tmp_path / "1-team"
    space.mkdir()
    dest = "reports/output.md"

    rc1, a1 = _cli(["acquire", "--space", str(space), "--task", "t1", "--holder", "w1", "--ttl", "60", "--now", "1000"])
    assert rc1 == 0 and a1["acquired"] is True
    fence1 = a1["lease"]["fencing_token"]

    # Current valid holder succeeds.
    rc_ok, p_ok = _cli(
        ["publish", "--space", str(space), "--task", "t1", "--holder", "w1", "--fence", str(fence1), "--dest", dest, "--now", "1010"],
        stdin=b"initial-from-w1",
    )
    assert rc_ok == 0 and p_ok["published"] is True
    assert (space / dest).read_bytes() == b"initial-from-w1"

    # Competing worker cannot take over before expiry.
    rc_early, a_early = _cli(["acquire", "--space", str(space), "--task", "t1", "--holder", "w2", "--ttl", "60", "--now", "1059"])
    assert rc_early == 2 and a_early["acquired"] is False

    # After expiry, old holder is refused even before takeover.
    rc_exp, p_exp = _cli(
        ["publish", "--space", str(space), "--task", "t1", "--holder", "w1", "--fence", str(fence1), "--dest", dest, "--now", "1060"],
        stdin=b"expired-w1-attempt",
    )
    assert rc_exp == 2 and p_exp["published"] is False
    assert (space / dest).read_bytes() == b"initial-from-w1"

    # Replacement worker takes over with strictly higher fence and publishes.
    rc2, a2 = _cli(["acquire", "--space", str(space), "--task", "t1", "--holder", "w2", "--ttl", "60", "--now", "1060"])
    assert rc2 == 0 and a2["acquired"] is True
    fence2 = a2["lease"]["fencing_token"]
    assert fence2 > fence1

    rc_new, p_new = _cli(
        ["publish", "--space", str(space), "--task", "t1", "--holder", "w2", "--fence", str(fence2), "--dest", dest, "--now", "1070"],
        stdin=b"authoritative-from-w2",
    )
    assert rc_new == 0 and p_new["published"] is True
    assert (space / dest).read_bytes() == b"authoritative-from-w2"

    # Stale old worker cannot overwrite replacement's bytes.
    rc_stale, p_stale = _cli(
        ["publish", "--space", str(space), "--task", "t1", "--holder", "w1", "--fence", str(fence1), "--dest", dest, "--now", "1075"],
        stdin=b"stale-overwrite-from-w1",
    )
    assert rc_stale == 2 and p_stale["published"] is False
    assert (space / dest).read_bytes() == b"authoritative-from-w2"


def test_taskrun_one_fences_stale_worker_after_mid_execution_takeover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    space = tmp_path / "1-team"
    space.mkdir()
    led = L.Ledger(space, "owner@host")
    tid = led.add("Generate report", assignee="agent", tags=["AI"], props={"RESULT_PATH": "reports/out.md"})
    auth = RP.LeaseAuthority(space)
    monkeypatch.setenv(RP.ENV_NOW, "2000")

    def execute_with_takeover(task, plan_only, timeout):
        assert task["publication_lease"]["fencing_token"] == 1
        # Simulate lease expiry and another worker taking over and publishing before w1 finishes.
        monkeypatch.setenv(RP.ENV_NOW, "2200")
        new_lease = auth.acquire(tid, holder="agent@worker2", ttl=120.0, now=2200.0)
        assert new_lease is not None and new_lease.fencing_token == 2
        auth.publish_text(tid, "reports/out.md", "worker2-final", holder="agent@worker2", fencing_token=2, now=2205.0)
        return "finished", "worker1-stale-output"

    res, stop = R.one(
        space, L.state_of(space)[0][tid], "agent@worker1", "run-1", execute_with_takeover,
        is_person=lambda a: a == "owner", timeout=60, guard=lambda s: None,
        escaped=lambda s, t: [], before_claim=None, today="2026-12-19",
    )
    assert stop is False
    assert res["outcome"] == "held" and "fenced" in res["why"]
    assert (space / "reports/out.md").read_text(encoding="utf-8") == "worker2-final"
    assert L.state_of(space)[0][tid]["state"] != "REVIEW"


def test_destination_escape_and_corrupt_store_fail_closed(tmp_path: Path) -> None:
    space = tmp_path / "1-team"
    space.mkdir()
    auth = RP.LeaseAuthority(space)
    lease = auth.acquire("t1", holder="w1", ttl=60.0, now=100.0)
    assert lease is not None

    with pytest.raises(ValueError):
        auth.publish_text("t1", "../outside.md", "nope", holder="w1", fencing_token=lease.fencing_token, now=110.0)
    with pytest.raises(ValueError):
        auth.publish_text("t1", "ledger/owner@host.jsonl", "nope", holder="w1", fencing_token=lease.fencing_token, now=110.0)

    auth.state_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(RP.FencedPublishError):
        auth.publish_text("t1", "reports/a.md", "nope", holder="w1", fencing_token=lease.fencing_token, now=110.0)
