"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_delegation import DelegationInstall


@pytest.mark.parametrize(
    "sender,receiver",
    [
        (sender, receiver)
        for sender in ("winston", "miles", "tris", "data")
        for receiver in ("winston", "miles", "tris", "data")
        if sender != receiver
    ],
)
def test_each_allowed_handoff_runs_after_required_independent_approval(
    tmp_path, sender, receiver
):
    i = DelegationInstall(tmp_path)
    s = i.space
    tid = i.file("Delegated report", sender=sender, assignee=receiver)
    # The independent review gate is preserved: chief-of-staff reviews other
    # agents' work; the owner reviews work authored by or assigned to the chief.
    if sender == "winston" or receiver == "winston":
        i.ledger(s, "set", tid, "assignee=" + receiver, writer="owner@fixture")
    else:
        i.ledger(s, "set", tid, "approved_by=winston", writer="winston@fixture")
    r = i.run([s], writer=receiver + "@fixture")
    assert [c["id"] for c in r["calls"]] == [tid] and not r["calls"][0]["plan_only"], r
    assert i.state(s)[0][tid]["state"] == "REVIEW"
    assert (s / "result.txt").is_file()
    assert any(
        e["writer"].startswith(receiver + "@") and e["type"] == "run"
        for e in i.records(s)
    )
