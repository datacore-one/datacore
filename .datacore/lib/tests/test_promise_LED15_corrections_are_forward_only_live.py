"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_history import archived_judge, migration


def test_original_reversal_receipts_and_forward_corrections_remain_readable(tmp_path):
    archived_judge(tmp_path, "LED15")


def test_actual_migration_preserves_pre_retirement_reversal_and_assignment(tmp_path):
    migration(tmp_path, "reversal")
from _promise_sync import pair, sync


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


@pytest.mark.parametrize("kind", ["void", "reversal"])
@pytest.mark.parametrize("clock", ["2026-10-31T23:59:00Z", "2026-12-19T00:00:00Z"])
def test_refused_new_cancellation_writes_nothing_and_names_forward_correction(tmp_path, kind, clock):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    before = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),'owner@fixture',clock=lambda:sys.argv[4]).append(sys.argv[2],sys.argv[3],{})",
        s, kind, tid, clock, check=False,
    )
    after = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    assert p.returncode != 0 and after == before, "new cancellation was written, including with a backdated clock"
    assert "set" in p.stderr.lower() or "correct" in p.stderr.lower(), p.stderr


@pytest.mark.parametrize("kind", ["void", "reversal"])
def test_real_cli_refuses_cancellation_without_writing(tmp_path, kind):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    before = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    p = i.ledger(s, kind, tid, check=False)
    assert p.returncode != 0
    assert {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")} == before
    assert "set" in p.stderr.lower() or "correct" in p.stderr.lower(), p.stderr


@pytest.mark.parametrize("kind", ["void", "reversal"])
@pytest.mark.parametrize("stamp", ["2026-10-31T23:59:00Z", "2026-12-19T00:00:00Z"])
def test_handwritten_new_cancellation_arriving_by_git_is_flagged_and_ineffective(tmp_path, kind, stamp):
    i, source, replica = pair(tmp_path)
    tid = i.add(source, "Original task")
    i.ledger(source, "set", tid, "state=DONE")
    original = (source / "ledger/owner@fixture.jsonl").read_bytes()
    # Current serialized format, deliberately appended by an old/uncontrolled writer.
    # An old timestamp is not evidence that the record was historically admitted.
    event = {"id": "new-cancellation", "writer": "other@fixture", "n": 1,
             "prev": "", "lc": 100, "at": stamp, "type": kind, "task": tid, "data": {}}
    path = source / "ledger/other@fixture.jsonl"
    path.write_text(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
    i.git(source, "add", "ledger")
    i.git(source, "commit", "-qm", "fixture imported cancellation", "--", "ledger")
    i.git(source, "push")
    sync(i, replica)
    assert (replica / "ledger/other@fixture.jsonl").read_bytes() == path.read_bytes()
    for repo in (source, replica):
        state, problems = i.state(repo)
        assert state[tid]["state"] == "DONE"
        assert any("other@fixture" in p and kind in p for p in problems), problems
        assert (repo / "ledger/owner@fixture.jsonl").read_bytes() == original


def test_forward_correction_has_own_record_and_preserves_original_on_replicas(tmp_path):
    i, source, replica = pair(tmp_path)
    tid = i.add(source, "Mistaken title")
    path = source / "ledger/owner@fixture.jsonl"
    original = path.read_bytes()
    p = i.ledger(source, "set", tid, "title=Corrected title")
    assert p.returncode == 0
    corrected = path.read_bytes()
    assert corrected.startswith(original) and corrected != original
    rows = [json.loads(line) for line in corrected.splitlines()]
    assert rows[-1]["id"] != rows[0]["id"] and rows[-1]["type"] == "set"
    sync(i, source)
    sync(i, replica)
    for repo in (source, replica):
        state, problems = i.state(repo)
        assert state[tid]["title"] == "Corrected title" and not problems
        assert (repo / "ledger/owner@fixture.jsonl").read_bytes() == corrected
