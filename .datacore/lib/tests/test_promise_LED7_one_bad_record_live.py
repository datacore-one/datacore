"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_sync import pair, sync


@pytest.mark.parametrize("fault", ["malformed", "wrong-clock", "future-clock"])
def test_one_bad_writer_does_not_stop_healthy_tasks(tmp_path, fault):
    i, s, replica = pair(tmp_path)
    tid = i.add(s)
    if fault == "malformed":
        (s / "ledger" / "bad@fixture.jsonl").write_text("{bad\n")
    else:
        i.py(
            "from pathlib import Path; import sys; import taskledger as L; "
            "L.Ledger(Path(sys.argv[1]),'bad@fixture',clock=lambda:sys.argv[2]).add('Bad clock')",
            s,
            "2099-12-31T23:59:59Z" if fault == "future-clock" else "not-a-clock",
        )
    healthy = [i.add(s, f"Still writable {n}", writer="healthy@fixture") for n in range(12)]
    state, problems = i.state(s)
    assert tid in state and all(t in state for t in healthy)
    result = i.py(
        "import json,sys; from pathlib import Path; import taskledger as L; "
        "print(json.dumps(L.cycle(Path(sys.argv[1]),writer='healthy@fixture',online=True)))",
        s,
    )
    assert "Still writable" in i.ledger(s, "print").stdout
    assert not json.loads(result.stdout).get("refused"), (
        "one bad writer blocked healthy sync"
    )
    sync(i, replica)
    remote_state, remote_problems = i.state(replica)
    assert tid in remote_state and all(t in remote_state for t in healthy), "healthy records did not reach replica"
    assert any("bad@fixture" in p for p in problems), "bad record/clock was not flagged"
    if (replica / "ledger/bad@fixture.jsonl").exists():
        assert any("bad@fixture" in p for p in remote_problems), "replica hid the bad writer it received"
