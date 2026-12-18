"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install


@pytest.mark.parametrize("kind", ["void", "reversal"])
def test_no_new_reversal_is_accepted_from_any_ingress(tmp_path, kind):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),'other@fixture').append(sys.argv[2],sys.argv[3],{})",
        s,
        kind,
        tid,
        check=False,
    )
    assert p.returncode != 0, f"new {kind} accepted"
    i.ledger(s, "set", tid, "title=Corrected")
    assert i.state(s)[0][tid]["title"] == "Corrected"
