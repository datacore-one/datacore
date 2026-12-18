"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_changes_and_agent_execution_are_ordered_in_the_owning_space(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    i.ledger(s, "set", tid, "title=Updated report")
    r = i.run([s])
    rows = [
        json.loads(line)
        for p in (s / "ledger").glob("*.jsonl")
        for line in p.read_text().splitlines()
    ]
    history = sorted(rows, key=lambda e: (e["lc"], e["writer"], e["n"]))
    changes = [e for e in history if e["task"] == tid]
    assert (
        changes[0]["type"] == "create"
        and changes[0]["data"]["title"] == "Write the report"
    )
    assert any(e["data"].get("title") == "Updated report" for e in changes)
    assert [e["lc"] for e in changes] == sorted(e["lc"] for e in changes)
    assert r["calls"] and any(e["data"].get("state") == "REVIEW" for e in changes)
    assert i.records(s)[-1]["data"]["tasks"][0]["task"] == tid
