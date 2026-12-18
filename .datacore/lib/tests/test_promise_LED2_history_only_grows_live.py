"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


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
