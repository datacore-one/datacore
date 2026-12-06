"""Phase E: one switch per space (.datacore/ledger-phase says `taskledger`), read in one place.
Written before the code (owner goal and direction, 6 December 2026: consolidate, do not bridge)."""
from pathlib import Path

import taskledger as L


def switch(space, value="taskledger"):
    (space / ".datacore").mkdir(parents=True, exist_ok=True)
    (space / ".datacore" / "ledger-phase").write_text(value + "\n")


def test_a_space_is_switched_only_when_its_marker_says_taskledger(tmp_path):
    assert not L.switched(tmp_path)
    for old in ("0", "1"):
        switch(tmp_path, old)
        assert not L.switched(tmp_path)
    switch(tmp_path)
    assert L.switched(tmp_path)


def test_the_old_projection_hands_a_switched_space_to_the_new_printer(tmp_path):
    import ledger_project_org as P
    switch(tmp_path)
    (tmp_path / ".datacore" / "ledger-org-header").write_text("#+TITLE: Next actions\n")
    t = L.Ledger(tmp_path, "gregor@mac").add("Printed by the new ledger", state="NEXT")
    assert P.phase(tmp_path) == 2
    out = P.project_space(tmp_path)
    text = (tmp_path / "org" / "next_actions.org").read_text()
    assert "Printed by the new ledger" in text and t in text and text.splitlines()[1] == "#+TITLE: Next actions" and "Read-only" in text.splitlines()[0]
    assert "taskledger" in out


def test_the_import_of_hand_edits_never_touches_a_switched_space(tmp_path):
    import ledger_ingest_org as I
    switch(tmp_path)
    (tmp_path / "org").mkdir()
    (tmp_path / "org" / "next_actions.org").write_text("* TODO A hand edit\n")
    assert I.sync_state(tmp_path, actor="gregor") == {"dismissed": 0, "updated": 0, "switched": True}
    assert not (tmp_path / ".datacore" / "events").exists()


def test_a_switched_space_has_read_only_lists(tmp_path):
    import org_readonly
    switch(tmp_path)
    assert org_readonly.enabled(tmp_path)
