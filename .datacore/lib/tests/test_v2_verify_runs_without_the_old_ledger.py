"""v2_verify on a space switched to the task ledger, with the old ledger package gone.

The old ledger package (`lib/ledger/`) was deleted on 13 December 2026. Two checks
still imported it: "events signed" (`ledger.keys`, `ledger.events`) and "seals
verify" / "finality" (`ledger.hub`, `ledger/events.py`). Each caught the failed
import and printed a permanent "could not check" row about machinery that no
longer exists. A row that can never turn green is a false report: it asks a
question the system stopped asking (DIP-0034, "Why no signatures and no seals").

The task ledger's own check (`taskledger.check`, the "hash chains" row) is what
guards each writer's file now, and it must still pass here.
"""
import json
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))

import taskledger  # noqa: E402
import v2_verify  # noqa: E402

# The only checks this test runs: the task ledger's, plus every check that used the old package.
KEEP = {"check_ledger", "check_signed_events", "check_finality"}
DELETED = ("ledger.keys", "ledger.events", "ledger.hub", "events.py", "ledger.seal", "seal")


def _switched_space(root: Path) -> Path:
    space = root / "2-test"
    (space / ".datacore").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    taskledger.Ledger(space, "tester@host").add("a task")  # one real, chained writer file
    return space


def _run(monkeypatch, tmp_path, capsys):
    space = _switched_space(tmp_path)
    monkeypatch.setattr(v2_verify, "ROOT", tmp_path)
    monkeypatch.setattr(v2_verify, "spaces", lambda: [space])
    for name in dir(v2_verify):
        if name.startswith("check_") and name not in KEEP:
            monkeypatch.setattr(v2_verify, name, lambda *a, **k: None)
    for mod in ("ledger", "ledger.keys", "ledger.events", "ledger.hub"):
        monkeypatch.setitem(sys.modules, mod, None)  # the package is gone: importing it raises
    monkeypatch.setattr(sys, "argv", ["v2_verify.py", "--json"])
    capsys.readouterr()
    rc = v2_verify.main()
    return rc, json.loads(capsys.readouterr().out)["checks"]


def test_the_task_ledger_check_still_runs_and_passes(monkeypatch, tmp_path, capsys):
    rc, rows = _run(monkeypatch, tmp_path, capsys)
    chains = [r for r in rows if r["name"] == "hash chains"]
    assert chains and chains[0]["ok"] is True, rows
    assert chains[0]["detail"].startswith("1/1 verify"), chains[0]
    assert rc == 0, rows


def test_no_row_asks_about_the_deleted_old_ledger(monkeypatch, tmp_path, capsys):
    rc, rows = _run(monkeypatch, tmp_path, capsys)
    stale = [r for r in rows if any(word in (r["name"] + " " + r["detail"]) for word in DELETED)
             or r["name"] in ("events signed", "seals verify", "finality / sequencer", "finality vocabulary")]
    assert not stale, f"rows about the deleted old ledger: {stale}"
    assert not [r for r in rows if r["ok"] is False], rows
