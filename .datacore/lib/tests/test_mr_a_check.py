"""mr-a-check: morning_repair.delegate() tasks carry a check so the runner can close them.

Before this change, delegate() wrote repair items with no 'check', so the claim job's
only path was item.verify with needs_review=True, leaving the item claimed for ever
(103 such verifies, 87 stuck items, 2026-10-17). The fix attaches a check that runs
the same detector and passes when the finding is gone.

(The claim-loop half of this test went with the old claim loop; the overnight runner runs the check.)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import morning_repair as M  # noqa: E402


# ── unit: delegate() writes the check into the payload ───────────────────────

def test_delegate_item_carries_a_check(monkeypatch, tmp_path):
    """The repair task delegate() files carries a 'check' naming the finding id, so the runner can close it on
    evidence instead of leaving it waiting for a review for ever."""
    import actor_identity
    import jobs.autofix as _af
    import taskledger

    (tmp_path / ".datacore").mkdir()
    (tmp_path / ".datacore" / "ledger-phase").write_text("taskledger\n")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "miles@dayshift")
    monkeypatch.setattr(M, "_repairer", lambda: "miles")
    monkeypatch.setattr(_af, "_space", lambda root: tmp_path)
    monkeypatch.setattr(actor_identity, "this_actor", lambda strict=False: "miles")

    finding = {"id": "v2-egress-declared", "kind": "v2",
               "title": "v2-verify: egress declared", "evidence": "2 undeclared"}
    tid = M.delegate(finding, "20261017")

    assert tid, "delegate() returned empty id -- the task was not created"
    task = taskledger.state_of(tmp_path)[0][tid]
    assert "check" in task, f"the repair task has no 'check' field. Keys present: {sorted(task)}"
    assert "v2-egress-declared" in task["check"], task["check"]
