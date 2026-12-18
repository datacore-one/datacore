"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_delegation import DelegationInstall


def test_owner_request_filed_by_winston_reaches_agent_and_saved_result(tmp_path):
    i = DelegationInstall(tmp_path)
    tid = i.file()
    r = i.run([i.space])
    assert [c["id"] for c in r["calls"]] == [tid]
    assert (i.space / "result.txt").read_text().strip()
    assert i.state(i.space)[0][tid]["state"] == "REVIEW", r
    assert any(
        e["type"] == "run" and e["data"]["tasks"][0]["task"] == tid
        for e in i.records(i.space)
    )
