"""Winston catches delegation gaps (owner, 2026-11-03).

A delegated task whose agent never runs leaves no failure and no record: if
Data's machine is down, nothing is attempted, so nothing fails. And nothing made
Winston read results. This check reads every task-ledger space and names:

- a task assigned to an AGENT, not picked up 2 h after its start time;
- a task claimed and not finished for 24 h;
- a task held for a person after its check failed;
- an AI task assigned to nobody.

Tasks assigned to a person (kind: human) are the owner's list, not a gap.
It alerts once per gap and once more when the gap clears, and it never writes
to the ledger. Ported to the task ledger (DIP-0034) when the old ledger was
deleted on 6 December 2026: every state here is a real ledger in a tmp space.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))

import delegation_watch as dw  # noqa: E402
import taskledger  # noqa: E402

H = 3600 * 1000
NOW = 1_800_000_000_000
OWNER, AGENT, CHECKER = "gregor@mac", "miles@dayshift", "winston@box"


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


class Space:
    """A space whose task ledger is written with chosen times; `tasks()` reads it as the watcher does."""

    def __init__(self, path):
        self.path = path
        (path / ".datacore").mkdir(parents=True, exist_ok=True)
        (path / taskledger.MARKER).write_text("taskledger\n")

    def write(self, writer, at_ms, kind, task, data=None):
        return taskledger.Ledger(self.path, writer, clock=lambda: iso(at_ms)).append(kind, task, data or {})

    def task(self, iid, status="created", assignee="miles", created=NOW - 3 * H, claimed=None, scheduled=None,
             waiting_for=None, runner=None, tags=("AI",), worker=AGENT, by=OWNER, **fields):
        data = {"title": f"task {iid}", "state": "NEXT", "tags": list(tags), **fields}
        if assignee:
            data["assignee"] = assignee
        if runner:
            data["runner"] = runner
        if scheduled:
            data["scheduled"] = scheduled
        self.write(by, created, "create", iid, data)
        if claimed or status in ("claimed", "completed", "verified"):
            self.write(worker, claimed or created + H, "claim", iid)
        if status in ("completed", "verified"):
            self.write(worker, (claimed or created + H) + 1, "set", iid, {"state": "REVIEW"})
            self.write(worker, (claimed or created + H) + 2, "release", iid)
        if status == "verified":
            self.write(CHECKER, (claimed or created + H) + 3, "set", iid, {"state": "DONE"})
        if status == "waiting":
            self.write(by, created + 1, "set", iid, {"state": "WAITING", "waiting_for": waiting_for})
        if status == "cancelled":
            self.write(by, created + 1, "set", iid, {"state": "CANCELLED"})
        return self

    def tasks(self):
        return dw.LedgerTasks(self.path)


@pytest.fixture
def space(tmp_path):
    return Space(tmp_path / "2-datacore")


def kinds(space, **kw):
    found = dw.gaps_in("2-datacore", space.tasks(), now_ms=NOW, **kw)
    return {(f["id"], f["kind"]) for f in found}


KIND = {"miles": "agent", "data": "agent", "gregor": "human"}


def _kind(name):
    return KIND.get(name)


def test_an_agent_task_past_its_start_and_not_picked_up_is_named(space):
    assert kinds(space.task("a"), kind_of=_kind) == {("a", "not_picked_up")}


def test_within_the_grace_or_before_its_start_time_it_is_not(space):
    future = iso(NOW + 2 * H)[:16]
    space.task("a", created=NOW - H // 2).task("b", scheduled=future)
    assert kinds(space, kind_of=_kind) == set()


def test_the_start_time_counts_from_scheduled_not_creation(space):
    space.task("a", created=NOW - 100 * H, scheduled=iso(NOW - 3 * H)[:16])
    assert kinds(space, kind_of=_kind) == {("a", "not_picked_up")}


def test_a_task_for_a_person_or_the_unassigned_backlog_is_not_a_gap(space):
    space.task("a", assignee="gregor").task("b", assignee=None, tags=())
    assert kinds(space, kind_of=_kind) == set()


def test_claimed_for_a_day_unfinished_is_stuck(space):
    space.task("a", claimed=NOW - 25 * H, created=NOW - 26 * H).task("b", claimed=NOW - 2 * H)
    assert kinds(space, kind_of=_kind) == {("a", "stuck")}


def test_held_for_a_person_after_its_check_failed_is_named_with_its_reason(space):
    space.task("a", status="waiting", waiting_for="a person: the check failed 3 times; last: boom")
    space.task("b", status="waiting", waiting_for="approval: a person sets APPROVED_BY")
    found = dw.gaps_in("2-datacore", space.tasks(), now_ms=NOW, kind_of=_kind)
    assert [(f["id"], f["kind"]) for f in found] == [("a", "gave_up")]
    assert "boom" in found[0]["detail"]


def test_an_ai_task_assigned_to_nobody_is_named(space):
    assert kinds(space.task("a", assignee=None), kind_of=_kind) == {("a", "no_assignee")}


def test_a_runner_task_counts_as_delegated_to_an_agent(space):
    assert kinds(space.task("a", assignee=None, runner="nightshift"), kind_of=_kind) == {("a", "not_picked_up")}


def test_finished_or_cancelled_tasks_are_never_gaps(space):
    space.task("a", status="completed").task("b", status="verified").task("c", status="cancelled")
    assert kinds(space, kind_of=_kind) == set()


def _cycle(tmp_path, found, sent):
    return dw.alert(found, state_path=tmp_path / "s.json", send=lambda t: sent.append(t) or True)


def test_one_alert_per_gap_then_one_clear(tmp_path):
    g = [{"space": "2-datacore", "id": "a", "kind": "stuck", "title": "task a", "assignee": "miles",
          "since_ms": NOW - 25 * H, "detail": "claimed 25 h ago"}]
    sent = []
    r1 = _cycle(tmp_path, g, sent)
    assert r1["alerted"] == ["2-datacore/a"] and len(sent) == 1 and "task a" in sent[0]
    _cycle(tmp_path, g, sent)
    assert len(sent) == 1, "a gap already reported is not sent again"
    r3 = _cycle(tmp_path, [], sent)
    assert r3["cleared"] == ["2-datacore/a"] and len(sent) == 2


def test_an_unsent_alert_is_tried_again(tmp_path):
    g = [{"space": "s", "id": "a", "kind": "stuck", "title": "t", "assignee": "miles",
          "since_ms": 0, "detail": "d"}]
    r = dw.alert(g, state_path=tmp_path / "s.json", send=lambda t: False)
    assert r["unsent"] and not json.loads((tmp_path / "s.json").read_text()).get("open")
    sent = []
    _cycle(tmp_path, g, sent)
    assert len(sent) == 1


def test_many_gaps_go_in_one_message(tmp_path):
    g = [{"space": "s", "id": f"a{n}", "kind": "stuck", "title": f"t{n}", "assignee": "miles",
          "since_ms": 0, "detail": "d"} for n in range(40)]
    sent = []
    _cycle(tmp_path, g, sent)
    assert len(sent) == 1 and "40" in sent[0] and len(sent[0]) < 3500


def test_the_check_writes_no_ledger_line(tmp_path):
    root = tmp_path / "Data"
    Space(root / "2-datacore").task("t1", assignee="miles", created=NOW - 3 * H)
    (root / "3-old" / ".datacore" / "events").mkdir(parents=True)  # not on the task ledger: not read
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    found, errors = dw.scan(root, now_ms=NOW, kind_of=_kind)
    assert errors == {} and [(f["space"], f["id"], f["kind"]) for f in found] == [("2-datacore", "t1", "not_picked_up")]
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_a_space_whose_ledger_cannot_be_read_is_named(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    Space(root / "2-datacore").task("t1")

    def broken(_space):
        raise OSError("gone")
    monkeypatch.setattr(taskledger, "load", broken)
    folded, errors = dw.states(root)
    assert folded == {} and "gone" in errors["2-datacore"]


# ── Winston's read tool: who has what, across spaces (Winston path step 3, 2026-11-05) ──

def test_who_has_what_groups_open_work_by_assignee_and_status(tmp_path):
    """Winston must see who has what without the owner asking. Same read as the gap check: closed work is not
    listed; the owner's own list is listed under the owner, because Winston follows that up too."""
    a = Space(tmp_path / "2-datacore").task("a1").task("a2", claimed=NOW - H).task("a3", status="completed")
    b = Space(tmp_path / "8-firm").task("b1", assignee="data").task("b2", assignee=None).task("b3", assignee="gregor")
    rows = dw.who_has_what({"2-datacore": a.tasks(), "8-firm": b.tasks()}, now_ms=NOW)
    got = {(r["assignee"], r["status"], r["space"], r["id"]) for r in rows}
    assert got == {("miles", "created", "2-datacore", "a1"), ("miles", "claimed", "2-datacore", "a2"),
                   ("data", "created", "8-firm", "b1"), ("(nobody)", "created", "8-firm", "b2"),
                   ("gregor", "created", "8-firm", "b3")}
    a2 = next(r for r in rows if r["id"] == "a2")
    assert a2["age"] == "1 h" and a2["title"] == "task a2"


