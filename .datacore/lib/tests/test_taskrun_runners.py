"""Runners for the other agents (owner, 13 December 2026, memory note ENG-2026-12-13-016).

Tris and Winston run their tasks through Hermes, Data through OpenClaw, each on its own pod, through the same
taskrun door as the overnight agent's Claude Code runs: approval, the cap-table refusal, the commit guard, the
owner's pause (global and per agent), the run lock, the usage-limit stop, and the same ledger record.
Written before the code.
"""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import claim_backoff
import taskledger as L
import taskrun as R
import taskrun_agent as T

OWNER = "gregor@mac"
TODAY = "2026-12-13"
TRIS = "tris@tris"


def work(space, title, writer=OWNER, assignee="tris", tags=("AI",), check="true", **fields):
    return L.Ledger(space, writer).add(title, state=fields.pop("state", "NEXT"), tags=list(tags),
                                        assignee=assignee, check=check, **fields)


class Stand:
    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, task, plan_only, timeout):
        self.calls.append((task["title"], plan_only))
        return self.answers.get(task["title"], ("finished", "ok"))


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    """The usage-limit block lives in the state folder: a scratch one per test."""
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))


def go(spaces, execute, writer=TRIS, **kw):
    kw.setdefault("today", TODAY)
    kw.setdefault("people", lambda actor: actor == "gregor")
    kw.setdefault("sync", lambda space: True)
    kw.setdefault("guard", lambda space: None)
    kw.setdefault("escaped", lambda space, token: [])
    kw.setdefault("paused", lambda agent: "")
    kw.setdefault("overnight", False)
    return R.run([Path(s) for s in spaces], writer, execute, **kw)


def state(space):
    return L.state_of(space)[0]


def run_records(space):
    out = []
    for path in sorted((Path(space) / "log").glob("*/*.jsonl")):
        out += [json.loads(x) for x in path.read_text().splitlines()]
    return [r for r in out if r["type"] == "run"]


# No agent runs another agent's tasks ---------------------------------------------------------------------------

def test_another_agent_never_takes_the_old_runners_tasks(tmp_path):
    """The old overnight runner's name ("nightshift") stands for the overnight agent only. On 13 December the
    query gave a task assigned to "nightshift" to Tris, Data and Winston alike."""
    old = work(tmp_path, "Assigned to the old runner", assignee="nightshift")
    unassigned_old = work(tmp_path, "The old runner's, unassigned", assignee=None, runner="nightshift")
    mine = work(tmp_path, "Tris's own")
    work(tmp_path, "Data's", assignee="data")
    picked = {t["id"] for t in R.query(state(tmp_path), "tris", TODAY, overnight=False)}
    assert picked == {mine}
    stand = Stand()
    go([tmp_path], stand)
    assert [c[0] for c in stand.calls] == ["Tris's own"]
    assert state(tmp_path)[old]["state"] == "NEXT" and state(tmp_path)[unassigned_old]["state"] == "NEXT"


def test_the_overnight_agent_keeps_the_old_runners_tasks(tmp_path):
    old = work(tmp_path, "Assigned to the old runner", assignee="nightshift")
    assert {t["id"] for t in R.query(state(tmp_path), "miles", TODAY)} == {old}  # the default: unchanged


ADOPTABLE = {"properties": {"SURFACE": "2-datacore/0-inbox", "DONE_WHEN": "a report exists"}}


def test_only_the_overnight_agent_takes_on_unassigned_work(tmp_path):
    """The tag is enough (owner, 17 November) for the overnight agent; another agent's runner adopts nothing."""
    free_work = work(tmp_path, "Owner tagged it", assignee=None, check=None, **ADOPTABLE)
    stand = Stand()
    rec = go([tmp_path], stand)
    assert rec["adopted"] == [] and stand.calls == []
    assert not state(tmp_path)[free_work].get("assignee")


# The same door: approval, refusal, record ----------------------------------------------------------------------

def test_an_agents_approved_task_runs_and_is_recorded_as_a_claude_code_run_is(tmp_path):
    done = work(tmp_path, "Research the market")
    plan = work(tmp_path, "Machine idea for Tris", writer="winston-cadence@box")
    refused = work(tmp_path, "Draft the cap table for the next round")
    stand = Stand()
    rec = go([tmp_path], stand)
    s = state(tmp_path)
    assert s[done]["state"] == "REVIEW" and s[done]["holder"] is None
    assert s[plan]["state"] == "WAITING" and ("Machine idea for Tris", True) in stand.calls
    assert refused in rec["refused"] and all("cap table" not in c[0] for c in stand.calls)
    [record] = run_records(tmp_path)
    assert {t["task"]: t["outcome"] for t in record["data"]["tasks"]} == {done: "review", plan: "plan"}
    assert (tmp_path / "log" / TRIS).is_dir()  # the agent's own log, under its own writer name


