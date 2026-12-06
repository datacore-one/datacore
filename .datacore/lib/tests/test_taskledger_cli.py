"""The task ledger's command line (DIP-0034): add, set, claim, release, check, print, state.

Written before the command line existed. Every writer -- the owner, the app, an agent --
goes through these seven commands; nothing else writes the ledger.
"""
import json
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]


def run(space, *args, writer="gregor@mac"):
    return subprocess.run([sys.executable, str(LIB / "taskledger.py"), "--space", str(space), "--writer", writer,
                           *args], capture_output=True, text=True)


def test_add_prints_the_new_task_id_and_state_shows_it(tmp_path):
    r = run(tmp_path, "add", "Write the spec", "--state", "NEXT", "--field", 'tags=["AI"]', "--field", "priority=A")
    assert r.returncode == 0, r.stderr
    task = r.stdout.strip()
    assert len(task) == 32
    s = run(tmp_path, "state", task)
    shown = json.loads(s.stdout)
    assert shown["title"] == "Write the spec" and shown["state"] == "NEXT"
    assert shown["tags"] == ["AI"] and shown["priority"] == "A"


def test_set_claim_release_and_the_whole_state(tmp_path):
    task = run(tmp_path, "add", "Fix the importer").stdout.strip()
    assert run(tmp_path, "set", task, "state=NEXT", "assignee=miles").returncode == 0
    assert run(tmp_path, "claim", task, writer="miles@dayshift").returncode == 0
    held = json.loads(run(tmp_path, "state", task).stdout)
    assert held["holder"] == "miles@dayshift" and held["assignee"] == "miles"
    assert run(tmp_path, "release", task, writer="miles@dayshift").returncode == 0
    everything = json.loads(run(tmp_path, "state").stdout)
    assert everything[task]["holder"] is None


def test_a_refused_change_is_reported_and_exits_nonzero(tmp_path):
    task = run(tmp_path, "add", "Ship it").stdout.strip()
    assert run(tmp_path, "set", task, "state=DONE").returncode == 0
    r = run(tmp_path, "set", task, "state=NEXT")  # closed stays closed
    assert r.returncode == 2
    assert "ignored" in r.stderr
    assert json.loads(run(tmp_path, "state", task).stdout)["state"] == "DONE"
    assert run(tmp_path, "set", task, "state=NEXT", "reopen=true").returncode == 0


def test_the_worker_cannot_approve_own_work(tmp_path):
    task = run(tmp_path, "add", "Draft the post").stdout.strip()
    run(tmp_path, "claim", task, writer="tris@box")
    run(tmp_path, "set", task, "state=REVIEW", writer="tris@box")
    r = run(tmp_path, "set", task, "state=DONE", writer="tris@box")
    assert r.returncode == 2 and "own work" in r.stderr
    assert run(tmp_path, "set", task, "state=DONE").returncode == 0


def test_check_is_clean_then_catches_an_edited_line(tmp_path):
    task = run(tmp_path, "add", "One").stdout.strip()
    run(tmp_path, "set", task, "state=NEXT")
    ok = run(tmp_path, "check")
    assert ok.returncode == 0 and ok.stdout.strip() == "ok"
    f = tmp_path / "ledger" / "gregor@mac.jsonl"
    f.write_text(f.read_text().replace("One", "Two", 1))
    bad = run(tmp_path, "check")
    assert bad.returncode == 1 and "chain broken" in bad.stdout


def test_print_writes_the_one_task_list(tmp_path):
    task = run(tmp_path, "add", "Read the DIP", "--state", "NEXT", "--field", "priority=A").stdout.strip()
    out = tmp_path / "next_actions.org"
    r = run(tmp_path, "print", "--out", str(out), "--header", "#+TITLE: Next actions")
    assert r.returncode == 0, r.stderr
    text = out.read_text()
    assert text.splitlines()[0].startswith("# Generated from the ledger")
    assert text.splitlines()[1] == "#+TITLE: Next actions"
    assert "* NEXT [#A] Read the DIP" in text and f":ID: {task}" in text


def test_a_field_value_that_is_not_json_is_kept_as_text(tmp_path):
    task = run(tmp_path, "add", "Plain", "--field", "context=see the 3 notes").stdout.strip()
    assert json.loads(run(tmp_path, "state", task).stdout)["context"] == "see the 3 notes"


def test_writer_is_required(tmp_path):
    r = subprocess.run([sys.executable, str(LIB / "taskledger.py"), "--space", str(tmp_path), "add", "x"],
                       capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode != 0 and "writer" in r.stderr