def test_who_has_what_text_is_one_block_per_assignee(space):
    space.task("a1").task("a2", claimed=NOW - H)
    text = dw.who_text(dw.who_has_what({"2-datacore": space.tasks()}, now_ms=NOW), {})
    assert text.splitlines()[0].startswith("miles: 2 open (1 claimed, 1 waiting)")
    assert "2-datacore" in text and "task a1" in text


def test_who_has_what_names_a_space_it_could_not_read():
    text = dw.who_text([], {"5-plur": "OSError: gone"})
    assert "5-plur" in text and "could not be read" in text


def test_who_has_what_says_when_work_is_not_due_yet(space):
    space.task("f1", scheduled="2027-06-01T08:00")
    rows = dw.who_has_what({"8-firm": space.tasks()}, now_ms=NOW)
    assert rows[0]["age"].startswith("due in ")


# ── Filing only where the agent listens (Winston path step 4, 2026-11-05) ──
# AGT-12's evidence: a delegated post was filed in a space the agent's dispatcher
# never reads, and waited forever. Winston's filing path now refuses that at the
# moment of filing and names where the agent does listen.

LISTENS = {"data": {"kind": "agent", "listens_in": ["datacore-space", "plur-space"]},
           "miles": {"kind": "agent", "listens_in": ["datacore-space"]},
           "gregor": {"kind": "human"}}


