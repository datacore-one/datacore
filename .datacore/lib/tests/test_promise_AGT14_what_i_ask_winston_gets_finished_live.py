"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_delegation import DelegationInstall


@pytest.mark.parametrize("outcome", ["finished", "unknown"])
def test_owner_gets_result_or_explanation_without_asking(tmp_path, outcome):
    i = DelegationInstall(tmp_path)
    tid = i.file()
    r = i.run(
        [i.space],
        answers={
            "Prepare the requested document": {
                "outcome": outcome,
                "output": "saved result"
                if outcome == "finished"
                else "dependency unavailable",
                "artifact": outcome == "finished",
            }
        },
    )
    assert r["calls"]
    i.notify()
    own = [m["text"] for m in i.deliveries() if m["to"] == "owner"]
    assert own and any("Prepare the requested document" in m for m in own), own
    if outcome == "finished":
        assert i.state(i.space)[0][tid]["state"] == "REVIEW"
        assert (i.space / "result.txt").is_file()
    else:
        assert "dependency unavailable" in " ".join(own), (
            "owner was not told the actual blocker"
        )
    before = len(i.deliveries())
    i.notify()
    assert len(i.deliveries()) == before, "same request stage was sent repeatedly"
