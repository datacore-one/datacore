"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install


@pytest.mark.parametrize("fault", ["malformed", "wrong-clock"])
def test_one_bad_writer_does_not_stop_healthy_tasks(tmp_path, fault):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    if fault == "malformed":
        (s / "ledger" / "bad@fixture.jsonl").write_text("{bad\n")
    else:
        i.py(
            "from pathlib import Path; import sys; import taskledger as L; "
            "L.Ledger(Path(sys.argv[1]),'bad@fixture',clock=lambda:'not-a-clock').add('Bad clock')",
            s,
        )
    newer = i.add(s, "Still writable", writer="healthy@fixture")
    state, problems = i.state(s)
    assert tid in state and newer in state
    assert problems, "bad record/clock was not flagged"
    result = i.py(
        "import json,sys; from pathlib import Path; import taskledger as L; "
        "print(json.dumps(L.cycle(Path(sys.argv[1]),writer='healthy@fixture',online=False)))",
        s,
    )
    assert "Still writable" in i.ledger(s, "print").stdout
    assert not json.loads(result.stdout).get("refused"), (
        "one bad writer blocked healthy sync"
    )