def _entry(name):
    return LISTENS.get({"nightshift": "miles"}.get(name, name))


def test_a_delegation_where_the_agent_does_not_listen_is_refused_with_where_it_does():
    why = dw.listening_problem(Path("/x/8-firm"), {"id": "p1", "assignee": "data"},
                               repo_of=lambda p: "the-firm-space", entry_of=_entry)
    assert why and "data" in why and "the-firm-space" in why
    assert "datacore-space" in why and "plur-space" in why


def test_a_delegation_where_the_agent_listens_passes():
    assert dw.listening_problem(Path("/x/2-datacore"), {"id": "p1", "assignee": "miles"},
                                repo_of=lambda p: "datacore-space", entry_of=_entry) is None
    # a runner name resolves to its principal
    assert dw.listening_problem(Path("/x/2-datacore"), {"id": "p1", "runner": "nightshift"},
                                repo_of=lambda p: "datacore-space", entry_of=_entry) is None


def test_the_owners_items_org_mirrors_and_unknown_spaces_are_not_refused():
    firm = lambda p: "the-firm-space"  # noqa: E731
    assert dw.listening_problem(Path("/x"), {"assignee": "gregor"}, repo_of=firm, entry_of=_entry) is None
    assert dw.listening_problem(Path("/x"), {"assignee": "data", "org": {"h": 1}},
                                repo_of=firm, entry_of=_entry) is None
    assert dw.listening_problem(Path("/x"), {"assignee": "data"},
                                repo_of=lambda p: None, entry_of=_entry) is None


