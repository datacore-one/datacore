"""The runner keeps out of the morning briefing's way (16 December 2026). Written before the code.

At 07:15 UTC on 16 December Winston's cron container was killed for memory (4Gi). The runner had taken a
repair task at 07:05; the Hermes agent ran the inbox job by hand twice, each hit the terminal's 30-second
timeout and kept running (0.3 and 2.2 GB), while the morning briefing's generation started at 07:15 (1.1 GB).
The kernel kills the whole container, so the briefing died with them.

Two rules:
- No runner pass starts, and no further task starts, while the morning run is in progress on this machine
  (its record ~/.datacore/cos/morning-run.json: started, not finished, its process still the one recorded).
- Whatever the agent started and left running is stopped when the task ends. Hermes starts every terminal
  command in a new session, so a process group cannot reach them; the runner marks the task's environment and
  stops every process that still carries the mark.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import taskledger as L
import taskrun as R

OWNER = "gregor@mac"
TODAY = "2026-12-16"
WINSTON = "winston@winston"


def work(space, title, writer=OWNER, assignee="winston", tags=("AI",), check="true", **fields):
    return L.Ledger(space, writer).add(title, state=fields.pop("state", "NEXT"), tags=list(tags),
                                        assignee=assignee, check=check, **fields)


class Stand:
    def __init__(self, answers=None, during=None):
        self.calls, self.answers, self.during = [], answers or {}, during

    def __call__(self, task, plan_only, timeout):
        self.calls.append((task["title"], plan_only))
        if self.during:
            self.during(task)
        return self.answers.get(task["title"], ("finished", "ok"))


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))


def go(spaces, execute, morning_path, **kw):
    kw.setdefault("today", TODAY)
    kw.setdefault("people", lambda actor: actor == "gregor")
    kw.setdefault("sync", lambda space: True)
    kw.setdefault("guard", lambda space: None)
    kw.setdefault("escaped", lambda space, token: [])
    kw.setdefault("paused", lambda agent: "")
    kw.setdefault("overnight", False)
    kw.setdefault("morning", lambda: R.morning_busy(morning_path))
    return R.run([Path(s) for s in spaces], WINSTON, execute, **kw)


def stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def record(path, *, started=None, finished=None, pid=None, proc_start="same"):
    started = started or datetime.now(timezone.utc)
    pid = os.getpid() if pid is None else pid
    d = {"date": started.date().isoformat(), "started_at": stamp(started), "pid": pid,
         "proc_start": R.process_start(pid) if proc_start == "same" else proc_start}
    if finished:
        d.update(finished_at=stamp(finished), rc=0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d) + "\n")
    return path


def runs(space):
    out = []
    for p in sorted((Path(space) / "log").glob("*/*.jsonl")):
        out += [json.loads(x) for x in p.read_text().splitlines()]
    return [r for r in out if r["type"] == "run"]


# The morning lock ----------------------------------------------------------------------------------------------

def test_nothing_starts_while_the_morning_briefing_runs(tmp_path):
    space, m = tmp_path / "space", record(tmp_path / "cos" / "morning-run.json")
    work(space, "Repair box-inbox")
    stand = Stand()
    rec = go([space], stand, m)
    assert stand.calls == []
    assert rec["stopped"].startswith("the morning briefing is running")
    assert state_of(space)["holder"] is None


def state_of(space):
    (t,) = L.state_of(space)[0].values()
    return t


def test_a_finished_morning_run_holds_nothing(tmp_path):
    space = tmp_path / "space"
    now = datetime.now(timezone.utc)
    m = record(tmp_path / "morning-run.json", started=now - timedelta(minutes=40), finished=now - timedelta(minutes=5))
    work(space, "Repair box-inbox")
    stand = Stand()
    go([space], stand, m)
    assert stand.calls == [("Repair box-inbox", False)]


def test_no_record_holds_nothing(tmp_path):
    space = tmp_path / "space"
    work(space, "Repair box-inbox")
    stand = Stand()
    go([space], stand, tmp_path / "nowhere" / "morning-run.json")
    assert stand.calls == [("Repair box-inbox", False)]


def test_a_morning_run_killed_with_its_container_holds_nothing(tmp_path):
    """The out-of-memory kill left a record with no finish. A restarted container reuses small process ids,
    so a live pid alone proves nothing: the recorded process start must still match."""
    space = tmp_path / "space"
    m = record(tmp_path / "morning-run.json", proc_start="Mon Dec 14 06:15:00 2026")
    work(space, "Repair box-inbox")
    stand = Stand()
    go([space], stand, m)
    assert stand.calls == [("Repair box-inbox", False)]


def test_a_dead_morning_process_holds_nothing(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    m = record(tmp_path / "morning-run.json", pid=p.pid, proc_start=None)
    assert R.morning_busy(m) == ""


def test_a_morning_record_older_than_the_bound_holds_nothing(tmp_path):
    """However alive it looks, a morning run older than its bound does not hold the runner off for the day."""
    m = record(tmp_path / "morning-run.json",
               started=datetime.now(timezone.utc) - timedelta(hours=R.MORNING_MAX_HOURS, minutes=1))
    assert R.morning_busy(m) == ""


def test_an_unreadable_record_holds_nothing(tmp_path):
    m = tmp_path / "morning-run.json"
    m.write_text("{not json")
    assert R.morning_busy(m) == ""


def test_the_morning_starting_during_a_run_stops_it_before_the_next_task(tmp_path):
    space, m = tmp_path / "space", tmp_path / "cos" / "morning-run.json"
    work(space, "First")
    work(space, "Second")
    stand = Stand(during=lambda task: record(m))
    rec = go([space], stand, m)
    assert [t for t, _ in stand.calls] == ["First"]
    assert rec["stopped"].startswith("the morning briefing is running")


def test_a_run_held_off_by_the_morning_leaves_no_record(tmp_path):
    """Like the owner's pause: a pass that did nothing is not committed every 15 minutes."""
    space, m = tmp_path / "space", record(tmp_path / "cos" / "morning-run.json")
    work(space, "Repair box-inbox")
    go([space], Stand(), m)
    assert runs(space) == []