# The owner's pause ---------------------------------------------------------------------------------------------

def test_a_paused_agent_starts_nothing(tmp_path):
    work(tmp_path, "Research the market")
    stand = Stand()
    asked = []
    rec = go([tmp_path], stand, paused=lambda agent: asked.append(agent) or "paused by the owner until resumed")
    assert stand.calls == [] and rec["stopped"].startswith("paused by the owner")
    assert asked and asked[0] == "tris"


def test_a_pause_set_during_a_run_stops_it_before_the_next_task(tmp_path):
    work(tmp_path, "First", priority="A")
    work(tmp_path, "Second", priority="B")
    answers = iter(["", "", "paused by the owner until resumed"])
    stand = Stand()
    rec = go([tmp_path], stand, paused=lambda agent: next(answers, "paused by the owner until resumed"))
    assert [c[0] for c in stand.calls] == ["First"]
    assert rec["stopped"].startswith("paused by the owner")
    assert state(tmp_path)[[t for t in state(tmp_path) if state(tmp_path)[t]["title"] == "Second"][0]]["state"] == "NEXT"


def _controls(tmp_path, policy=None, control=None):
    cos = tmp_path / "cos"
    cos.mkdir(exist_ok=True)
    if policy is not None:
        (cos / "policies.yaml").write_text(policy)
    if control is not None:
        (cos / "agent-control.json").write_text(control)
    return cos / "policies.yaml"


def test_the_pause_reads_the_agents_own_switch_under_any_of_its_names(tmp_path):
    """The app's pause button writes a slug ("mr-data" for Data); the roster gives the agent's other names."""
    p = _controls(tmp_path, control=json.dumps({"mr-data": {"paused": True}, "tris": {"paused": False}}))
    assert R.pause_reason("data", p, names=["data", "mr-data"]).startswith("paused by the owner")
    assert R.pause_reason("tris", p, names=["tris"]) == ""
    assert R.pause_reason("winston", p, names=["winston"]) == ""


def test_the_owners_snooze_pauses_every_agent(tmp_path):
    p = _controls(tmp_path, policy="snoozed_until: '2999-01-01T00:00:00+00:00'\n")
    for agent in ("tris", "data", "winston"):
        assert R.pause_reason(agent, p, names=[agent]).startswith("paused by the owner")


def test_a_pause_control_that_cannot_be_read_refuses_to_start(tmp_path):
    p = _controls(tmp_path, control="{not json")
    assert R.pause_reason("tris", p, names=["tris"]).startswith("the pause control cannot be read")
    (tmp_path / "space").mkdir()
    work(tmp_path / "space", "Research the market")
    stand = Stand()
    rec = go([tmp_path / "space"], stand, paused=lambda agent: R.pause_reason(agent, p, names=[agent]))
    assert stand.calls == [] and rec["stopped"].startswith("the pause control cannot be read")


def test_no_pause_files_means_not_paused(tmp_path):
    assert R.pause_reason("tris", tmp_path / "nothing" / "policies.yaml", names=["tris"]) == ""


def test_the_slugs_come_from_the_roster_names_and_display():
    roster = {"data": {"kind": "agent", "display": "Mr Data", "writes_as": ["data"]},
              "miles": {"kind": "agent", "display": "Miles", "writes_as": ["miles", "nightshift"]}}
    assert set(R.agent_names("data", roster)) == {"data", "mr-data"}
    assert set(R.agent_names("nightshift", roster)) == {"nightshift", "miles"}
    assert R.agent_names("stranger", roster) == ["stranger"]


# The usage-limit stop ------------------------------------------------------------------------------------------

def test_a_usage_or_credit_limit_stops_the_run_and_the_agent_waits(tmp_path):
    """A login or usage limit is reported, then the agent waits (house rules): the next runs start nothing until
    the quiet interval is over, then one task probes."""
    work(tmp_path, "First", priority="A")
    work(tmp_path, "Second", priority="B")
    stand = Stand({"First": ("limit", "Error code: 402 - requires more credits")})
    rec = go([tmp_path], stand)
    assert rec["stopped"] == "usage limit" and [c[0] for c in stand.calls] == ["First"]
    assert claim_backoff.status("tris")[0]
    again = Stand()
    rec2 = go([tmp_path], again)
    assert again.calls == [] and "usage limit" in rec2["stopped"]