def test_the_registry_template_documents_where_an_agent_listens():
    """principals.yaml is a private per-host overlay; the tracked template carries the field."""
    import yaml
    reg = yaml.safe_load((LIB.parent / "registry" / "principals.yaml.example").read_text())["principals"]
    assert any(e.get("listens_in") for e in reg.values() if e.get("kind") == "agent")


# ── Follow-through on the owner's requests (Winston path step 5, 2026-11-05) ──
# "...and tells the owner the result or why not, without being asked." An owner
# request is a task Winston filed with `asked_by`. Each one that ends is
# reported once: done and checked, done but not yet checked, or not done and why.

def req(space, iid, status, waiting_for=None, assignee="data", **kw):
    return space.task(iid, status=status, assignee=assignee, waiting_for=waiting_for, asked_by="gregor", **kw)


def test_each_finished_owner_request_is_reported_once_with_its_result(space, tmp_path):
    req(space, "r1", "verified")
    req(space, "r2", "completed")
    req(space, "r3", "waiting", waiting_for="a person: the check failed 3 times: HTTP 402 from openrouter.ai")
    req(space, "r4", "claimed")
    space.task("x1", status="verified")
    folded = {"2-datacore": space.tasks()}
    sent = []
    st = tmp_path / "s.json"
    out = dw.report_requests(folded, state_path=st, send=lambda t: sent.append(t) or True)
    assert sorted(out["reported"]) == ["2-datacore/r1", "2-datacore/r2", "2-datacore/r3", "2-datacore/r4"]
    text = "\n".join(sent)
    assert "task r1" in text and "checked" in text
    assert "task r2" in text and "not yet checked" in text
    assert "task r3" in text and "402" in text
    assert "task r4" in text and "has it" in text               # claimed: the owner hears who has it
    assert "task x1" not in text                                # not an owner request
    sent.clear()
    assert dw.report_requests(folded, state_path=st, send=lambda t: sent.append(t) or True)["reported"] == []
    assert sent == []                                           # once, never again


def test_a_completed_request_is_reported_again_when_it_becomes_checked(space, tmp_path):
    st = tmp_path / "s.json"
    sent = []
    req(space, "r", "completed")
    dw.report_requests({"s": space.tasks()}, state_path=st, send=lambda t: sent.append(t) or True)
    space.write(CHECKER, NOW, "set", "r", {"state": "DONE"})
    dw.report_requests({"s": space.tasks()}, state_path=st, send=lambda t: sent.append(t) or True)
    assert len(sent) == 2 and "checked by Winston" in sent[1]


def test_an_unsent_report_is_tried_again_next_time(space, tmp_path):
    st = tmp_path / "s.json"
    folded = {"s": req(space, "r", "verified").tasks()}
    assert dw.report_requests(folded, state_path=st, send=lambda t: False)["unsent"] == ["s/r"]
    assert dw.report_requests(folded, state_path=st, send=lambda t: True)["reported"] == ["s/r"]


def test_the_briefing_line_counts_the_owners_open_requests(space):
    req(space, "a", "claimed")
    req(space, "b", "created")
    req(space, "c", "verified")
    line = dw.requests_line({"s": space.tasks()})
    assert line.startswith("Your requests: 2 open") and "1 finished" in line


