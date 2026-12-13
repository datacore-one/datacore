"""Which old-ledger writer log is this host's own (DIP-0044), and where the
repository registry comes from.

The old event ledger is frozen since every space switched to the task ledger
(DIP-0034); the autosave's foreign-log hold-back went with it. `own_writer_log`
stays because the nightshift module's preflight still asks it."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import ledger_transport as lt  # noqa: E402


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout


PRINCIPALS = {"winston": "winston", "bridge": "winston", "tris": "tris", "mac": "gregor"}


def _hermes(monkeypatch):
    """This host writes as tris; the registry knows winston, bridge, tris, mac."""
    monkeypatch.setattr(lt, "_own_principal", lambda: ("tris", "tris"))
    monkeypatch.setattr(lt, "_principal_of", lambda w: PRINCIPALS.get(w))


def test_own_writer_log_is_this_hosts_principal_only(monkeypatch):
    _hermes(monkeypatch)
    assert lt.own_writer_log(".datacore/events/tris.jsonl")
    assert not lt.own_writer_log(".datacore/events/winston.jsonl")
    assert not lt.own_writer_log(".datacore/events/transporter.jsonl")   # declared by nobody: not own
    assert not lt.own_writer_log("org/next_actions.org")


def test_unresolved_identity_owns_nothing(monkeypatch):
    monkeypatch.setattr(lt, "_own_principal", lambda: (None, ""))
    monkeypatch.setattr(lt, "_principal_of", lambda w: PRINCIPALS.get(w))
    assert not lt.own_writer_log(".datacore/events/tris.jsonl")


def test_writer_log_pattern_matches_only_event_logs():
    m = lt._WRITER_LOG.search
    assert m(".datacore/events/winston.jsonl").group(1) == "winston"
    assert m("5-plur/.datacore/events/tris.jsonl").group(1) == "tris"
    assert m("org/next_actions.org") is None
    assert m(".datacore/events/winston.jsonl.bak") is None
    assert m("notes/.datacore/events.jsonl") is None


# ── registry fallback ───────────────────────────────────────────────────────

def test_registry_falls_back_to_the_shipped_copy(tmp_path, monkeypatch):
    """hermes: `--root ~/Data` is a directory of space clones with no
    `.datacore/registry`; the registry beside the code tree applies.

    That copy is installation-private (gitignored since 2026-10-17), so a bare
    checkout has none; the test puts one beside a stand-in code tree."""
    beside = tmp_path / "code" / ".datacore" / "registry" / "repositories.yaml"
    beside.parent.mkdir(parents=True)
    beside.write_text("repositories:\n  <root>:\n    category: code\n  1-team:\n    category: knowledge\n")
    monkeypatch.setattr(lt, "SHIPPED_REGISTRY", beside)
    root = tmp_path / "data"
    root.mkdir()
    assert not (root / ".datacore" / "registry" / "repositories.yaml").exists()
    reg = lt._registry(root)
    assert reg == {"<root>": {"category": "code"}, "1-team": {"category": "knowledge"}}, reg


def test_no_registry_anywhere_is_an_empty_one(tmp_path, monkeypatch):
    """A checkout with no installation registry classifies by space marker only
    (ledger upgrade Phase 3, audit C12): the registry reads as empty, not an error."""
    monkeypatch.setattr(lt, "SHIPPED_REGISTRY", tmp_path / "absent.yaml")
    assert lt._registry(tmp_path) == {}


def test_root_copy_wins_over_the_shipped_one(tmp_path):
    reg = tmp_path / ".datacore" / "registry"
    reg.mkdir(parents=True)
    (reg / "repositories.yaml").write_text("repositories:\n  9-only:\n    category: knowledge\n")
    assert lt._registry(tmp_path) == {"9-only": {"category": "knowledge"}}


def test_sync_all_says_when_nothing_registered_is_present(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(lt, "_registry", lambda root: {"5-plur": {"category": "knowledge"}})
    assert lt.sync_all(tmp_path) == 0
    out = capsys.readouterr().out
    assert "no registered repository is checked out under" in out
    assert "1 registered" in out
