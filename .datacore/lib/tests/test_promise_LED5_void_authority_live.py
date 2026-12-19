"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_history import archived_judge, migration


@pytest.mark.parametrize("writer", ["owner@fixture", "self@fixture", "authorized@fixture", "impostor@fixture"])
def test_cancellation_by_any_writer_is_refused(tmp_path, writer):
    i = Install(tmp_path)
    s = i.repo()
    registry=i.root/'.datacore/registry'; registry.mkdir()
    (registry/'principals.yaml').write_text('principals:\n  owner: {kind: human, decision: final}\n  self: {kind: agent}\n  authorized: {kind: human}\n  impostor: {kind: agent}\n')
    tid = i.add(s,writer='self@fixture')
    before = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),sys.argv[2]).append('void',sys.argv[3],{})",
        s,
        writer,
        tid,
        check=False,
    )
    assert p.returncode != 0, f"{writer} wrote a forbidden cancel"
    assert {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")} == before


def test_original_authority_checks_remain_available_from_git(tmp_path):
    archived_judge(tmp_path, "LED5")


@pytest.mark.parametrize("actor", ["miles", "winston", "stranger", "tris"])
def test_actual_migration_preserves_authorized_and_unauthorized_historical_effects(tmp_path, actor):
    migration(tmp_path, "authority-" + actor)
