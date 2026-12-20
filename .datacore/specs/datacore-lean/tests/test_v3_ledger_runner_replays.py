"""Live-code correspondence and counterexample replays for the v3 Lean models.

Only disposable files are used. No network, credentials, or real task execution.
"""
from pathlib import Path
from contextlib import contextmanager
import sys

import pytest

LIB = Path(__file__).resolve().parents[3] / "lib"
sys.path.insert(0, str(LIB))
import taskledger as L
import taskrun as R
import result_publish as RP


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    scratch = tmp_path / "home"
    scratch.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: scratch))
    monkeypatch.delenv("DATACORE_POLICY_PRINCIPAL", raising=False)
    monkeypatch.delenv("DATACORE_ACTOR", raising=False)
    monkeypatch.setattr(R, "chief_of_staff", lambda: None)


def ev(n, kind, writer="owner@host", data=None):
    return {"id": str(n), "task": "t", "type": kind, "writer": writer,
            "n": n, "lc": n, "at": "2026-12-20T00:00:00+00:00", "data": data or {}}


def test_ledger_owner_and_closed_gates():
    initial = [ev(1, "create", data={"title": "Task", "state": "TODO"}),
               ev(2, "claim", "worker@one")]
    s, p = L.fold(initial + [ev(3, "claim", "other@two"), ev(4, "release", "other@two")])
    assert s["t"]["holder"] == "worker@one" and not p
    s, p = L.fold(initial + [ev(3, "set", "worker@two", {"state": "DONE"})])
    assert s["t"]["state"] == "TODO" and "own work" in p[0]
    closed = initial + [ev(3, "set", data={"state": "DONE"})]
    s, p = L.fold(closed + [ev(4, "set", data={"title": "Changed"})])
    assert s["t"]["title"] == "Task" and s["t"]["holder"] is None and p
    s, p = L.fold(closed + [ev(4, "set", data={"state": "TODO", "reopen": True})])
    assert s["t"]["state"] == "TODO" and not p


def test_refused_close_must_not_create_repeat(tmp_path):
    owner = L.Ledger(tmp_path, "owner@host")
    worker = L.Ledger(tmp_path, "worker@host")
    tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d")
    worker.claim(tid)
    worker.set(tid, state="DONE")
    state, problems = L.state_of(tmp_path)
    assert state[tid]["state"] == "TODO"
    assert any("DONE on own work" in p for p in problems)
    successors = [t for t in state.values() if t.get("previous") == tid]
    assert len(successors) == 0


def test_accepted_close_creates_one_repeat_and_repeated_close_none(tmp_path):
    owner = L.Ledger(tmp_path, "owner@host")
    tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d")
    owner.set(tid, state="REVIEW")
    owner.set(tid, state="REVIEW")
    owner.set(tid, state="DONE")
    state, _ = L.state_of(tmp_path)
    successors = [t for t in state.values() if t.get("previous") == tid]
    assert len(successors) == 1 and successors[0]["scheduled"] == "2026-12-21"


def test_approval_creator_repeat_and_stale_stamp_gates():
    person = lambda who: who == "owner"
    args = (person, "worker", "worker@host", False)
    own = [ev(1, "create", "worker@host", {"approved_by": "owner"})]
    assert not R._approved(own, "t", *args)
    history = [ev(1, "create", "author@host"),
               ev(2, "set", data={"approved_by": "owner"}),
               ev(3, "set", "worker@host", {"body": "changed", "approved_by": "owner"})]
    assert not R._approved(history, "t", *args)
    assert R._approved(history + [ev(4, "set", data={"approved_by": "owner"})], "t", *args)
    repeat = [ev(1, "create", "stranger@host", {"previous": "p"})]
    assert not R._approved(repeat, "t", person, "worker", "worker@host", True)
    repeat[0]["writer"] = "worker@host"
    assert R._approved(repeat, "t", person, "worker", "worker@host", True)


def test_runner_must_check_refreshed_task(tmp_path, monkeypatch):
    space = tmp_path / "space"
    space.mkdir()
    led = L.Ledger(space, "owner@host")
    tid = led.add("Task", state="NEXT", assignee="worker", check="true")
    selected = L.state_of(space)[0][tid]
    observed = {}
    @contextmanager
    def marked(_):
        yield []
    monkeypatch.setattr(R, "marked", marked)
    monkeypatch.setattr(R, "check", lambda space, command, timeout: (observed.update(checked=command) or command == "true", "check failed"))
    monkeypatch.setattr(R, "fixes_itself", lambda *_: False)
    def execute(task, plan_only, timeout):
        observed.update(executed_check=task["check"], plan_only=plan_only)
        return "finished", "output"
    auth = RP.LeaseAuthority(space, state_path=tmp_path / "authority" / "leases.json")
    result, stop = R.one(space, selected, "worker@host", "audit-run", execute,
        is_person=lambda a: a == "owner", timeout=60, guard=lambda s: None,
        escaped=lambda s, token: [], before_claim=lambda s: led.set(tid, check="false"),
        today="2026-12-20", lease_authority=auth)
    assert observed == {"executed_check": "false", "plan_only": False, "checked": "false"}
    assert result["outcome"] == "failed" and stop is False
    assert L.state_of(space)[0][tid]["state"] != "REVIEW"


