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


# --- the task tools write a switched space through the one door ------------------------------

import json
import os
import subprocess
import sys

ADAPTER = Path(__file__).resolve().parent.parent / "org_workspace_adapter.py"


def tool(*args, env_writer="mac@mac"):
    env = {**os.environ, "DATACORE_LEDGER_WRITER": env_writer}
    p = subprocess.run([sys.executable, str(ADAPTER), *args], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout)


def printed_space(tmp_path):
    import ledger_project_org as P
    space = tmp_path / "2-sp"
    switch(space)
    t = L.Ledger(space, "gregor@mac").add("Existing task", state="NEXT", tags=["AI"])
    P.project_space(space)
    return space, t


def test_the_task_tool_updates_and_completes_through_the_new_ledger(tmp_path):
    space, t = printed_space(tmp_path)
    org = str(space / "org" / "next_actions.org")
    tool("update", "--file", org, "--id", t, "--state", "WAITING", "--property", "WAITING_FOR=the owner")
    s = L.state_of(space)[0][t]
    assert s["state"] == "WAITING" and (s.get("properties") or {}).get("WAITING_FOR") == "the owner"
    tool("complete", "--file", org, "--id", t)
    assert L.state_of(space)[0][t]["state"] == "DONE"
    assert not (space / ".datacore" / "events").exists()  # nothing written to the old ledger
    assert all(e["writer"] in ("gregor@mac", "mac@mac") for e in L.load(space)[0])
    assert "Existing task" in (space / "org" / "next_actions.org").read_text()


def test_a_task_the_tool_adds_to_a_switched_list_keeps_its_id(tmp_path):
    space, _ = printed_space(tmp_path)
    out = tool("add", "--allow-any-file", "--file", str(space / "org" / "next_actions.org"),
               "--heading", "Added by the tool", "--state", "TODO", "--property", "DONE_WHEN=a check")
    s = L.state_of(space)[0]
    assert out["id"] in s and s[out["id"]]["title"] == "Added by the tool"
    assert (s[out["id"]].get("properties") or {}).get("DONE_WHEN") == "a check"


def test_the_printed_list_keeps_a_task_closed_today(tmp_path):
    """Found while porting: neither caller passed `now`, so a finished task vanished at once."""
    t = L.Ledger(tmp_path, "gregor@mac").add("Closed today", state="NEXT")
    L.Ledger(tmp_path, "gregor@mac").set(t, state="CANCELLED")
    assert "Closed today" in L.printed(tmp_path)
