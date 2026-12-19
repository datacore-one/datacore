"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
import pytest


def test_mutations_only_append_and_old_bytes_survive(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    paths = {p: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    for fields in [("title=Renamed",), ("state=DONE",), ("reopen=true", "state=NEXT")]:
        i.ledger(s, "set", tid, *fields)
        for p, old in paths.items():
            assert p.read_bytes().startswith(old), "prior ledger bytes were rewritten"
        paths = {p: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    i.ledger(s, "check")


@pytest.mark.parametrize("damage", ["truncate", "rewrite", "delete"])
def test_destructive_local_history_edit_is_repaired_and_never_published(tmp_path, damage):
    from _promise_sync import pair, sync

    i, source, replica = pair(tmp_path)
    tid = i.add(source)
    i.ledger(source, "set", tid, "title=Published title")
    sync(i, source)
    sync(i, replica)
    path = next((replica / "ledger").glob("*.jsonl"))
    original = path.read_bytes()
    if damage == "delete":
        path.unlink()
    elif damage == "truncate":
        path.write_bytes(original.splitlines(keepends=True)[0])
    else:
        path.write_bytes(original.replace(b"Published title", b"Forged title"))
    result = sync(i, replica)
    sync(i, source)
    remote = i.git(source, "show", "origin/main:" + path.relative_to(replica).as_posix()).stdout.encode()
    assert remote.startswith(original), ("damaged history was published", damage, result)
    state, problems = i.state(replica)
    if path.exists() and path.read_bytes().startswith(original):
        assert state[tid]["title"] == "Published title"
    else:
        assert problems, ("damaged accepted history was silently read as valid", damage, result)
