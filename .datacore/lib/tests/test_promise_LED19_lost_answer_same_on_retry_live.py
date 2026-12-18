"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_retry_after_restart_returns_original_receipt_without_duplicate_event(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    source = (
        "import json,sys; from pathlib import Path; import taskledger as L; "
        "print(json.dumps(L.Ledger(Path(sys.argv[1]),'owner@fixture').append("
        "'create',None,{'title':'Retry','state':'TODO'},event_id='request-123')))"
    )
    first = json.loads(i.py(source, s).stdout)
    second = json.loads(i.py(source, s).stdout)
    assert first == second, "lost-answer retry created a different receipt"
    rows = [
        line
        for p in (s / "ledger").glob("*.jsonl")
        for line in p.read_text().splitlines()
    ]
    assert len(rows) == 1