def test_execution_check_and_destination_share_the_approval_snapshot(tmp_path, monkeypatch):
    space = tmp_path / "space"
    space.mkdir()
    led = L.Ledger(space, "owner@host")
    tid = led.add("Selected", state="NEXT", assignee="worker", check="old", result_path="old.md")
    selected = L.state_of(space)[0][tid]
    observed = {}
    @contextmanager
    def marked(_):
        yield []
    monkeypatch.setattr(R, "marked", marked)
    monkeypatch.setattr(R, "fixes_itself", lambda *_: False)
    monkeypatch.setattr(R, "check", lambda s, c, t: (observed.update(checked=c) or c == "fresh", ""))
    def execute(task, plan_only, timeout):
        observed.update(executed_check=task["check"], destination=task["result_path"], plan_only=plan_only)
        return "finished", "fresh output"
    def guard(_):
        led.set(tid, title="Later edit", check="later", result_path="later.md")
        return None
    auth = RP.LeaseAuthority(space, state_path=tmp_path / "authority" / "leases.json")
    result, _ = R.one(space, selected, "worker@host", "audit-run", execute,
        is_person=lambda a: a == "owner", timeout=60, guard=guard, escaped=lambda s, token: [],
        before_claim=lambda s: led.set(tid, title="Fresh", check="fresh", result_path="fresh.md"),
        today="2026-12-20", lease_authority=auth)
    assert observed == {"executed_check": "fresh", "destination": "fresh.md", "plan_only": False, "checked": "fresh"}
    assert result["outcome"] == "review" and result["title"] == "Fresh"
    assert (space / "fresh.md").read_text() == "fresh output"
    assert not (space / "old.md").exists() and not (space / "later.md").exists()


def test_publication_refuses_wrong_holder_stale_and_expired_tokens(tmp_path):
    space = tmp_path / "space"
    space.mkdir()
    auth = RP.LeaseAuthority(space, state_path=tmp_path / "authority" / "leases.json")
    lease = auth.acquire("t", holder="worker", ttl=10, now=100)
    assert auth.acquire("t", holder="other", ttl=10, now=105) is None
    auth.publish_text("t", "result.md", "first", holder="worker", fencing_token=lease.fencing_token, now=105)
    for who, token, now in [("other", 1, 105), ("worker", 2, 105), ("worker", 1, 110)]:
        with pytest.raises(RP.FencedPublishError):
            auth.publish_text("t", "result.md", "bad", holder=who, fencing_token=token, now=now)
        assert (space / "result.md").read_text() == "first"
    replacement = auth.acquire("t", holder="other", ttl=10, now=110)
    assert replacement.fencing_token > lease.fencing_token
    with pytest.raises(RP.FencedPublishError):
        auth.publish_text("t", "result.md", "bad", holder="worker", fencing_token=lease.fencing_token, now=111)


def test_external_store_requires_commit_and_exact_true(tmp_path):
    class Store:
        def commit_fenced(self, task_id, **kw):
            return True
    # Protocol adapter returning success without committing does not publish.
    auth = RP.LeaseAuthority(tmp_path, state_path=tmp_path / "authority.json", lease_store=Store())
    with pytest.raises(RP.FencedPublishError, match="external lease validation failed"):
        auth.publish_text("t", "result.md", "bad", holder="worker", fencing_token=1, now=100)
    assert not (tmp_path / "result.md").exists()


def test_reappend_preserves_command_payload(tmp_path):
    led = L.Ledger(tmp_path, "owner@host")
    event = led.append("create", "task", {"title": "Task"}, event_id="command-1",
                       extra={"principal_id": "owner", "attempt_id": "attempt-1", "fence_token": 4})
    mine = led.path.read_text()
    assert L.reappend(tmp_path, "owner@host", "", mine) == 1
    reread = L.parse(led.path.read_text(), "owner@host")[0][0]
    assert L.command_payload(reread) == L.command_payload(event)


@pytest.mark.parametrize("failed", ["commit-list", "touched-paths"])
def test_unknown_commit_list_must_refuse_sync(tmp_path, monkeypatch, failed):
    replies = {
        ("rev-parse", "HEAD"): "head",
        ("rev-parse", "--abbrev-ref", "HEAD"): "main",
        ("remote", "get-url", "origin"): "file:///unused-audit-remote",
        ("rev-parse", "--verify", "-q", "refs/remotes/origin/main"): "base",
        ("diff", "--name-only", "origin/main...HEAD"): "code.py",
        ("log", "--format=%H%x00%s", "origin/main..HEAD"): "",
        ("rev-list", "origin/main..HEAD"): None if failed == "commit-list" else "sha",
        ("diff-tree", "--no-commit-id", "--name-only", "-r", "sha"): None,
    }
    monkeypatch.setattr(L, "_out", lambda repo, *args: replies[args])
    assert L.safe_to_sync(tmp_path, online=False), "Unknown commit enumeration must not authorize sync"