def _default(name):
    import inspect
    return inspect.signature(R.morning_busy).parameters[name].default   # the module paths, before any test patch


def test_the_real_runner_reads_the_morning_record_in_the_chief_of_staffs_folder():
    assert _default("path") == Path.home() / ".datacore" / "cos" / "morning-run.json"


# What the agent leaves running ---------------------------------------------------------------------------------

linux = pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc (the pods are Linux)")


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie is dead for this purpose: it holds no memory
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


@linux
def test_what_the_agent_left_running_is_stopped_when_the_task_ends(tmp_path):
    """Hermes starts each terminal command in its own session; on 16 December two of them outlived their
    30-second timeout and grew to 2.5 GB. The task's mark reaches them through the environment."""
    space, left = tmp_path / "space", []
    work(space, "Repair box-inbox")

    def start_and_leave(task):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        left.append(p)

    go([space], Stand(during=start_and_leave), tmp_path / "none.json")
    (p,) = left
    for _ in range(50):
        if p.poll() is not None:
            break
        time.sleep(0.1)
    assert p.poll() is not None, "the process the agent left running is still alive"


@linux
def test_a_process_started_outside_the_task_is_never_stopped(tmp_path):
    space = tmp_path / "space"
    work(space, "Repair box-inbox")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        go([space], Stand(), tmp_path / "none.json")
        time.sleep(0.3)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_the_mark_is_gone_from_the_runners_environment_after_the_task(tmp_path):
    space, seen = tmp_path / "space", []
    work(space, "Repair box-inbox")
    go([space], Stand(during=lambda task: seen.append(os.environ.get(R.TASK_MARK))), tmp_path / "none.json")
    assert seen and seen[0]
    assert R.TASK_MARK not in os.environ


@linux
def test_only_processes_carrying_this_tasks_mark_are_stopped(tmp_path):
    """Another task's mark (a second runner on the machine) is not this task's."""
    env = {**os.environ, R.TASK_MARK: "run-other/task-other"}
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env, start_new_session=True)
    try:
        assert R.stop_left_running("run-mine/task-mine") == []
        assert other.poll() is None
        assert R.stop_left_running("run-other/task-other") == [other.pid]
        other.wait(timeout=5)
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()


