"""The overnight runner over the task ledger (DIP-0011, rewritten 2026-12). Wired to nothing until a space switches.

Tonight's work is one query over each space's task ledger: open tasks assigned to this agent,
held by nobody, not held for a person, due. Approved open AI tasks that say where the work lands
and what done means are first assigned to the agent (owner, 17 November: the tag is enough).
Each task is claimed, its attempt recorded, handed to the executor, checked, and given back:
REVIEW on success, held for a person when the outcome is unknown. One run record per run.

    taskrun.py run --writer AGENT@MACHINE --space DIR [--space DIR ...] [--limit N]
                   [--offline] [--executor standin] [--today YYYY-MM-DD] [--people a,b]
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import taskledger as L

OPEN = ("TODO", "NEXT")
PRIORITY = {"A": 0, "B": 1, "C": 2}
MAX_FAILURES = 3
OUTSIDE_MAIN_OK = (L.DIR + "/", "log/")


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def tags_of(t):
    tags = t.get("tags") or []
    return [x for x in tags.replace(",", ":").split(":") if x] if isinstance(tags, str) else list(tags)


def order(t):
    return (PRIORITY.get(t.get("priority"), len(PRIORITY)), t.get("scheduled") or "9999",
            t.get("created") or "", t["id"])


def free(t, today):
    """Open, held by nobody, not held for a person, and due."""
    return (t["state"] in OPEN and t["holder"] is None and not t.get("attempt")
            and (not t.get("scheduled") or t["scheduled"][:10] <= today))


def query(state, agent, today):
    """Tonight's work for `agent` (an actor name): what is assigned to it, in the order it runs."""
    return sorted((t for t in state.values() if t.get("assignee") == agent and free(t, today)), key=order)


def prop(t, name):
    return t.get(name.lower()) or (t.get("properties") or {}).get(name.upper())


def approved(t, assigner, is_person):
    """A person created it, a person assigned it, or it carries APPROVED_BY (owner, 17 November)."""
    return bool(is_person(L.actor(t.get("author") or t.get("created_by"))) or prop(t, "approved_by")
                or (assigner and is_person(L.actor(assigner))))


def adoptable(state, today, is_person):
    """Open AI tasks nobody is assigned to, with a SURFACE and a DONE_WHEN, approved, naming no runner."""
    return sorted((t for t in state.values()
                   if free(t, today) and not t.get("assignee") and not t.get("runner") and "AI" in tags_of(t)
                   and prop(t, "surface") and prop(t, "done_when") and approved(t, None, is_person)),
                  key=order)


def roster():
    """Who is a person: the identity roster's principals of kind human. Unknown: nobody (plan-only)."""
    try:
        from actor_identity import principal_of
        return lambda actor: bool(actor) and (principal_of(actor)[1] or {}).get("kind") == "human"
    except Exception:
        return lambda actor: False


def assigned_by(events, task):
    """The writer of the task's current assignment (the create or the last set that names it)."""
    who = None
    for e in sorted(events, key=L.order):
        if e["task"] == task and e["type"] in ("create", "set") and "assignee" in (e.get("data") or {}):
            who = e["writer"]
    return who


# --- the main-branch check -------------------------------------------------------