def test_request_reports_go_to_the_owners_own_chat_not_the_alert_group(space, tmp_path, monkeypatch):
    """The owner asked Winston in their 1:1 chat; the answer goes back there. Gaps stay alerts (group); a report
    on the owner's own request is a reply (1:1, winston_send.py without --alert)."""
    calls = []

    class R:
        returncode = 0

    def run(cmd, **kw):
        calls.append((cmd, kw.get("input")))
        return R()
    monkeypatch.setattr(dw.subprocess, "run", run)
    import job_verify
    sender = tmp_path / "winston_send.py"
    sender.write_text("")
    monkeypatch.setattr(job_verify, "WINSTON_SEND", sender)
    folded = {"s": req(space, "r", "verified").tasks()}
    out = dw.report_requests(folded, state_path=tmp_path / "s.json")
    assert out["reported"] == ["s/r"], out
    (cmd, text), = calls
    assert any(str(c).endswith("winston_send.py") for c in cmd), cmd
    assert "--alert" not in cmd, cmd
    assert "task r" in text


def test_a_finished_request_says_who_did_it_who_checked_it_and_where_the_result_is(space, tmp_path, monkeypatch):
    """Owner, 2026-11-06: "It should tell who did it." Who worked it (the claim's writer, as its principal), who
    confirmed it DONE, and where to look."""
    import actor_identity
    monkeypatch.setattr(actor_identity, "principals", lambda path=None: {
        "miles": {"writes_as": ["miles", "nightshift"]}, "winston": {}, "data": {}})
    req(space, "d1", "verified", worker="nightshift@dayshift",
        check="test -s 1-tracks/research/note.md && grep -qi x 1-tracks/research/note.md")
    req(space, "c1", "verified", worker="nightshift@dayshift", runner="nightshift",
        spec={"properties": {"SURFACE": "datacore-one/datacore"}})
    req(space, "w1", "completed", worker="data@claw")
    sent = []
    dw.report_requests({"2-datacore": space.tasks()}, state_path=tmp_path / "s.json",
                       send=lambda t: sent.append(t) or True)
    text = sent[0]
    d1 = next(line for line in text.splitlines() if "task d1" in line)
    assert "Done by Miles" in d1 and "checked by Winston" in d1, d1
    assert "1-tracks/research/note.md" in d1, d1
    assert "[2-datacore d1]" in d1, d1                      # no writer name in the brackets
    c1 = next(line for line in text.splitlines() if "task c1" in line)
    assert "agent/c1" in c1 and "datacore-one/datacore" in c1, c1
    w1 = next(line for line in text.splitlines() if "task w1" in line)
    assert "Done by Data" in w1 and "not yet checked" in w1, w1


# ── An agent that paused itself (issue #296, owner 2026-11-06) ────────────────
# Tris paused at 17:21 after OpenRouter said "out of credit"; at 21:11 Winston filed the owner's request for her
# and said "Tris has it", and nothing told the owner she could not start. The pause is in the space's log: the
# agent's latest run record (taskrun) held a task for a login, credit or usage-limit failure, with no run after it
# that went on.

CREDIT = ("hermes: hermes exited 1: hermes_oneshot: incomplete provider result; "
          "Error code: 402 - {'error': {'message': 'This request would exceed your available credits'")


def run_record(writer, at, why=None, stopped=None):
    tasks = [{"task": "x", "outcome": "held", "why": why}] if why is not None else [{"task": "y", "outcome": "done"}]
    return {"type": "run", "writer": writer, "at": iso(at), "data": {"stopped": stopped, "tasks": tasks}}


def test_an_agent_whose_last_run_was_held_on_credit_is_paused_with_its_retry_time():
    p = dw.pauses_from([run_record("tris@hermes", NOW - 5 * H),
                        run_record("tris@hermes", NOW - 4 * H, f"outcome unknown: {CREDIT}"),
                        run_record("data@claw", NOW - 4 * H, "outcome unknown: check failed: wc -l says 2")])
    assert set(p) == {"tris"}                               # an ordinary failure is not a pause
    assert p["tris"]["since_ms"] == NOW - 4 * H
    assert p["tris"]["retry_ms"] == NOW - 4 * H + 6 * H     # claim_backoff probes after 6 h
    assert "credit" in p["tris"]["why"]


