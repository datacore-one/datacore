"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
import pytest


@pytest.mark.parametrize('later', [False, True])
def test_retry_after_restart_returns_original_receipt_without_duplicate_event(tmp_path, later):
    i = Install(tmp_path)
    s = i.repo()
    source = (
        "import json,sys; from pathlib import Path; import taskledger as L; "
        "print(json.dumps(L.Ledger(Path(sys.argv[1]),'owner@fixture',clock=lambda:sys.argv[2]).append("
        "'create',None,{'title':'Retry','state':'TODO'},event_id='request-123')))"
    )
    first = json.loads(i.py(source, s, '2026-01-01T00:00:00+00:00').stdout)
    if later:
        i.add(s, 'Intervening unrelated work',writer='other@fixture')
    second = json.loads(i.py(source, s, '2026-01-03T00:00:00+00:00' if later else '2026-01-01T00:00:00+00:00').stdout)
    assert first == second, "lost-answer retry created a different receipt"
    rows = [
        line
        for p in (s / "ledger").glob("*.jsonl")
        for line in p.read_text().splitlines()
    ]
    assert len(rows) == (2 if later else 1)
