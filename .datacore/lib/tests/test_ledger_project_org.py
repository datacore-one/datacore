"""ledger_project_org: the printer of switched spaces' task lists.

A space whose `.datacore/ledger-phase` says `taskledger` gets its next_actions.org
printed from the task ledger with its authored header; any other space is left
as it is. The CLI reports every selected space without task titles.
"""
import json
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import ledger_project_org as G  # noqa: E402
import taskledger  # noqa: E402

WRITER = "tester@testhost"


def _space(root, name="9-drill", switched=True, events=True):
    space = root / name
    (space / "org").mkdir(parents=True)
    (space / ".datacore").mkdir(exist_ok=True)
    if events:  # the frozen old event folder every live space still carries (the --all selection)
        (space / ".datacore" / "events").mkdir()
    if switched:
        (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    return space


def test_a_switched_space_is_printed_with_its_authored_header(tmp_path):
    space = _space(tmp_path)
    (space / G.HEADER_COPY).write_text("#+TITLE: Drill\n#+TAGS: AI(a) research(r)\n")
    taskledger.Ledger(space, WRITER).add("Alpha task", tags=["research"])
    assert G.project_space(space).startswith("printed by taskledger")
    text = (space / G.ORG).read_text()
    assert text.startswith("# Generated from the ledger.")
    assert "#+TITLE: Drill\n#+TAGS: AI(a) research(r)\n" in text
    assert "* TODO Alpha task  :research:" in text
    assert text == G.taskledger_text(space)


def test_a_space_not_on_the_task_ledger_is_left_as_it_is(tmp_path):
    space = _space(tmp_path, switched=False)
    (space / G.ORG).write_text("* TODO Authored\n")
    assert "not generated" in G.project_space(space)
    assert (space / G.ORG).read_text() == "* TODO Authored\n"
    (space / ".datacore" / "ledger-phase").write_text("0\n")
    assert "not generated" in G.project_space(space)


@pytest.mark.parametrize("marker", ["1", "", "2", "unknown"])
def test_any_other_marker_is_refused_including_the_old_phase_1(tmp_path, marker):
    space = _space(tmp_path, switched=False)
    (space / ".datacore" / "ledger-phase").write_text(marker)
    (space / G.ORG).write_text("* TODO Authored\n")
    with pytest.raises(ValueError, match="phase marker"):
        G.project_space(space)
    assert (space / G.ORG).read_text() == "* TODO Authored\n"


def test_phase_reads_the_switch(tmp_path):
    assert G.phase(_space(tmp_path, "1-a")) == 2
    assert G.phase(_space(tmp_path, "2-b", switched=False)) == 0


def test_list_revision_accepts_the_ledgers_own_print_and_refuses_a_stale_one(tmp_path):
    space = _space(tmp_path)
    tid = taskledger.Ledger(space, WRITER).add("Alpha task")
    G.project_space(space)
    revision = G.list_revision(space)
    assert revision == G.list_revision(space)
    taskledger.Ledger(space, WRITER).set(tid, state="NEXT")
    with pytest.raises(ValueError, match="differ"):
        G.list_revision(space)
    G.project_space(space)
    assert G.list_revision(space) != revision


def test_list_revision_refuses_a_space_not_on_the_task_ledger(tmp_path):
    space = _space(tmp_path, switched=False)
    (space / G.ORG).write_text("* TODO Authored\n")
    with pytest.raises(ValueError):
        G.list_revision(space)


def test_the_report_names_every_space_and_no_task_title(tmp_path, capsys):
    printed = _space(tmp_path, "1-printed")
    taskledger.Ledger(printed, WRITER).add("A secret title")
    authored = _space(tmp_path, "2-authored", switched=False)
    (authored / G.ORG).write_text("* TODO Authored source\n")
    _space(tmp_path, "3-no-events", events=False)
    assert G.main(["--root", str(tmp_path), "--all", "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"version": 1, "spaces": [
        {"space": "1-printed", "status": "authored"}, {"space": "2-authored", "status": "authored"}]}
    assert "A secret title" not in out
    assert "A secret title" in (printed / G.ORG).read_text()
    assert (authored / G.ORG).read_text() == "* TODO Authored source\n"


def test_one_space_by_name(tmp_path, capsys):
    space = _space(tmp_path, "5-plur")
    taskledger.Ledger(space, WRITER).add("Alpha task")
    assert G.main(["--root", str(tmp_path), "--space", "5-plur"]) == 0
    assert "printed by taskledger" in capsys.readouterr().out
    assert "Alpha task" in (space / G.ORG).read_text()


@pytest.mark.parametrize("selection", ["../foreign", "/outside", "link"])
def test_the_cli_cannot_select_outside_its_root(tmp_path, monkeypatch, selection):
    data = tmp_path / "Data"
    data.mkdir()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (data / "link").symlink_to(foreign, target_is_directory=True)
    monkeypatch.setattr(G, "project_space", lambda *a, **kw: pytest.fail("escaped selection reached the printer"))
    with pytest.raises(SystemExit) as caught:
        G.main(["--root", str(data), "--space", selection, "--json"])
    assert caught.value.code == 2
