"""The overnight runner over the task ledger (DIP-0011, rewritten 2026-12). Wired to nothing until a space switches.

Tonight's work is one query over each space's task ledger: open tasks assigned to this agent,
held by nobody, not held for a person, due. Approved open AI tasks that say where the work lands
and what done means are first assigned to the agent (owner, 17 November: the tag is enough).
Each task is claimed, its attempt recorded, handed to the executor, checked, and given back:
REVIEW on success, held for a person when the outcome is unknown. One run record per space.

Approval (owner, 17 November) is read from who wrote what in the ledger: a person created the task
or assigned it to this agent, or it carries an APPROVED_BY naming a person, at or after the last
change to the work by anyone not a person. A repeat takes the approval of the occurrence it was
copied from, as that stood at its close. Without approval the work runs as a plan only. Commits made
during a task are never pushed: the space is held for a person (marker inside .git, see held_marker)
and sits out until a person removes it. No space is synced off main or with unpushed work.

Every agent runs through this one door (owner, 13 December 2026): the overnight agent through Claude Code,
the other agents through Hermes or OpenClaw, each on its own machine. Only the overnight agent takes on
unassigned work and the old runner's tasks; every other agent runs what is assigned to it by name. Nothing starts
while the owner's pause or snooze, or the agent's own pause, is on; a usage or login limit stops the run and the
agent waits (claim_backoff) until its quiet interval is over. Two checkouts of one repository run once.

    taskrun.py run --writer AGENT@MACHINE (--space DIR | --all-in ROOT) [...] --executor NAME [--limit N]
                   [--offline] [--today YYYY-MM-DD] [--people a,b]
"""
import argparse  # noqa: F401
import contextlib
import datetime
import fcntl
import json  # noqa: F401
import os
import re
import signal  # noqa: F401
import subprocess
import sys
import time  # noqa: F401
import uuid  # noqa: F401
from pathlib import Path

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import claim_backoff  # noqa: E402, F401
import taskledger as L  # noqa: E402
from delegation_requirements import human_only_reason  # noqa: E402

import taskrun_ops as _ops  # noqa: E402
from taskrun_ops.approval import (  # noqa: E402, F401
    _approved,
    _event_voids_approval,
    added_here,
    agent_names,
    approved,
    chief_of_staff,
    committed,
    create_of,
    escaped,
    is_canary,
    names_a_person,
    owners_pause,
    pause_reason,
)
from taskrun_ops.cli import (  # noqa: E402, F401
    EXECUTORS,
    FAILED_STOPS,
    GUARD_IN_GATEWAY,
    OVERNIGHT,
    agent_executor,
    claude_code,
    is_overnight_writer,
    main,
    standin,
    switched_in,
)
from taskrun_ops.morning import (  # noqa: E402, F401
    MORNING_BUSY,
    MORNING_HUNG,
    MORNING_LOCK,
    MORNING_MAX_HOURS,
    MORNING_RUN,
    TASK_MARK,
    _carrying,
    _lock_held,
    _started,
    marked,
    morning_busy,
    process_start,
    stop_left_running,
)
from taskrun_ops.runner import (  # noqa: E402, F401
    _claim_and_lease,
    _classify_nonfinish,
    _finish_task,
    _publish_result,
    _run_batch,
    _space_bucket_activity,
    _space_has_activity,
    _space_run_payload,
    _write_space_record,
    one,
    run,
)

_ops.bind(__name__, sys.modules.get(__name__), globals())

OPEN = ("TODO", "NEXT")
PRIORITY = {"A": 0, "B": 1, "C": 2}
MAX_FAILURES = 3
# What the work is. A change to any of these by someone who is not a person voids an earlier approval.
CONTENT = {"title", "body", "check", "properties", "tags", "priority", "scheduled", "deadline", "parent",
           "repeat", "surface", "done_when", "boundary", "context", "key_files"}
OLD_RUNNER = "nightshift"  # the old name of the agent's hourly run, which taskrun replaces
CANARY = re.compile(r"count the lines of (4-archive/delegation-canary/input-[0-9T-]+\.txt) and write only that number "
                    r"into (4-archive/delegation-canary/count-[0-9T-]+\.txt)")
POLICIES = Path.home() / ".datacore" / "cos" / "policies.yaml"  # the owner's snooze (chief of staff)
AGENT_CONTROL = "agent-control.json"  # the app's pause button, beside it: {"<slug>": {"paused": bool}}
CARRIED = Path(".datacore") / "controls"  # the owner's controls as carried into a space (owner_controls.py)
CARRIED_PATHS = {str(CARRIED / "agent-control.json"), str(CARRIED / "policies.yaml")}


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


