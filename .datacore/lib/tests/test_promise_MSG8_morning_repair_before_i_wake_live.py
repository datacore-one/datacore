"""Actual scheduled sweep/recheck writes the briefing consumed in the morning."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import RepairInstall


def test_safe_rerun_then_delegate_and_only_owner_work_in_briefing(tmp_path):
    i = RepairInstall(tmp_path)
    i.command("sweep")
    assert (i.home / "service-reran").exists()
    remaining = [f for f in i.sweep_state()["findings"] if not f["cleared_by_sweep"]]
    assert len(remaining) == 1, remaining
    task = i.state(i.space)[0][remaining[0]["item"]]
    assert task["assignee"] == "miles"
    i.command("recheck")
    assert not i.alerts()
    assert not i.briefing()["still_failing"], (
        "the owner's briefing includes work that is still assigned to the repair agent"
    )