# Review of 16 December ------------------------------------------------------------------------------------------

def test_a_held_morning_lock_holds_the_runner_without_any_record(tmp_path):
    """The morning run holds a lock for its whole life; the kernel lets go of it when the run dies (crash, memory
    kill), so no process ids, `ps` output, time zone or locale are compared (review finding 3)."""
    import fcntl
    lock = tmp_path / "morning-run.lock"
    with lock.open("w") as h:
        fcntl.flock(h, fcntl.LOCK_EX)
        assert R.morning_busy(tmp_path / "none.json", lock=lock).startswith(R.MORNING_BUSY)
    assert R.morning_busy(tmp_path / "none.json", lock=lock) == ""


def test_an_idle_morning_lock_file_holds_nothing(tmp_path):
    lock = tmp_path / "morning-run.lock"
    lock.write_text("")
    assert R.morning_busy(tmp_path / "none.json", lock=lock) == ""


def test_the_real_runner_probes_the_chief_of_staffs_morning_lock():
    assert _default("lock") == Path.home() / ".datacore" / "cos" / "morning-run.lock"


def test_the_hermes_executor_hands_the_mark_to_its_agent(monkeypatch):
    """The mark reaches Hermes's commands only through the environment the executor builds (review finding 2)."""
    import types
    from executors.hermes import HermesExecutor
    monkeypatch.setitem(sys.modules, "tool_policy", types.SimpleNamespace(principal_for=lambda actor: actor))
    ex = HermesExecutor()
    ex._actor, ex._item, ex._space = "winston", None, None
    with R.marked("run-x/task-y"):
        env = ex._execution_env()
    assert env.get(R.TASK_MARK) == "run-x/task-y"


@linux
def test_what_was_left_running_is_asked_to_stop_before_it_is_killed(tmp_path):
    """git removes its lock files on SIGTERM, never on SIGKILL: a killed commit would leave index.lock behind and
    the space would sit out every sync after (review finding 1)."""
    said = tmp_path / "terminated"
    code = ("import signal, sys, time, pathlib\n"
            f"signal.signal(signal.SIGTERM, lambda *a: (pathlib.Path({str(said)!r}).write_text('bye'), sys.exit(0)))\n"
            "time.sleep(60)\n")
    env = {**os.environ, R.TASK_MARK: "run-t/task-t"}
    p = subprocess.Popen([sys.executable, "-c", code], env=env, start_new_session=True)
    time.sleep(0.5)
    assert R.stop_left_running("run-t/task-t") == [p.pid]
    p.wait(timeout=10)
    assert said.read_text() == "bye"


@linux
def test_a_process_that_ignores_the_request_is_killed(tmp_path):
    code = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
    env = {**os.environ, R.TASK_MARK: "run-s/task-s"}
    p = subprocess.Popen([sys.executable, "-c", code], env=env, start_new_session=True)
    time.sleep(0.5)
    assert R.stop_left_running("run-s/task-s", grace=0.5) == [p.pid]
    assert p.wait(timeout=10) == -9


def test_a_morning_run_holding_its_lock_too_long_is_a_red_stop(tmp_path):
    """A hung morning run must not hold the runner off for days behind a green contract (review, round 2)."""
    import fcntl
    lock, m = tmp_path / "morning-run.lock", tmp_path / "morning-run.json"
    record(m, started=datetime.now(timezone.utc) - timedelta(hours=R.MORNING_MAX_HOURS, minutes=60))
    with lock.open("w") as h:
        fcntl.flock(h, fcntl.LOCK_EX)
        why = R.morning_busy(m, lock=lock)
    assert why.startswith(R.MORNING_HUNG) and not why.startswith(R.MORNING_BUSY)
    assert why.startswith(R.FAILED_STOPS)


def test_a_held_lock_with_a_fresh_record_is_the_green_wait(tmp_path):
    import fcntl
    lock, m = tmp_path / "morning-run.lock", record(tmp_path / "morning-run.json")
    with lock.open("w") as h:
        fcntl.flock(h, fcntl.LOCK_EX)
        assert R.morning_busy(m, lock=lock).startswith(R.MORNING_BUSY)