def prop(t, name):
    return t.get(name.lower()) or (t.get("properties") or {}).get(name.upper())


def readable(state, refused):
    """The tasks whose fields the runner can read; the others are named in `refused`, never fatal."""
    out = []
    for t in state.values():
        try:
            order(t), tags_of(t), free(t, "9999-12-31"), prop(t, "surface"), str(t.get("title"))
            out.append(t)
        except Exception:
            refused.append(t["id"])
    return out


def for_agents(tasks, refused):
    """Without the open work no agent is ever given: cap table, equity, co-founder (promise MEM-05)."""
    out = []
    for t in tasks:
        if human_only_reason(str(t.get("title")), str(t.get("body") or "")):
            refused.append(t["id"])
        else:
            out.append(t)
    return out


def is_mine(t, agent, overnight=True):
    """Assigned to this agent, or (unassigned) to the hourly run it replaces (meridian rehearsal, 6 December).
    The old runner's name stands for the overnight agent only: another agent's runner (`overnight` false) never
    takes it (13 December: a task assigned to it was in every other agent's queue)."""
    assignee = t.get("assignee")
    return assignee == agent or (overnight and (assignee == OLD_RUNNER
                                                or (not assignee and t.get("runner") == OLD_RUNNER)))


def resident_agent(machine):
    """The agent living on `machine` (the roster), or None."""
    try:
        import roster
        return roster.resident_agent(str(machine)) if machine else None
    except Exception:  # noqa: BLE001 -- no roster: nobody is known to live there
        return None


def fixes_itself(task, agent):
    """A repair of a job on this agent's own machine: an agent does not fix itself (owner, 16 December 2026)."""
    resident = resident_agent(task.get("machine"))
    return (str(task.get("key") or "").startswith("repair:") and bool(resident)
            and (resident == agent or same_agent(resident, agent)))


def query(state, agent, today, refused=None, overnight=True):
    """Tonight's work for `agent` (an actor name): what is assigned to it, in the order it runs."""
    refused = [] if refused is None else refused
    mine = [t for t in readable(state, refused) if is_mine(t, agent, overnight) and free(t, today)]
    refused += [t["id"] for t in mine if fixes_itself(t, agent)]
    return sorted(for_agents([t for t in mine if not fixes_itself(t, agent)], refused), key=order)


def safe(is_person):
    """A roster that cannot be read counts nobody as a person (plan-only), never ends the run."""
    def check(actor):
        try:
            return bool(actor) and bool(is_person(actor))
        except Exception:
            return False
    return check


def adoptable(state, events, today, is_person, refused=None):
    """Open AI tasks nobody is assigned to, with a SURFACE and a DONE_WHEN, approved, naming no runner."""
    found = [t for t in readable(state, [])
             if free(t, today) and not t.get("assignee") and not t.get("runner") and "AI" in tags_of(t)
             and prop(t, "surface") and prop(t, "done_when") and approved(events, t["id"], is_person)]
    return sorted(for_agents(found, [] if refused is None else refused), key=order)


def roster():
    """Who is a person: the identity roster's principals of kind human. Unknown: nobody (plan-only)."""
    try:
        from actor_identity import principal_of
        return lambda actor: bool(actor) and (principal_of(actor)[1] or {}).get("kind") == "human"
    except Exception:
        return lambda actor: False


def repository(space):
    """Which repository a space is a checkout of: its first commit (any URL shape, any clone), else its origin
    without credentials or `.git`, else its own path."""
    shallow = git(space, "rev-parse", "--is-shallow-repository") == "true"  # its first commit is only a boundary
    root = [] if shallow else (git(space, "rev-list", "--max-parents=0", "HEAD") or "").split()
    if root:
        return "root:" + sorted(root)[0]
    url = git(space, "remote", "get-url", "origin")
    if not url:
        return str(Path(space).resolve())
    url = re.sub(r"^[a-z+]+://([^@/]*@)?", "", url.strip().lower())
    url = re.sub(r"^[^@/:]+@([^:/]+):", r"\1/", url)  # git@host:org/repo, the scp form
    return url.rstrip("/").removesuffix(".git")


def lock_path(writer):
    """The same place for a shell run and a scheduled one (the temp folder differs between them)."""
    return Path.home() / ".cache" / "datacore" / f"taskrun-{writer}.lock"


