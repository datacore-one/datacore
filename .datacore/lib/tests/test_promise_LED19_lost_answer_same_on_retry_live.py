"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
from _promise_history import archived_judge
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
    original = (s / 'ledger/owner@fixture.jsonl').read_bytes()
    initial_state = i.state(s)[0]
    assert len(initial_state) == 1
    if later:
        i.add(s, 'Intervening unrelated work',writer='other@fixture')
    second = json.loads(i.py(source, s, '2026-01-03T00:00:00+00:00' if later else '2026-01-01T00:00:00+00:00').stdout)
    assert first == second, "lost-answer retry created a different receipt"
    assert (s / 'ledger/owner@fixture.jsonl').read_bytes() == original, "retry changed the original request log"
    final_state = i.state(s)[0]
    for tid, task in initial_state.items():
        assert final_state[tid] == task, "retry changed the original task identity or state"
    rows = [
        line
        for p in (s / "ledger").glob("*.jsonl")
        for line in p.read_text().splitlines()
    ]
    assert len(rows) == (2 if later else 1)


def test_original_lost_grant_and_expired_grant_rules_remain_available_from_git(tmp_path):
    archived_judge(tmp_path, "LED19")
