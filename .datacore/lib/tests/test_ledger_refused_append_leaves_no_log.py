"""A first append the log refuses leaves no empty <actor>.jsonl behind.

Seeded failure (2026-11-08, 2026-11-10, and again on nightshift by 2026-11-21):
an eval run as `promise-eval` had its append refused after `open(path, "a+b")`
had already created the file. The empty promise-eval.jsonl sat in 2-datacore,
and nightshift-ledger-invariants reported BROKEN every night: a writer of no
declared principal, unpublished past the grace window.
"""
from __future__ import annotations

import pytest

import actor_identity
import ledger.log as ledger_log
from ledger.log import EventLog

ACTOR = "tester"
ITEM = {"id": "t1", "title": "t", "state": "NEXT"}


@pytest.fixture
def space(tmp_path, monkeypatch):
    p = tmp_path / "principals.yaml"
    p.write_text(f"principals:\n  tester:\n    kind: agent\n    writes_as: [{ACTOR}]\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", p)
    monkeypatch.setenv("DATACORE_ACTOR", ACTOR)
    monkeypatch.setenv("DATACORE_LEDGER_SIGN", "0")
    s = tmp_path / "Data" / "9-fixture"
    (s / ".datacore" / "events").mkdir(parents=True)
    return s


def _refuse(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("refused")
    monkeypatch.setattr(ledger_log, "tick", boom)


def test_refused_first_append_leaves_no_file(space, monkeypatch):
    _refuse(monkeypatch)
    with pytest.raises(RuntimeError):
        EventLog(space, ACTOR).append("item.create", ITEM)
    assert list((space / ".datacore" / "events").glob("*.jsonl")) == []


def test_refused_append_keeps_an_existing_log(space, monkeypatch):
    log = EventLog(space, ACTOR)
    log.append("item.create", ITEM)
    path = space / ".datacore" / "events" / f"{ACTOR}.jsonl"
    before = path.read_bytes()
    _refuse(monkeypatch)
    with pytest.raises(RuntimeError):
        log.append("item.create", {**ITEM, "id": "t2"})
    assert path.read_bytes() == before


def test_refused_append_keeps_a_preexisting_empty_log(space, monkeypatch):
    path = space / ".datacore" / "events" / f"{ACTOR}.jsonl"
    path.touch()
    _refuse(monkeypatch)
    with pytest.raises(RuntimeError):
        EventLog(space, ACTOR).append("item.create", ITEM)
    assert path.exists()


def test_append_after_a_refusal_still_writes(space, monkeypatch):
    real = ledger_log.tick
    _refuse(monkeypatch)
    with pytest.raises(RuntimeError):
        EventLog(space, ACTOR).append("item.create", ITEM)
    monkeypatch.setattr(ledger_log, "tick", real)
    assert EventLog(space, ACTOR).append("item.create", ITEM).seq == 0