def refusals_path(writer):
    """A refused run is noted here, not in the spaces' logs, which the running run is writing (third pass T5)."""
    return lock_path(writer).with_suffix(".refused.log")


@contextlib.contextmanager
def one_run(writer):
    """One run per writer at a time; a second one is refused, not queued."""
    path = lock_path(writer)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as h:
        try:
            fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BlockingIOError(f"another run of {writer} is in progress")
        try:
            yield
        finally:
            fcntl.flock(h, fcntl.LOCK_UN)


# --- the main-branch check -------------------------------------------------------

def git(space, *args):
    """The ledger's git (timeout, no prompts): stdout, or None when it failed or the folder is missing."""
    if not Path(space).is_dir():
        return None
    p = L.git(space, *args, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def main_ref(space):
    return "refs/heads/main" if git(space, "rev-parse", "--verify", "-q", "refs/heads/main") else "HEAD"


def guard(space):
    """Where the space's branch, main and HEAD are before a task (None: not a git repository)."""
    head = git(space, "rev-parse", "HEAD")
    return head and {"branch": git(space, "rev-parse", "--abbrev-ref", "HEAD"),
                     "main": git(space, "rev-parse", main_ref(space)), "head": head}


def changed(space, sha):
    """The paths a commit changed itself; for a merge, only those that match none of its parents."""
    return (git(space, "diff-tree", "--root", "-r", "--cc", "--no-commit-id", "--name-only", sha) or "").splitlines()


def same_agent(a, b):
    """Two names of one agent in the identity roster (miles and nightshift). Unknown: not the same."""
    try:
        from actor_identity import principal_of
        return principal_of(a)[0] is not None and principal_of(a)[0] == principal_of(b)[0]
    except Exception:
        return False


def held_marker(space):
    """Where a held space is marked: inside .git, so no job ever commits it. A person removes it after looking."""
    gitdir = git(space, "rev-parse", "--absolute-git-dir")
    return Path(gitdir) / "taskrun-held" if gitdir else Path(space) / ".datacore" / "taskrun-held"


def safe_to_sync(space, online=True):
    """The ledger's own sync check (shared with the hourly cycle)."""
    return L.safe_to_sync(space, online)


# --- task utilities --------------------------------------------------------------

def check(space, command, timeout):
    """The task's own done-check, run in the space: (passed, last line of output)."""
    try:
        p = subprocess.run(command, shell=True, cwd=space, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"check timed out after {timeout}s"
    lines = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode == 0, lines[-1][:300] if lines else f"exit {p.returncode}"


def _release_quota_holds(space, writer, agent, overnight):
    """Clear known-reset quota holds once reset passes so tasks can run again without consuming failures."""
    state = L.state_of(space)[0]
    led = L.Ledger(space, writer)
    for t in state.values():
        if (t.get("state") in OPEN and t.get("holder") is None
                and str(t.get("attempt") or "").startswith("quota-reset:")
                and is_mine(t, agent, overnight)):
            led.set(t["id"], attempt=None)


def release_left_over(space, writer, rec):
    """Tasks this writer still holds from a run that died: released, and held for a person by their attempt."""
    led = L.Ledger(space, writer)
    for t in L.state_of(space)[0].values():
        if t["holder"] == writer:
            if not t.get("attempt"):
                led.set(t["id"], attempt="interrupted")
            led.release(t["id"])
            rec["released"].append(t["id"])


def print_view(space, agent, today, overnight=True):
    """org/nightshift.org: the overnight agent's queue, printed read-only, replaced in one step. Another agent's
    runner prints nothing: the file is the overnight agent's view (and a pod's copy of the space would push it)."""
    if not overnight:
        return
    state = L.state_of(space)[0]
    text = L.render({t["id"]: t for t in query(state, agent, today)},
                    header=f"# The overnight queue for {agent}: open AI tasks assigned to it. Not edited by hand.")
    path = Path(space) / "org" / "nightshift.org"
    if path.is_file() and path.read_text(encoding="utf-8", errors="replace") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".nightshift.org.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def one_locked(space, *args, **kwargs):
    """One task, holding the space's sync lock while it runs: no sync writes the checkout meanwhile (DIP-0051)."""
    import gitsync
    if not gitsync.out(space, "rev-parse", "--git-common-dir"):  # not a git checkout: no sync to keep out
        return one(space, *args, **kwargs)
    with gitsync.lock(space, wait=600):
        return one(space, *args, **kwargs)


if __name__ == "__main__":
    import taskrun as _self
    raise SystemExit(_self.main())