def test_a_usage_limit_is_a_pause_and_a_later_run_that_went_on_ends_it():
    limit = run_record("miles@dayshift", NOW - H, "usage limit: You've hit your weekly limit", stopped="usage limit")
    assert "usage limit" in dw.pauses_from([limit])["miles"]["why"]
    assert dw.pauses_from([run_record("tris@hermes", NOW - 4 * H, CREDIT), run_record("tris@hermes", NOW - H)]) == {}


def test_the_pause_counts_from_the_first_of_the_failures_in_a_row():
    p = dw.pauses_from([run_record("tris@hermes", NOW - 9 * H, CREDIT),
                        run_record("tris@claw", NOW - 3 * H, CREDIT)])["tris"]
    assert p["since_ms"] == NOW - 9 * H and p["retry_ms"] == NOW - 3 * H + 6 * H


def test_one_runs_records_in_other_spaces_and_an_idle_run_do_not_end_a_pause():
    """The runner writes one record per space; only the space of the held task carries it."""
    held = run_record("tris@hermes", NOW - 4 * H, CREDIT)
    held["data"]["run"] = "run-1"
    other_space = {**held, "at": iso(NOW - 4 * H + 1000), "data": {"run": "run-1", "stopped": None, "tasks": []}}
    idle = {**held, "at": iso(NOW - H), "data": {"run": "run-2", "stopped": None, "tasks": []}}
    assert set(dw.pauses_from([held, other_space, idle])) == {"tris"}


def test_pauses_are_read_from_each_task_ledger_spaces_log(tmp_path):
    root = tmp_path / "Data"
    Space(root / "2-datacore")
    taskledger.Log(root / "2-datacore", "tris@hermes", clock=lambda: iso(NOW - H)).write(
        "run", {"stopped": None, "tasks": [{"task": "x", "outcome": "held", "why": CREDIT}]})
    assert set(dw.pauses(root)) == {"tris"}


def test_who_has_what_leads_with_the_agent_that_cannot_take_work(space):
    rows = dw.who_has_what({"2-datacore": space.task("a", assignee="tris").tasks()}, now_ms=NOW)
    paused = {"tris": {"since_ms": NOW - 4 * H, "retry_ms": NOW + 2 * H, "why": "out of model credit"}}
    text = dw.who_text(rows, {}, pauses=paused)
    first = text.splitlines()[0]
    assert "Tris" in first and "cannot take work" in first and "out of model credit" in first
    assert "retries" in first
    assert "Tris" not in dw.who_text(rows, {}).splitlines()[0]      # no pause, no line


def test_the_owner_is_told_once_when_a_request_waits_on_a_paused_agent(space, tmp_path):
    folded = {"2-datacore": req(space, "r", "created", assignee="tris").tasks()}
    paused = {"tris": {"since_ms": NOW - 4 * H, "retry_ms": NOW + 2 * H, "why": "out of model credit"}}
    st, sent = tmp_path / "s.json", []
    out = dw.report_requests(folded, now_ms=NOW, state_path=st, pauses=paused,
                             send=lambda t: sent.append(t) or True)
    assert out["reported"] == ["2-datacore/r"]
    text = "\n".join(sent)
    assert "task r" in text and "Tris" in text and "cannot take work" in text and "out of model credit" in text
    sent.clear()
    dw.report_requests(folded, now_ms=NOW, state_path=st, pauses=paused, send=lambda t: sent.append(t) or True)
    assert not any("cannot take work" in t for t in sent)          # once


# ── Issue #298: a check must test what the result says (2026-11-07) ──────────

WEAK_1106 = ("test -s 1-tracks/research/2026-11-06-tris-data-task-logging-comparison.md && "
             "grep -qi tris 1-tracks/research/2026-11-06-tris-data-task-logging-comparison.md && "
             "grep -qi data 1-tracks/research/2026-11-06-tris-data-task-logging-comparison.md")
