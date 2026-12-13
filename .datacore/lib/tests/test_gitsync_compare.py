"""The side-by-side comparison of the old sync and the one door on this machine's real spaces (fat-loss step 10).

Each space is copied into a scratch folder (its uncommitted files included) with its own copy of the remote;
the old cycle runs on one copy, the one door on the other, and what each published is compared path by path.
A difference outside the registry of explained classes is unexplained: the daily run then writes this
machine's off switch (owner, 13 December 2026)."""
import json
import subprocess

import pytest

import gitsync
import gitsync_compare as C
from tests.test_gitsync import clone, git, make_origin, private_home, push_change, write  # noqa: F401


@pytest.fixture
def root(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={".datacore/config.yaml": "name: x\n", ".datacore/ledger-phase": "taskledger\n",
                                             "ledger/w@mac.jsonl": '{"n":1}\n', "org/inbox.org": "* Inbox\n"})
    r = tmp_path / "Data"
    r.mkdir()
    space = r / "2-space"
    a.rename(space)
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "cat > /dev/null")
    return r, space, origin


def snapshot(space):
    return (git(space, "rev-parse", "HEAD"), git(space, "status", "--porcelain"), (space / "ledger/w@mac.jsonl").read_text())


def test_the_comparison_leaves_the_live_space_and_its_remote_untouched(root, tmp_path):
    r, space, origin = root
    write(space, "journal/today.md", "session\n")
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    before, remote = snapshot(space), git(origin, "rev-parse", "main")
    C.compare_space(space, tmp_path / "work")
    assert snapshot(space) == before and git(origin, "rev-parse", "main") == remote


def test_session_work_the_old_cycle_leaves_is_an_explained_difference(root, tmp_path):
    r, space, origin = root
    write(space, "journal/today.md", "session\n")
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [], out
    assert any(d["path"] == "journal/today.md" and d["class"] == "spaces-straight-to-main" for d in out["differences"])


def test_a_ledger_line_only_one_side_published_is_unexplained(root, tmp_path, monkeypatch):
    r, space, origin = root
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    real = gitsync.sync_repo
    monkeypatch.setattr(C, "new_door", lambda copy, state: (subprocess.run(["git", "-C", str(copy), "checkout", "--", "ledger"]),
                                                           real(copy, "knowledge"))[1])
    out = C.compare_space(space, tmp_path / "work")
    assert [d["path"] for d in out["unexplained"]] == ["ledger/w@mac.jsonl"], out


def test_the_daily_run_writes_the_off_switch_on_an_unexplained_difference_once_a_day(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    calls = []
    monkeypatch.setattr(C, "compare_space", lambda s, w: (calls.append(s), {"space": str(s), "differences": [],
                                                                            "unexplained": [{"path": "x"}]})[1])
    assert C.daily(r) == 1
    assert (st / "gitsync-off").exists() and len(calls) == 1
    saved = list((st / "gitsync-compare").glob("*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text())["unexplained"] == 1
    assert C.daily(r) == 0 and len(calls) == 1, "once a day: the second run of the day does nothing"


def test_a_clean_daily_run_leaves_the_switch_on(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    write(space, "journal/today.md", "session\n")
    assert C.daily(r) == 0
    assert not (st / "gitsync-off").exists()
