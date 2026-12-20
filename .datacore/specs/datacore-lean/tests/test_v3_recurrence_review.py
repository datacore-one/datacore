"""Local recurrence admission, using real ledger locks and disposable tasks."""
from contextlib import contextmanager
from pathlib import Path
import sys
import threading

import pytest

LIB = Path(__file__).resolve().parents[3] / "lib"
sys.path.insert(0, str(LIB))
import taskledger as L


@pytest.fixture
def ledger_space(tmp_path, monkeypatch):
    scratch_home = tmp_path / "home"
    scratch_home.mkdir()
    space = tmp_path / "space"
    space.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: scratch_home))
    monkeypatch.delenv("DATACORE_ACTOR", raising=False)
    monkeypatch.delenv("DATACORE_POLICY_PRINCIPAL", raising=False)
    return space


def test_refused_close_cannot_observe_another_close_and_duplicate_successor(ledger_space, monkeypatch):
    space = ledger_space
    owner = L.Ledger(space, "owner@host")
    worker = L.Ledger(space, "worker@host")
    tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d")
    worker.claim(tid)
    unlocked = threading.Event()
    owner_finished = threading.Event()
    original_lock = L._locked
    errors = []

    @contextmanager
    def owner_runs_at_first_worker_unlock(path):
        with original_lock(path):
            yield
        if threading.current_thread().name == "worker-close" and not unlocked.is_set():
            unlocked.set()
            assert owner_finished.wait(5), "owner could not finish after worker unlocked"

    def close(ledger, wait_for_worker=False):
        try:
            if wait_for_worker:
                assert unlocked.wait(5), "worker did not release its ledger lock"
            ledger.set(tid, state="DONE")
        except BaseException as error:
            errors.append(error)
        finally:
            if wait_for_worker:
                owner_finished.set()

    monkeypatch.setattr(L, "_locked", owner_runs_at_first_worker_unlock)
    threads = [threading.Thread(target=close, args=(worker,), name="worker-close", daemon=True),
               threading.Thread(target=close, args=(owner, True), name="owner-close", daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads), "ledger close deadlocked"
    assert not errors
    state, problems = L.state_of(space)
    successors = [task for task in state.values() if task.get("previous") == tid]
    assert state[tid]["state"] == "DONE"
    assert any("DONE on own work" in problem for problem in problems)
    assert len(successors) == 1
    assert successors[0]["created_by"] == "owner@host"


def test_recurrence_preserves_key_admission_and_run_metadata(ledger_space):
    owner = L.Ledger(ledger_space, "owner@host")
    tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d",
                    key="daily", attempt="old-run", failures=2)
    owner.set(tid, state="DONE")
    owner.set(tid, state="DONE")
    state, _ = L.state_of(ledger_space)
    successors = [task for task in state.values() if task.get("previous") == tid]
    assert len(successors) == 1
    successor = successors[0]
    assert successor["key"] == "daily"
    assert successor["series"] == tid
    assert successor["scheduled"] == "2026-12-21"
    assert not {"attempt", "failures"} & successor.keys()
    with pytest.raises(ValueError, match="a task with key daily is open or was cancelled"):
        owner.add("Duplicate", key="daily")


def test_cancelled_key_still_refuses_recurrence(ledger_space):
    owner = L.Ledger(ledger_space, "owner@host")
    tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d", key="daily")
    with pytest.raises(ValueError, match="a task with key daily is open or was cancelled"):
        owner.set(tid, state="CANCELLED")
    state, _ = L.state_of(ledger_space)
    assert state[tid]["state"] == "CANCELLED"
    assert not any(task.get("previous") == tid for task in state.values())
