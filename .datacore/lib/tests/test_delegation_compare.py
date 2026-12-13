"""The migration and the side-by-side comparison of delegation.py against the old watcher (fat-loss steps 9 and 10).

Written before delegation_compare.py. Real task ledgers in a temporary folder; nothing live is read or written.
"""
import json
from pathlib import Path

import pytest

import taskledger as L
import delegation as D
import delegation_compare as C

T0 = 1_800_000_000
H = 3600


def iso(t):
    import datetime
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


def space(root, name="2-datacore", delegation=True):
    p = Path(root) / name
    (p / ".datacore").mkdir(parents=True)
    (p / ".datacore" / "ledger-phase").write_text("taskledger\n")
    if delegation:
        (p / ".datacore" / "delegation-phase").write_text("delegation\n")
    return p


def add(p, title, at=T0, **fields):
    return L.Ledger(p, "winston@box", clock=lambda: iso(at)).add(title, **fields)


@pytest.fixture(autouse=True)
def roster(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(C, "is_person", lambda a: L.actor(str(a)) == "gregor")
    monkeypatch.setattr(C, "kind_of", lambda a: "human" if L.actor(str(a)) == "gregor" else "agent")


# ── step 9: the migration ─────────────────────────────────────────────────────

def old_state(d):
    d.mkdir(parents=True, exist_ok=True)
    (d / "delegation-watch-alerts.json").write_text(json.dumps({"open": {
        "2-datacore/t1": {"kind": "not_picked_up", "title": "late"},
        "5-plur/t2": {"kind": "no_assignee", "title": "nobody's"}}}))
    (d / "delegation-requests-reported.json").write_text(json.dumps({"told": {
        "2-datacore/r1": ["verified"], "2-datacore/r2": ["has", "late_check"], "2-datacore/r3": ["dismissed"],
        "2-datacore/r4": ["completed", "late_check"]}}))
    return d


def test_the_migration_carries_every_told_finding_and_every_told_stage(tmp_path):
    old, new = old_state(tmp_path / "old"), tmp_path / "new" / "delegation.json"
    assert C.migrate(old, new) == 0
    st = json.loads(new.read_text())
    assert st["open"] == {"2-datacore/t1/not_picked_up": "late", "5-plur/t2/no_assignee": "nobody's"}
    assert set(st["told"]["2-datacore/r1"]) >= {"has", "done", "review"}
    assert st["told"]["2-datacore/r2"] == ["has", "late_check"]
    assert set(st["told"]["2-datacore/r3"]) >= {"has", "cancelled", "gave_up"}
    assert set(st["told"]["2-datacore/r4"]) >= {"has", "review", "late_check"}
    assert C.migration_problems(old, new) == []


def test_the_migration_check_names_an_item_that_did_not_arrive(tmp_path):
    old, new = old_state(tmp_path / "old"), tmp_path / "new" / "delegation.json"
    C.migrate(old, new)
    st = json.loads(new.read_text())
    del st["open"]["5-plur/t2/no_assignee"]
    new.write_text(json.dumps(st))
    assert [p for p in C.migration_problems(old, new) if "5-plur/t2" in p]


def test_the_migration_never_overwrites_a_state_the_new_code_already_keeps(tmp_path):
    old, new = old_state(tmp_path / "old"), tmp_path / "new" / "delegation.json"
    new.parent.mkdir(parents=True)
    new.write_text(json.dumps({"open": {"x/y/stuck": "z"}}))
    assert C.migrate(old, new) == 1 and json.loads(new.read_text()) == {"open": {"x/y/stuck": "z"}}


# ── step 10: the comparison ───────────────────────────────────────────────────

def test_the_same_answers_and_the_explained_classes_pass(tmp_path):
    p = space(tmp_path)
    add(p, "late", assignee="miles", state="NEXT")
    add(p, "[NEEDS_REVIEW] waits for a person", state="WAITING", tags=["AI"])  # old: addressed to nobody
    r = C.compare(tmp_path, now=T0 + 30 * H)
    assert r["unexplained"] == [], r
    assert any(d["class"] == "waiting_is_the_owners_list" for d in r["explained"])


def test_an_unexplained_difference_hands_the_space_back_and_says_so(tmp_path, monkeypatch, capsys):
    p = space(tmp_path)
    add(p, "late", assignee="miles", state="NEXT")
    real = D.findings
    monkeypatch.setattr(D, "findings", lambda st, now, is_person: real(st, now, is_person)[:-1])  # the new code misses one
    sent = []
    rc = C.daily(tmp_path, now=T0 + 30 * H, out_dir=tmp_path / "results", send=lambda t: sent.append(t) or True)
    assert rc == 1 and "unexplained" in capsys.readouterr().out
    assert D.stopped(p) and not D.on(p) and sent and "2-datacore" in sent[0]
    assert list((tmp_path / "results").glob("*.txt"))


def test_a_clean_day_switches_nothing_back(tmp_path):
    p = space(tmp_path)
    add(p, "late", assignee="miles", state="NEXT")
    assert C.daily(tmp_path, now=T0 + 30 * H, out_dir=tmp_path / "results", send=lambda t: True) == 0
    assert D.on(p)