def test_a_finished_task_clears_the_wait(tmp_path):
    claim_backoff.record_failure("tris", "usage limit", now=__import__("datetime").datetime(2000, 1, 1,
                                 tzinfo=__import__("datetime").timezone.utc))
    work(tmp_path, "First", priority="A")
    work(tmp_path, "Second", priority="B")
    stand = Stand()
    go([tmp_path], stand)
    assert len(stand.calls) == 1  # probing: one task, not a batch
    assert not claim_backoff.probing("tris")


def test_a_credit_or_login_failure_from_any_executor_is_a_limit():
    fake = SimpleNamespace(calls=[], run=lambda prompt, **kw: SimpleNamespace(
        text="", error="hermes exited 1: Error code: 402 - This request requires more credits", cost_cents=0,
        model=None))
    task = {"id": "t1", "title": "x", "state": "TODO", "properties": {}, "space": "/data/1-datacore"}
    assert T.live(fake, "/data", "1-datacore/0-inbox", [].append)(task, False, 60)[0] == "limit"


# Two checkouts of one repository -------------------------------------------------------------------------------

def _repo(path, url):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)
    return path


def test_a_second_checkout_of_the_same_repository_sits_out(tmp_path):
    """Tris's pod holds the firm's space twice (3-firm and 4-firm): one task must not run once per checkout."""
    a = _repo(tmp_path / "3-firm", "https://github.com/example/firm-space.git")
    b = _repo(tmp_path / "4-firm", "https://token@github.com/example/firm-space")
    work(a, "Research the market")
    work(b, "Research the market")
    stand = Stand()
    rec = go([a, b], stand)
    assert len(stand.calls) == 1
    assert str(b) in rec["sat_out"] and "same repository" in rec["why_sat_out"][str(b)]
    assert not (b / "log").exists()  # untouched: the same writer's log in two checkouts would diverge


# The executors and the command line ----------------------------------------------------------------------------

def test_the_agent_executor_works_under_the_agents_name_with_the_commit_guard(monkeypatch):
    """The executor's own guard runs a task only for the actor holding its claim: the runner passes the agent's
    name and the space. NIGHTSHIFT_RUN=1 is set while the agent works, whatever the executor."""
    seen = {}

    def run(prompt, **kw):
        import os
        seen.update(kw, guard=os.environ.get("NIGHTSHIFT_RUN"))
        return SimpleNamespace(text="wrote it", error=None, cost_cents=1, model=None)

    fake = SimpleNamespace(run=run)
    task = {"id": "t1", "title": "x", "state": "TODO", "properties": {}, "space": "/data/1-datacore"}
    T.live(fake, "/data", None, [].append, delivered=lambda text: True, actor="tris")(task, False, 60)
    assert seen["actor"] == "tris" and seen["space"] == "/data/1-datacore" and seen["item"] == "t1"
    assert seen["guard"] == "1"


@pytest.mark.parametrize("name", ["hermes", "openclaw", "openclaw-gateway"])
def test_the_other_agents_executors_are_offered_and_never_run_the_overnight_agents_work(name, tmp_path,
                                                                                       monkeypatch):
    assert name in R.EXECUTORS
    got = {}
    monkeypatch.setattr(R, "run", lambda spaces, writer, execute, **kw: got.update(kw, writer=writer) or
                        {"stopped": None})
    monkeypatch.setattr(R, "agent_executor", lambda n, writer: ("executor", n, writer))
    space = tmp_path / "s"
    space.mkdir()
    assert R.main(["run", "--writer", TRIS, "--space", str(space), "--executor", name, "--offline"]) == 0
    assert got["overnight"] is False and got["writer"] == TRIS


def test_the_overnight_agents_executor_keeps_its_work(tmp_path, monkeypatch):
    got = {}
    monkeypatch.setattr(R, "run", lambda spaces, writer, execute, **kw: got.update(kw) or {"stopped": None})
    space = tmp_path / "s"
    space.mkdir()
    R.main(["run", "--writer", "nightshift@dayshift", "--space", str(space), "--executor", "standin", "--offline"])
    assert got["overnight"] is True


def test_all_in_takes_every_space_on_the_task_ledger(tmp_path, monkeypatch):
    for name, marker in (("1-datacore", "taskledger"), ("2-plur", "taskledger"), ("0-personal", None),
                         ("notes", "taskledger")):
        (tmp_path / name / ".datacore").mkdir(parents=True)
        if marker:
            (tmp_path / name / ".datacore" / "ledger-phase").write_text(marker)
    got = {}
    monkeypatch.setattr(R, "run", lambda spaces, writer, execute, **kw: got.update(spaces=spaces) or
                        {"stopped": None})
    R.main(["run", "--writer", TRIS, "--all-in", str(tmp_path), "--executor", "standin", "--offline"])
    assert [Path(s).name for s in got["spaces"]] == ["1-datacore", "2-plur"]
