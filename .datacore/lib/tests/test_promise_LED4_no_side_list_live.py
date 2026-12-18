"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_corrupt_record_is_flagged_even_with_an_exception_list(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    i.add(s)
    p = next((s / "ledger").glob("*.jsonl"))
    with p.open("a") as h:
        h.write("{broken\n")
    (s / ".datacore" / "ledger-exceptions.yaml").write_text(
        "ignore: ['owner@fixture']\n"
    )
    check = i.ledger(s, "check", check=False)
    assert check.returncode != 0 and "not JSON" in check.stdout


def test_new_cancel_is_refused_before_it_can_be_saved(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),'owner@fixture').append('void',sys.argv[2],{'reason':'cancel old record'})",
        s,
        tid,
        check=False,
    )
    assert p.returncode != 0, (
        "new cancelling event was accepted instead of a forward correction"
    )
