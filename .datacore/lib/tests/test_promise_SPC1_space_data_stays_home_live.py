"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_tasks_notes_and_history_remain_in_own_repository(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    tid = i.add(a, "Only in one")
    other = i.add(b, "Only in two")
    (a / "note.md").write_text("Private to one\n")
    i.run([a, b])
    assert tid in i.state(a)[0] and tid not in i.state(b)[0]
    assert other in i.state(b)[0] and other not in i.state(a)[0]
    assert not (b / "note.md").exists()
    for space, foreign in [(a, other), (b, tid)]:
        assert all(foreign not in json.dumps(e) for e in i.records(space))
