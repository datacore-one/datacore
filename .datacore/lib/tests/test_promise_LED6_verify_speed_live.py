"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import time
from _promise_live import Install


def test_cli_and_reader_agree_within_ten_seconds(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    i.py(
        "from pathlib import Path; import sys; import taskledger as L; "
        "l=L.Ledger(Path(sys.argv[1]),'owner@fixture'); "
        "[l.add('Task '+str(n)) for n in range(300)]",
        s,
    )
    started = time.monotonic()
    p = i.ledger(s, "check")
    elapsed = time.monotonic() - started
    assert elapsed < 10, f"full check took {elapsed:.2f}s"
    assert not i.state(s)[1] and p.stdout.strip() == "ok"
    with next((s / "ledger").glob("*.jsonl")).open("a") as h:
        h.write("{bad\n")
    assert i.ledger(s, "check", check=False).returncode != 0
    assert i.state(s)[1], "state reader hid the checker's corrupt record"
