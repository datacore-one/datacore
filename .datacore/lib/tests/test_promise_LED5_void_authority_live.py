"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install


@pytest.mark.parametrize("writer", ["owner@fixture", "impostor@fixture"])
def test_cancellation_by_any_writer_is_refused(tmp_path, writer):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    before = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),sys.argv[2]).append('void',sys.argv[3],{})",
        s,
        writer,
        tid,
        check=False,
    )
    assert p.returncode != 0, f"{writer} wrote a forbidden cancel"
    assert {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")} == before
