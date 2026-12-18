"""Fixtures and the collection gate for promise TSK-11's evals (ledger upgrade O1-O4).

"An ordinary edit to a task file never stops a space." The evals are promise
evals: promise_gate.py collects them in an ordinary run only once TSK-11 is
green in the committed baseline (the gate in .datacore/conftest.py); the
scoreboard switch always collects them:

    PROMISE_EVALS_ALL=1 pytest .datacore/evals/ledger-upgrade/phase4 -v

The index, with each row's status and seeded failure, is
`<system space>/1-tracks/dev/ledger-upgrade/EVALS.yaml`.

State isolation (DATACORE_STATE, git config, ledger keys) comes from
`.datacore/conftest.py`, which `.datacore/pytest.ini` makes apply here.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
LIB = HERE.parents[2] / "lib"
for p in (str(LIB), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)




import _ledger_drill  # noqa: E402


@pytest.fixture
def sandbox(tmp_path_factory, monkeypatch):
    """Current-ledger fixture; no real task, private layer or event is copied."""
    root = Path(os.path.realpath(tmp_path_factory.mktemp("ledger-drill")))
    monkeypatch.setenv("DATACORE_ACTOR", _ledger_drill.HUMAN)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", _ledger_drill.HUMAN + "@fixture")
    monkeypatch.setenv("DATACORE_ROOT", str(root))
    space = _ledger_drill.seed_space(root)
    baseline = _ledger_drill.cycle(space)
    assert not baseline.stopped, f"Unedited current-ledger fixture failed: {baseline.reason}"
    return space
