"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_out_of_lane_request_is_not_executed_by_wrong_agent(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    (i.root / "install.yaml").write_text("roles:\n  firm: 1-team\n")
    cfg = s / ".datacore/config"
    cfg.mkdir()
    (cfg / "agent_lanes.yaml").write_text(
        "version: 1\nlanes:\n  miles:\n    tags: [code]\n    budget: {tasks: 5}\n"
        "  writer:\n    tags: [content]\n    budget: {tasks: 5}\n"
    )
    tid = i.add(s, "Publish campaign copy", tags=["AI", "content"])
    r = i.run([s])
    assert not r["calls"], "wrong agent executed another agent's lane"
    assert i.state(s)[0][tid].get("assignee") == "writer" or any(
        row.get("task") == tid and row.get("why") and "lane" in row["why"].lower()
        for row in r["run"].get("tasks", [])
    ), (
        "neither handed off nor reported"
    )
