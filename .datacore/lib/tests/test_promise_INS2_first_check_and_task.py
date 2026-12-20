"""INS-2: "Right after install, a first health check passes and a task can be
created, completed and seen in the history."

Kind: deterministic, end to end on a fresh install built from `git archive HEAD`
by following INSTALL.md (see _fresh_install.py) -- nothing hand-configured after.
  - the v3 first health checks (`ledger_health.py`, `jobcheck.py`, `taskledger.py check`,
    `gitsync.py check`) report no FAIL;
  - a task is created and completed through the current taskledger CLI, and
    both its replayed state and its durable history retain that outcome.

Seeded failure: a fresh install whose health check FAILs on this fleet's jobs /
remotes, or whose first item.create is refused (2026-09-19: "unregistered
writer" on an install with no principals.yaml).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEV_TESTS = ROOT / ".datacore" / "modules" / "dev" / "tests"
for _p in (Path(__file__).resolve().parent, DEV_TESTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import _fresh_install as F  # noqa: E402
if not (F.REAL / "INSTALL.md").is_file() and (ROOT / "INSTALL.md").is_file():
    F.REAL = ROOT
    F.GUIDE = ROOT / "INSTALL.md"

TITLE = "first task on a fresh install"


@pytest.fixture(scope="module")
def install(tmp_path_factory):
    return F.follow_guide(tmp_path_factory.mktemp("ins2"))


def test_first_health_check_passes(install):
    lh = install.run('python3 .datacore/lib/ledger_health.py --root "$PWD"', timeout=55)
    assert lh.returncode == 0, f"ledger_health failed (rc {lh.returncode}): {lh.stderr[-400:]}"
    assert "{" in lh.stdout, f"ledger_health produced no JSON report: {lh.stdout[-400:]}"
    lh_report = json.loads(lh.stdout[lh.stdout.index("{"):])
    assert lh_report["ok"] is not False and lh_report["spaces_broken"] == 0, (
        f"a fresh install fails ledger health: {lh_report}"
    )

    jc = install.run("python3 .datacore/lib/jobcheck.py run --machine fresh --space 0-personal --dry", timeout=55)
    assert jc.returncode == 0, (
        f"a fresh install fails jobcheck (rc {jc.returncode}): {(jc.stdout + jc.stderr)[-400:]}"
    )
    assert "0 failing" in jc.stdout, f"unexpected jobcheck output on fresh install: {jc.stdout!r}"

    tl = install.run("python3 .datacore/lib/taskledger.py --space 0-personal --writer fixture@fresh check", timeout=55)
    assert tl.returncode == 0 and tl.stdout.strip() == "ok", (
        f"taskledger check failed on fresh install: {(tl.stdout + tl.stderr)[-400:]}"
    )

    gs = install.run("python3 .datacore/lib/gitsync.py check", timeout=55)
    assert gs.returncode == 0 and "{" in gs.stdout, (
        f"gitsync check failed on fresh install (rc {gs.returncode}): {(gs.stdout + gs.stderr)[-400:]}"
    )
    json.loads(gs.stdout[gs.stdout.index("{"):])


def test_a_task_is_created_completed_and_in_the_history(install):
    _task_round_trip(install)


def test_task_round_trip_once_the_inbox_exists(tmp_path):
    """Isolates the ledger path from INS-1's template step: the inbox the guide
    meant to create is created, nothing else is configured."""
    inst = F.follow_guide(tmp_path)
    inst.run("mkdir -p 0-personal/org && cp .datacore/templates/org/inbox.org.example 0-personal/org/inbox.org")
    _task_round_trip(inst)


def _task_round_trip(install):
    cli = "python3 .datacore/lib/taskledger.py --space 0-personal --writer fixture@fresh"
    add = install.run(f'{cli} add "{TITLE}"')
    assert add.returncode == 0, f"create failed: {(add.stdout + add.stderr)[-400:]}"
    m = re.search(r"\b([0-9a-f]{32})\b", add.stdout)
    assert m, f"create returned no id: {add.stdout[-300:]}"
    done = install.run(f"{cli} set {m.group(1)} state=DONE")
    assert done.returncode == 0, f"complete failed: {(done.stdout + done.stderr)[-400:]}"
    items = install.run(f"{cli} state {m.group(1)}")
    assert items.returncode == 0, items.stderr
    task = json.loads(items.stdout)
    assert task["title"] == TITLE and task["state"] == "DONE", task
    history = install.data / "0-personal/ledger/fixture@fresh.jsonl"
    events = [json.loads(line) for line in history.read_text().splitlines()]
    assert [e["type"] for e in events] == ["create", "set"]
    assert all(e["task"] == m.group(1) for e in events)
    assert events[-1]["data"]["state"] == "DONE"
    assert install.run(f"{cli} check").returncode == 0