REQ = {"id": "r1", "assignee": "tris", "asked_by": "gregor", "route": "do",
       "title": "Write a short note comparing how Tris and Data each log their completed tasks"}


def test_the_check_from_2026_11_06_is_refused_and_told_how_to_fix_it():
    why = dw.check_problem({**REQ, "check": WEAK_1106})
    assert why and "tris" in why and "data" in why
    assert "grep -c" in why or "example" in why.lower()


def test_an_owner_request_without_a_check_is_refused():
    assert dw.check_problem(dict(REQ))


def test_two_specific_greps_pass():
    f = "1-tracks/research/2026-11-07-x.md"
    ok = f"test -s {f} && grep -qi 'item.complete' {f} && grep -qi 'journal' {f}"
    assert dw.check_problem({**REQ, "check": ok}) is None


def test_a_count_compared_with_a_number_is_a_content_assertion():
    f = "1-tracks/research/2026-11-07-x.md"
    ok = (f"test -s {f} && [ \"$(grep -c '^- ' {f})\" -ge 3 ] && grep -q 'ledger event' {f}")
    assert dw.check_problem({**REQ, "check": ok}) is None


def test_one_content_assertion_is_not_enough():
    f = "1-tracks/research/2026-11-07-x.md"
    assert dw.check_problem({**REQ, "check": f"test -s {f} && grep -q 'ledger event' {f}"})


def test_a_pull_request_search_counts_as_proof():
    ok = ("curl -fsS 'https://api.github.com/search/issues?q=repo:o/r+is:pr+is:open+fix-x+in:title' "
          "| grep -q '\"total_count\": [1-9]'")
    assert dw.check_problem({**REQ, "assignee": "nightshift", "check": ok}) is None


def test_items_not_asked_by_the_owner_are_left_alone():
    p = {k: v for k, v in REQ.items() if k != "asked_by"}
    assert dw.check_problem({**p, "check": WEAK_1106}) is None


# ── 2026-11-07 rerun: variants of title words, and HTML-escaped checks ───────

def test_variants_of_title_words_do_not_count_as_content():
    p = {"asked_by": "gregor", "assignee": "miles",
         "title": "Write incident note: agents' server outage (disk full, downtime, two prevention measures)",
         "check": ("f=1-tracks/ops/x.md; grep -qiE \"disk\" \"$f\" && grep -qiE \"(down|downtime|outage|offline)\" \"$f\" "
                   "&& grep -qiE \"(prevent|mitigat|avoid|stop it)\" \"$f\"")}
    assert dw.check_problem(p)


def test_an_html_escaped_check_is_unescaped():
    assert dw.clean_check("test -s f &amp;&amp; grep -q 'a&lt;b' f") == "test -s f && grep -q 'a<b' f"


# ── INS-3: the names this check knows come from the install's registry ───────

def _registry(tmp_path, monkeypatch):
    import actor_identity
    p = tmp_path / "principals.yaml"
    p.write_text("version: 1\nprincipals:\n"
                 "  boss: {kind: human, display: Boss, decision: final}\n"
                 "  aide: {kind: agent, display: Aide, role: chief of staff}\n"
                 "  helper: {kind: agent, display: Helper}\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", p)


def test_a_grep_for_any_registered_agent_name_is_not_content(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    f = "1-tracks/research/x.md"
    p = {"asked_by": "boss", "assignee": "aide", "title": "Write a note on the ledger",
         "check": f"test -s {f} && grep -qi helper {f} && grep -qi boss {f}"}
    assert dw.check_problem(p)


def test_the_request_report_is_headed_with_the_chief_of_staffs_name(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    assert dw._assistant() == "Aide"


def test_without_a_registry_the_report_names_nobody(tmp_path, monkeypatch):
    import actor_identity
    monkeypatch.setattr(actor_identity, "PRINCIPALS", tmp_path / "missing.yaml")
    assert dw._assistant() == "your assistant"
    assert dw._agent_names() == {"nightshift"}
