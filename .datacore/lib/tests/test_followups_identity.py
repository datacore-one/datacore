"""Owner follow-up decisions Q2 and Q3 (second board, 2026-09-23).

Q2  every ledger writer / identity caller resolves the actor with
    `actor_identity.this_actor(strict=True)` AT STARTUP and fails fast, naming
    identity.env and the registry. An explicit `--actor`, `DATACORE_ACTOR`, or
    a registry writer name still wins. Before Q2 they resolved non-strictly
    (hostname fallback) and failed only later, at `EventLog.append` (L10).
Q3  with `.datacore/ledger-edit-protocol` = 2, `projection_state` and
    `ledger_phase1_prepare` detect CHANGED fields type-strictly (canonical JSON
    bytes, as `edits.merge_values(strict=True)`), so an Org edit from 1 to True
    is proposed instead of silently read as "unchanged". Under protocol 1 the
    old Python `==` is kept.

Lean: DatacoreSpec/GitFleet.lean §5 (`startup_resolves_or_refuses`, ...),
DatacoreSpec/LedgerPolicy.lean (`Merge.changed_strict_sees_edit`, ...).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

import actor_identity

LIB = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, LIB / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def undeclared(monkeypatch):
    """A host with no DATACORE_ACTOR, no identity.env and no registry row."""
    monkeypatch.delenv("DATACORE_ACTOR", raising=False)
    monkeypatch.setattr(actor_identity, "resolve", lambda *a, **kw: (None, "none"))


def _refused(capsys, rc):
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "identity.env" in err and "infrastructure.yaml" in err


# ---------------------------------------------------------------- Q2: CLIs ---


# ------------------------------------------------------- Q2: library callers ---

def test_executor_default_actor_is_strict(undeclared):
    from executors import base
    with pytest.raises(actor_identity.UndeclaredActor):
        base._default_actor()


def test_executor_run_on_an_undeclared_host_invokes_nothing(undeclared):
    from executors import base

    class Probe(base.Executor):
        name = "probe"

        def _invoke(self, prompt, timeout_s):
            pytest.fail("invoked before resolving the actor")
    result = Probe().run("hi")
    assert result.error and "identity.env" in result.error


def test_env_actor_still_wins_everywhere(monkeypatch):
    monkeypatch.setenv("DATACORE_ACTOR", "declared-writer")
    from executors import base
    assert base._default_actor() == "declared-writer"
    assert actor_identity.this_actor(strict=True) == "declared-writer"


# ------------------------------------------------------------------ Q3 ---


def _inject_true(monkeypatch, module, authored):
    """The authored file carries `level: True` where the ledger has `1`.

    Org text parses every field to one type, so the 1/True pair cannot be typed
    into a file; it is injected at the snapshot boundary, which is exactly where
    the changed-field comparison reads it."""
    real = module.snapshot

    def snap(text, space):
        out = real(text, space)
        if text == authored:
            out["items"]["one"]["level"] = True
        return out
    monkeypatch.setattr(module, "snapshot", snap)