def git(space, *args):
    p = subprocess.run(["git", *args], cwd=space, capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def main_ref(space):
    return "refs/heads/main" if git(space, "rev-parse", "--verify", "-q", "refs/heads/main") else "HEAD"


def guard(space):
    """Where the space's main branch is before a task (None: not a git repository)."""
    return git(space, "rev-parse", main_ref(space))


def escaped(space, token):
    """Paths committed onto main since `token`, outside the ledger and the log."""
    if not token:
        return []
    changed = git(space, "diff", "--name-only", f"{token}..{main_ref(space)}") or ""
    return [p for p in changed.splitlines() if p and not p.startswith(OUTSIDE_MAIN_OK)]


# --- one task ----------------------------------------------------------------------

def check(space, command, timeout):
    """The task's own done-check, run in the space: (passed, last line of output)."""
    try:
        p = subprocess.run(command, shell=True, cwd=space, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"check timed out after {timeout}s"
    lines = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode == 0, lines[-1][:300] if lines else f"exit {p.returncode}"


def one(space, task, writer, run_id, execute, is_person, timeout, guard, escaped, before_claim):
    """Run one task. Returns (what happened, stop the run?)."""
    tid, led = task["id"], L.Ledger(space, writer)
    out = {"task": tid, "space": str(space), "title": task["title"]}
    if before_claim:
        before_claim(space)
    led.claim(tid)
    if L.state_of(space)[0][tid]["holder"] != writer:
        return {**out, "outcome": "taken"}, False
    plan_only = not approved(task, assigned_by(L.load(space)[0], tid), is_person)
    token = guard(space)
    led.set(tid, attempt=run_id)  # recorded before the work: a crash from here on leaves it held
    try:
        outcome, output = execute({**L.state_of(space)[0][tid], "space": str(space)}, plan_only, timeout)
    except Exception as err:  # the process died, the executor raised: effects may have happened
        outcome, output = "unknown", f"{type(err).__name__}: {err}"
    out["plan_only"] = plan_only
    out["output"] = str(output)[-2000:]  # the agent's answer, its end kept: that is where it names its files
    moved = escaped(space, token)

    def hold(why):
        led.release(tid)  # the attempt stays set: the query skips it until a person clears it
        return {**out, "outcome": "held", "why": why}

    if moved:
        return hold("commits on main outside the ledger: " + ", ".join(moved[:5])), False
    if outcome == "limit":
        return hold(f"usage limit: {str(output)[:300]}"), True
    if outcome != "finished":
        return hold(f"outcome unknown: {str(output)[:300]}"), False
    if plan_only:
        led.set(tid, state="WAITING", attempt=None, waiting_for="approval of the plan", plan=str(output)[:4000])
        led.release(tid)
        return {**out, "outcome": "plan"}, False
    passed, why = check(space, task["check"], timeout) if task.get("check") else (True, "")  # none: a person confirms
    if passed:
        led.set(tid, state="REVIEW", attempt=None)
        led.release(tid)
        return {**out, "outcome": "review"}, False
    failures = int(task.get("failures") or 0) + 1
    fields = {"attempt": None, "failures": failures}
    if failures >= MAX_FAILURES:
        fields.update(state="WAITING", waiting_for=f"a person: the check failed {failures} times ({why})")
    led.set(tid, **fields)
    led.release(tid)
    return {**out, "outcome": "failed", "why": why}, False


# --- the run -----------------------------------------------------------------------

def print_view(space, agent, today):
    """org/nightshift.org: the query's result, printed read-only, replaced in one step."""
    state = L.state_of(space)[0]
    text = L.render({t["id"]: t for t in query(state, agent, today)},
                    header=f"# The overnight queue for {agent}: open AI tasks assigned to it. Not edited by hand.")
    path = Path(space) / "org" / "nightshift.org"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".nightshift.org.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def run(spaces, writer, execute, limit=20, people=None, today=None, timeout=1800,
        sync=None, guard=guard, escaped=escaped, before_claim=None):
    """One run over `spaces`. Returns the whole run; each space's log gets the record of its own tasks."""
    agent, spaces = L.actor(writer), [Path(s) for s in spaces]
    today = today or now()[:10]
    sync = sync or (lambda space: not L.sync(space, writer)["problems"])
    is_person = people or roster()
    rec = {"run": f"run-{uuid.uuid4().hex[:12]}", "started": now(), "tasks": [], "adopted": [],
           "plan_only": [], "sat_out": [], "stopped": None}
    live, where = [], {}
    for space in spaces:
        try:
            ok = sync(space)
        except Exception:  # a space that cannot sync sits out; the others run
            ok = False
        (live if ok else rec["sat_out"]).append(space if ok else str(space))
    for space in live:  # the tag is enough: take on approved AI work, up to the limit held at once
        state = L.state_of(space)[0]
        room = limit - sum(1 for t in state.values() if t.get("assignee") == agent and t["state"] in OPEN)
        for t in adoptable(state, today, is_person)[:max(room, 0)]:
            L.Ledger(space, writer).set(t["id"], assignee=agent)
            rec["adopted"].append(t["id"])
            where[t["id"]] = str(space)
    picked = sorted(((s, t) for s in live for t in query(L.state_of(s)[0], agent, today)),
                    key=lambda st: order(st[1]))
    for space, task in picked[:limit]:
        try:
            result, stop = one(space, task, writer, rec["run"], execute, is_person, timeout,
                               guard, escaped, before_claim)
        except Exception as err:  # never let one task end the night
            result, stop = {"task": task["id"], "space": str(space), "title": task["title"],
                            "outcome": "error", "why": f"{type(err).__name__}: {err}"}, False
        rec["tasks"].append(result)
        where[task["id"]] = str(space)
        if result.get("outcome") == "plan":
            rec["plan_only"].append(task["id"])
        if stop:
            rec["stopped"] = "usage limit"
            break
    for space in live:
        print_view(space, agent, today)
        try:
            sync(space)
        except Exception:
            pass
    rec["plan_only"].sort()
    rec["finished"] = now()
    for space in spaces:  # one record per space, for its own tasks (owner, 3 December)
        here = str(space)
        L.Log(space, writer).write("run", {
            **{k: rec[k] for k in ("run", "started", "finished", "stopped")},
            "sat_out": here in rec["sat_out"],
            "problems": L.state_of(space)[1] if Path(space).exists() else [],  # refused lines: reported, never silent
            "tasks": [t for t in rec["tasks"] if t.get("space") == here],
            **{k: [i for i in rec[k] if where.get(i) == here] for k in ("adopted", "plan_only")}})
    return rec


# --- command line --------------------------------------------------------------------

def standin(task, plan_only, timeout):
    """The executor stand-in, for tests and a dry look."""
    return "finished", f"stand-in ran {task['title']!r} (plan only: {plan_only})"


def claude_code(writer):
    """The real agent (lib/executors), through taskrun_agent. Its spend goes to the task's space log."""
    import taskrun_agent
    from executors import get_executor
    return taskrun_agent.live(get_executor("claude-code"), str(taskrun_agent.ROOT), None,
                              spent=lambda s: L.Log(s.pop("space"), writer).write("spend", s))


EXECUTORS = {"standin": lambda writer: standin, "claude-code": claude_code}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="taskrun", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--writer", default=os.environ.get("DATACORE_LEDGER_WRITER"), required=False)
    r.add_argument("--space", action="append", required=True)
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--offline", action="store_true", help="do not sync (tests, a dry look)")
    r.add_argument("--executor", choices=sorted(EXECUTORS), default="standin")
    r.add_argument("--today")
    r.add_argument("--people", help="comma-separated actors counted as people (default: the identity roster)")
    a = ap.parse_args(argv)
    if not a.writer:
        print("a writer is required: --writer actor@machine or $DATACORE_LEDGER_WRITER", file=sys.stderr)
        return 1
    people = set(a.people.split(",")).__contains__ if a.people else None
    rec = run(a.space, a.writer, EXECUTORS[a.executor](a.writer), limit=a.limit, today=a.today, people=people,
              sync=(lambda space: True) if a.offline else None)
    print(json.dumps(rec, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
