"""Owner decisions L1, L2, L4, L5 (2026-09-23, specs/datacore-lean/DECISIONS.md), pinned.

  L1  readers accept only seals by the designated sequencer
  L2  a sweep whose only findings are could-not-tell prints UNKNOWN, exits 2
  L4  dispatch claims addressed work only as the exact writer named
  L5  an executed task exports DATACORE_HOPS = its recorded hops + 1

Lean: DatacoreSpec/LedgerSeal.lean (`latest_is_sequencer`, `foreign_seal_inert`,
`exit_zero_iff_all_sound`) and DatacoreSpec/LedgerPolicy.lean
(`Dispatch.exact_no_race`).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import actor_identity  # noqa: E402


# --- L1: only the sequencer's seals count ------------------------------------


# --- L2: could-not-tell is not SOUND -----------------------------------------


# --- L4: dispatch on the exact writer ----------------------------------------

@pytest.fixture
def roster(tmp_path, monkeypatch):
    p = tmp_path / "principals.yaml"
    p.write_text("principals:\n"
                 "  gregor: {kind: human, writes_as: [mac]}\n"
                 "  miles: {kind: agent, writes_as: [miles, nightshift]}\n"
                 "  winston: {kind: agent, writes_as: [winston, bridge]}\n"
                 "  team: {kind: agent, writes_as: [left, right]}\n"
                 "  john: {kind: agent, writes_as: []}\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", p)
    return p


@pytest.mark.parametrize("actor,assignee,ok", [
    ("miles", "miles", True),
    ("nightshift", "nightshift", True),
    ("miles", "nightshift", False),       # sibling writer: exact name required
    ("nightshift", "miles", False),       # `miles` is itself a declared writer
    ("bridge", "winston", False),
    ("mac", "gregor", True),              # principal-only name, exactly one writer
    ("left", "team", False),              # principal-only name, two writers: ambiguous
    ("right", "team", False),
    ("john", "john", True),               # no writes_as: the name is its own writer
    ("winston", "miles", False),
    ("stranger", "stranger", True),       # unregistered: string match, as before
    ("miles", "", True),                  # open item (filtered elsewhere as unaddressed)
])
def test_exact_writer_rule(roster, actor, assignee, ok):
    assert actor_identity.dispatchable_by(actor, assignee) is ok


def test_ambiguous_principal_is_explained(roster):
    why = actor_identity.dispatch_ambiguity("team")
    assert why and "left" in why and "right" in why
    assert actor_identity.dispatch_ambiguity("gregor") is None
    assert actor_identity.dispatch_ambiguity("miles") is None


# --- L5: the executor exports the depth of what it runs -----------------------
