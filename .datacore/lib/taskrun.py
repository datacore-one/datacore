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
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import subprocess
import signal
import sys
import time
import uuid
from pathlib import Path

import claim_backoff
import taskledger as L
from delegation_requirements import human_only_reason

OPEN = ("TODO", "NEXT")
PRIORITY = {"A": 0, "B": 1, "C": 2}
MAX_FAILURES = 3
# What the work is. A change to any of these by someone who is not a person voids an earlier approval.
CONTENT = {"title", "body", "check", "properties", "tags", "priority", "scheduled", "deadline", "parent",
           "repeat", "surface", "done_when", "boundary", "context", "key_files"}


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


OLD_RUNNER = "nightshift"  # the old name of the agent's hourly run, which taskrun replaces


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


CANARY = re.compile(r"count the lines of (4-archive/delegation-canary/input-[0-9T-]+\.txt) and write only that number "
                    r"into (4-archive/delegation-canary/count-[0-9T-]+\.txt)")


def is_canary(data):
    """The daily delegation canary's own task: the canary marker and exactly its fixed title and check. The marker
    on anything else approves nothing (owner, 6 December: the canary may run without a person's approval)."""
    import delegation
    if delegation.is_canary(data):  # the canary's form is defined once, in delegation.py (delegation DIP, section 5)
        return True
    old_fields = {"title", "state", "tags", "assignee", "check", "canary", "requested_by"}  # the old canary's create
    m = CANARY.fullmatch(str(data.get("title") or "")) if data.get("canary") is True else None
    if not m or set(data) - old_fields:  # a copy carrying anything more is not the canary (review, 13 December)
        return False
    src, out = m.groups()
    return data.get("check") == (f'test -f {out} && test "$(wc -l < {src} | tr -d " ")" '
                                 f'= "$(tr -d "[:space:]" < {out})"')


def chief_of_staff():
    """The roster's chief of staff (its role, never a name), whose approval counts for another agent's task (owner,
    6 December)."""
    try:
        import roster
        return roster.by_role("chief of staff")
    except Exception:
        return None


def names_a_person(value, is_person):
    """APPROVED_BY counts when it names a person: "gregor (2026-11-16, interactive session)" does, "winston" not."""
    m = re.match(r"\s*([\w.-]+)", value) if isinstance(value, str) else None
    return bool(m) and is_person(L.actor(m.group(1)))


def create_of(events, task):
    return next((e for e in events if e["task"] == task and e["type"] == "create"), None)


def approved(events, task, is_person, agent=None, runner=None):
    """See the module docstring; the reasons are in the tests' names (owner 17 November, reviews 6 December).
    A repeat's chain is walked in a loop, oldest first, each occurrence as it stood when the next was made (F1)."""
    chain = [task]
    while True:
        c = create_of(events, chain[-1])
        source = (c.get("data") or {}).get("previous") if c else None
        if not source or source in chain:
            break
        chain.append(source)
    ok = False
    for i in range(len(chain) - 1, 0, -1):
        made = create_of(events, chain[i - 1])
        ok = _approved([x for x in events if L.order(x) < L.order(made)], chain[i], is_person, agent, runner, ok)
    return _approved(events, task, is_person, agent, runner, ok)


def _event_voids_approval(e, data, who, is_person, runner, repair):
    if is_person(who):
        return False
    if CONTENT & set(data) or ("assignee" in data and e["writer"] != runner):
        return not (repair and who == "jobcheck")
    return bool(repair and data.get("reopen") and who != "jobcheck")


def _approved(events, task, is_person, agent, runner, source_ok):
    """Approved as the work now stands (owner, 17 November): a person created it or assigned it, or it carries
    an APPROVED_BY naming a person, at or after the last change to what the work is by anyone not a person.
    A create's author field counts only on a migration's create (independent review, 6 December). A person's
    assignment counts only when it names this agent; any other writer's change of assignee voids, except the
    runner taking approved work on itself. A repeat inherits `source_ok`, its source occurrence's approval at its
    close, only when the runner or a person made it: `previous` alone is bookkeeping, not approval (final check F4)."""
    approved_at = changed_at = None
    made_by = None  # the writer that created the task: an agent never approves its own task (owner, 6 December)
    repair = False  # a repair the job check filed: runs automatically as PR-only (NS-9) unless tampered with
    standing = None  # the approval already on the task: a set re-sends the whole drawer, so a repeat is not new (B2)
    for i, e in enumerate(sorted((e for e in events if e["task"] == task), key=L.order)):
        data, who = e.get("data") or {}, L.actor(e["writer"])
        if e["type"] not in ("create", "set"):
            continue
        props = data.get("properties") if isinstance(data.get("properties"), dict) else {}
        token = data.get("approved_by") or props.get("APPROVED_BY")
        if e["type"] == "create":
            changed_at = i
            author = data.get("author") if who == "migration" else None  # a migrated task: judged by its author
            made_by = L.actor(author) if isinstance(author, str) and author else who
            repair = (who == "jobcheck" and str(data.get("key") or "").startswith("repair:")
                      and bool(data.get("job") and data.get("contract")))
            if is_canary(data) or repair:  # daily canary and jobcheck-filed PR-only repairs run automatically (NS-9)
                approved_at = i
            if data.get("series") or data.get("previous"):  # a repeat: only the occurrence it was copied from
                if source_ok and (e["writer"] == runner or is_person(who)):  # as it stood when it closed (T1)
                    approved_at = i
                continue
            creator = data.get("author") if who == "migration" else who
            if is_person(L.actor(creator) if isinstance(creator, str) else None):
                approved_at = i
        elif _event_voids_approval(e, data, who, is_person, runner, repair):
            changed_at = i
        own = not is_person(who) and made_by is not None and who == made_by  # the same agent, any machine
        cos = chief_of_staff()
        by_cos = (bool(cos) and names_a_person(token, lambda a: a == cos) and made_by != cos and agent != cos
                  and (who == cos or (who == "migration" and e["type"] == "create")) and not repair)
        resent = token is not None and token == standing and not is_person(who)  # an agent's edit carrying it along
        if token is not None or "approved_by" in data or "properties" in data:
            standing = token
        if ((names_a_person(token, is_person) or by_cos) and not own and not resent) or (e["type"] == "set" and is_person(who)
                                                              and data.get("assignee") == agent and agent):
            approved_at = i
    return approved_at is not None and approved_at >= changed_at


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


# --- the owner's pause --------------------------------------------------------------------

POLICIES = Path.home() / ".datacore" / "cos" / "policies.yaml"  # the owner's snooze (chief of staff)
AGENT_CONTROL = "agent-control.json"  # the app's pause button, beside it: {"<slug>": {"paused": bool}}


def agent_names(agent, principals=None):
    """Every name the agent's pause may be filed under: the actor, its roster entry's name, the names it writes as,
    and its display name as a slug ("Ms Example": ms-example). Unknown roster: the actor alone."""
    if principals is None:  # no roster file: the actor's own name; a roster that cannot be read raises (fail closed)
        import actor_identity
        principals = actor_identity.principals() or {} if Path(actor_identity.PRINCIPALS).exists() else {}
    names = [agent]
    for name, p in principals.items():
        p = p if isinstance(p, dict) else {}
        if agent == name or agent in [str(w) for w in p.get("writes_as") or []]:
            names += [name, *map(str, p.get("writes_as") or [])]
            if p.get("display"):
                names.append(re.sub(r"[^a-z0-9]+", "-", str(p["display"]).lower()).strip("-"))
    return list(dict.fromkeys(names))


def pause_reason(agent, path=None, names=None):
    """Why `agent` may not start now ('' when it may): the owner's snooze, or the agent's pause under any of its
    names. Absent files mean no pause; a control that exists but cannot be read refuses (uncertainty never
    cancels a pause). The same files `nightshift run` reads (policy_check), read here so no executor skips them."""
    from execution_controls import globally_paused, read_policy
    policy = Path(path) if path is not None else POLICIES
    try:
        names = names if names is not None else agent_names(agent)
        snoozed, until = globally_paused(read_policy(policy))
        try:
            raw = (policy.parent / AGENT_CONTROL).read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = "{}"
        control = json.loads(raw)
        if not isinstance(control, dict):
            raise ValueError("the agent control is not a mapping")
        stopped = []
        for name in names:
            entry = control.get(name)
            if entry is not None and (not isinstance(entry, dict) or type(entry.get("paused", False)) is not bool):
                raise ValueError(f"the agent control for {name} is invalid")
            if entry and entry.get("paused"):
                stopped.append(name)
    except Exception as err:  # PolicyError, OSError, ValueError: never permission to run
        return f"the pause control cannot be read ({type(err).__name__}: {err})"[:300]
    if snoozed:
        return f"paused by the owner until {until or 'resumed'}"
    return f"paused by the owner ({', '.join(stopped)}) until resumed" if stopped else ""


CARRIED = Path(".datacore") / "controls"  # the owner's controls as carried into a space (owner_controls.py)


CARRIED_PATHS = {str(CARRIED / "agent-control.json"), str(CARRIED / "policies.yaml")}


def committed(space, name):
    """The committed copy of a carried control (the remote's main after the sync, else HEAD), never the working
    tree: an edit on disk by an agent un-pausing itself does not count (review of PR 508). Not a checkout: the
    file on disk. None when there is no copy."""
    space = Path(space)
    if not (space / ".git").exists():
        f = space / CARRIED / name
        return f.read_bytes() if f.exists() else None
    for ref in ("origin/main", "HEAD"):
        if git(space, "rev-parse", "--verify", "-q", ref):
            shown = L.git(space, "show", f"{ref}:{CARRIED / name}", check=False)
            return shown.stdout.encode() if shown.returncode == 0 else None
    return None


def owners_pause(agent, spaces, require=False):
    """Why `agent` may not start: this machine's own controls, then the owner's controls carried into `spaces`
    (the run's spaces that synced; owner, 14 December: the pause reaches every pod). `require` (an agent pod,
    after the sync): no carried copy, or no roster to read the agent's other names, is a refusal."""
    import tempfile
    why = pause_reason(agent)
    if why:
        return why
    found = 0
    for space in spaces:
        control = committed(space, "agent-control.json")
        if control is None:
            continue
        found += 1
        policy = committed(space, "policies.yaml")
        with tempfile.TemporaryDirectory() as d:
            d = Path(d).resolve()  # the policy reader refuses a path through a symlink
            (d / "agent-control.json").write_bytes(control)
            if policy is not None:
                (d / "policies.yaml").write_bytes(policy)
            why = pause_reason(agent, d / "policies.yaml")
        if why:
            return why
    if require:
        import actor_identity
        if not found:
            return (f"the owner's controls are not here: no {CARRIED}/agent-control.json committed in a space "
                    "that synced: " + ", ".join(map(str, spaces)))[:300]
        if not Path(actor_identity.PRINCIPALS).exists():
            return "the owner's controls are not here: no roster, so the agent's other names cannot be checked"
    return ""


# --- the morning briefing's room, and what a task leaves running (16 December 2026) ---------------------------
# The runner shares the cron container's memory with the chief of staff's morning run. On 16 December a repair
# task's agent left two hand-started runs of the inbox job going (2.5 GB) as the briefing's generation began; the
# kernel killed the whole container, briefing included.

MORNING_RUN = Path.home() / ".datacore" / "cos" / "morning-run.json"  # written by the morning run (cos/morning.py)
MORNING_LOCK = Path.home() / ".datacore" / "cos" / "morning-run.lock"  # held by the morning run for its whole life
MORNING_MAX_HOURS = 4  # an unfinished record older than this holds nothing: the run cannot still be useful
MORNING_BUSY = "the morning briefing is running"
MORNING_HUNG = "the morning run has held its lock for over"  # a red stop: a person looks at the hung run


def process_start(pid):
    """When the process holding `pid` started, as `ps` prints it (the morning record keeps the same), or None."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _lock_held(lock):
    """Is someone holding `lock`? Probed read-only; only "would block" counts (a missing file or no permission:
    not held)."""
    try:
        with Path(lock).open("r") as h:
            try:
                fcntl.flock(h, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(h, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _started(path):
    """When the morning record says the run started, or None."""
    try:
        return datetime.datetime.strptime(json.loads(Path(path).read_text())["started_at"],
                                          "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def morning_busy(path=MORNING_RUN, clock=None, lock=MORNING_LOCK):
    """Why nothing may start: the morning run on this machine holds its lock (released by the kernel when the run
    ends or dies), or, for a morning run that keeps no lock, its record has started and not finished and the process
    it recorded is still that process (a restarted container reuses ids). Otherwise ''. A record older than
    MORNING_MAX_HOURS holds nothing."""
    if _lock_held(lock):
        started = _started(path)
        now_ = clock or datetime.datetime.now(datetime.timezone.utc)
        if started and now_ - started > datetime.timedelta(hours=MORNING_MAX_HOURS):
            return (f"{MORNING_HUNG} {MORNING_MAX_HOURS} hours (started {started:%Y-%m-%dT%H:%M:%SZ}): it may be hung, "
                    "and the runner starts nothing while it holds it")
        return f"{MORNING_BUSY} (it holds {Path(lock).name}): the runner waits for it to finish"
    try:
        rec = json.loads(Path(path).read_text())
        started = datetime.datetime.strptime(rec["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if rec.get("finished_at"):
        return ""
    if (clock or datetime.datetime.now(datetime.timezone.utc)) - started > datetime.timedelta(hours=MORNING_MAX_HOURS):
        return ""
    pid, recorded = rec.get("pid"), rec.get("proc_start")
    if not pid or not recorded or process_start(pid) != recorded:
        return ""
    return f"{MORNING_BUSY} (started {rec['started_at']}, pid {pid}): the runner waits for it to finish"


TASK_MARK = "DATACORE_TASKRUN_TASK"  # in the environment of everything one task's agent starts


def _carrying(needle):
    found = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            if needle in (d / "environ").read_bytes().split(b"\0"):
                stat = (d / "stat").read_text()
                if stat.rsplit(")", 1)[-1].split()[0] != "Z":  # a zombie holds nothing and cannot be signalled away
                    found.append(int(d.name))
        except OSError:
            continue
    return found


def stop_left_running(mark, grace=5.0, rounds=3):
    """Stop every process whose environment carries `mark` (Linux: /proc). Returns their pids. Hermes starts each
    terminal command in a session of its own, so the executor's process group does not reach them; the environment
    does, unless a process clears it on purpose. Asked first (SIGTERM: git removes its lock files), killed after
    `grace` seconds; scanned again for children forked meanwhile, at most `rounds` times."""
    needle, stopped = f"{TASK_MARK}={mark}".encode(), []
    if not Path("/proc/self/environ").exists():
        return stopped
    for _ in range(rounds):
        pids = _carrying(needle)
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        end = time.monotonic() + grace
        while time.monotonic() < end and any(p in _carrying(needle) for p in pids):
            time.sleep(0.1)
        for pid in _carrying(needle):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        stopped += [p for p in pids if p not in stopped]
    return stopped


@contextlib.contextmanager
def marked(mark):
    """The task's mark in the environment while its agent runs; afterwards whatever still carries it is stopped."""
    before, left = os.environ.get(TASK_MARK), []
    os.environ[TASK_MARK] = mark
    try:
        yield left
    finally:
        if before is None:
            os.environ.pop(TASK_MARK, None)
        else:
            os.environ[TASK_MARK] = before
        left.extend(stop_left_running(mark))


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


def escaped(space, token):
    """What was committed here since `token` that the machine's own sync does not explain: a branch switch, rewritten
    history, or a path in a commit this machine made. The sync commits and pulls every few minutes while a task runs
    (6 December), so another machine's commits pass, and so do lines this machine's own writers added."""
    if not token:
        return []
    out = []
    branch = git(space, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != token["branch"]:
        out.append(f"switched branch to {branch}")
    me = re.search(r"<(.*)>", git(space, "var", "GIT_COMMITTER_IDENT") or "")
    for base, ref in ((token["main"], main_ref(space)), (token["head"], "HEAD")):
        made = git(space, "log", "--format=%H %ce", f"{base}..{ref}")
        if made is None or git(space, "merge-base", "--is-ancestor", base, ref) is None:
            found = ["history rewritten on main"]
        else:
            found = [p for sha, _, email in (x.partition(" ") for x in made.splitlines())
                     if not me or email == me[1] for p in changed(space, sha) if not added_here(space, token, sha, p)]
        out += [p for p in dict.fromkeys(found) if p not in out]
    return out


def changed(space, sha):
    """The paths a commit changed itself; for a merge, only those that match none of its parents."""
    return (git(space, "diff-tree", "--root", "-r", "--cc", "--no-commit-id", "--name-only", sha) or "").splitlines()


def added_here(space, token, sha, path):
    """Lines only added, to the inbox, the telemetry, or the ledger and log of the runner's own agent on
    this machine. Never a person's or another agent's file: that is how an approval is forged (re-review N4)."""
    if not token.get("writer"):
        return False
    if path == "org/nightshift.org":  # the runner's own printed view: nothing reads tasks from it
        return True
    if path in CARRIED_PATHS:  # the owner's controls, published on this machine: the publisher's commit only
        import owner_controls
        return (git(space, "log", "-1", "--format=%s", sha) or "") == owner_controls.MESSAGE
    stat = (git(space, "diff-tree", "--root", "-r", "-m", "--no-commit-id", "--numstat", sha, "--", path) or "").splitlines()
    if not stat or any(x.split("\t")[1] != "0" for x in stat):
        return False
    if path == "org/inbox.org" or path.startswith(".datacore/telemetry/"):
        return True
    m = re.fullmatch(r"ledger/([^/]+)\.jsonl|log/([^/]+)/[^/]+\.jsonl", path)
    who, runner = m and (m[1] or m[2]), token["writer"]
    if not who or token["is_person"](L.actor(who)):
        return False
    return who == runner or (who.partition("@")[2] == runner.partition("@")[2]
                             and token["same_agent"](L.actor(who), L.actor(runner)))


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


# --- one task ----------------------------------------------------------------------

def check(space, command, timeout):
    """The task's own done-check, run in the space: (passed, last line of output)."""
    try:
        p = subprocess.run(command, shell=True, cwd=space, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"check timed out after {timeout}s"
    lines = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode == 0, lines[-1][:300] if lines else f"exit {p.returncode}"


def _claim_and_lease(space, led, tid, writer, agent, today, overnight, timeout, online=False, lease_authority=None):
    """Verify claimed task eligibility, coordinate remote claim lock, and acquire publication lease."""
    import result_publish
    import taskrun_guards

    now_ = L.state_of(space)[0][tid]
    if now_["holder"] != writer:
        return None, "taken"
    if not (is_mine(now_, agent, overnight) and free({**now_, "holder": None}, today)):
        led.release(tid)
        return None, "taken"
    if human_only_reason(str(now_.get("title")), str(now_.get("body") or "")) or fixes_itself(now_, agent):
        led.release(tid)
        return None, "refused"
    if not taskrun_guards.claim_remote_lock(space, tid, now_, writer, online):
        led.release(tid)
        return None, "taken"
    auth = lease_authority if lease_authority is not None else result_publish.LeaseAuthority(space)
    lease = auth.acquire(tid, holder=writer, ttl=max(float(timeout) * 2.0, 120.0))
    if lease is None:
        led.release(tid)
        return None, "taken"
    return lease, None


def _publish_result(space, task, lease, output, lease_authority=None):
    """Publish saved task result at the storage boundary under the worker's fencing token."""
    import result_publish

    auth = lease_authority if lease_authority is not None else result_publish.LeaseAuthority(space)
    dest = prop(task, "result_path") or auth.default_result_path(task["id"])
    return auth.publish_text(
        task["id"], dest, str(output), holder=lease.holder, fencing_token=lease.fencing_token
    )


def _finish_task(space, task, led, tid, lease, output, timeout, out, hold, before_files, lease_authority=None):
    """Run acceptance check, publish result under fencing lease, commit deliverables, and update ledger."""
    import result_publish
    import taskrun_guards

    passed, why = check(space, task["check"], timeout) if task.get("check") else (True, "")
    if passed:
        try:
            out["result_path"] = str(_publish_result(space, task, lease, output, lease_authority=lease_authority))
        except result_publish.FencedPublishError as err:
            return hold(f"publication lease fenced: {err.reason}"), False
        taskrun_guards.record_and_commit_artifacts(space, task, before_files, out, prop)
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


def _classify_nonfinish(outcome, output, led, tid, out, hold, run_id=""):
    if outcome == "auth_failed":
        led.release(tid)
        return {**out, "outcome": "failed", "why": f"login failure: {str(output)[:300]}"}, "login"
    if outcome == "limit":
        if claim_backoff._parse_reset_at(str(output)):
            led.set(tid, attempt=f"quota-reset:{run_id}")
        return hold(f"usage limit: {str(output)[:300]}"), True
    return hold(f"outcome unknown: {str(output)[:300]}"), False


def one(space, task, writer, run_id, execute, is_person, timeout, guard, escaped, before_claim, today,
        overnight=True, online=False, lease_authority=None):
    """Run one task. Returns (what happened, stop the run?). Ownership and the cap-table refusal are read again
    after the claim: the sync pulls changes in while earlier tasks run (independent review, 13 December)."""
    tid, led, agent = task["id"], L.Ledger(space, writer), L.actor(writer)
    out = {"task": tid, "space": str(space), "title": task["title"]}
    if before_claim:
        before_claim(space)
    led.claim(tid)
    lease, rejected = _claim_and_lease(
        space, led, tid, writer, agent, today, overnight, timeout, online=online, lease_authority=lease_authority,
    )
    if rejected is not None:
        return {**out, "outcome": rejected}, False
    out["fencing_token"] = lease.fencing_token
    plan_only = not approved(L.load(space)[0], tid, is_person, agent, writer)
    token = guard(space)
    if token:
        token.update(writer=writer, is_person=is_person, same_agent=same_agent)
    import taskrun_guards

    before_files = taskrun_guards.snapshot_workspace(space)
    led.set(tid, attempt=run_id)  # recorded before the work: a crash from here on leaves it held
    lease_ctx = {"holder": lease.holder, "fencing_token": lease.fencing_token, "expires_at": lease.expires_at}
    try:
        with marked(f"{run_id}/{tid}") as left:
            outcome, output = execute(
                {**L.state_of(space)[0][tid], "space": str(space), "publication_lease": lease_ctx},
                plan_only, timeout,
            )
    except Exception as err:  # the process died, the executor raised: effects may have happened
        outcome, output = "unknown", f"{type(err).__name__}: {err}"
    if left:
        out["left_running_stopped"] = left
    out["plan_only"] = plan_only
    out["output"] = str(output)[-2000:]  # the agent's answer, its end kept: that is where it names its files
    moved = escaped(space, token)

    def hold(why):
        led.release(tid)  # the attempt stays set: the query skips it until a person clears it
        return {**out, "outcome": "held", "why": why}

    if moved:
        return {**hold("commits on main, on HEAD or a branch switch, outside the ledger: " + ", ".join(moved[:5])), "escaped": moved}, False
    if outcome != "finished":
        return _classify_nonfinish(outcome, output, led, tid, out, hold, run_id)
    if plan_only:
        led.set(tid, state="WAITING", attempt=None, plan=str(output)[:4000],
                waiting_for="approval: a person sets APPROVED_BY or assigns it to the agent, then NEXT"
                            + (" (approving one occurrence of a repeating task approves the ones after it)"
                               if task.get("series") else ""))
        led.release(tid)
        return {**out, "outcome": "plan"}, False
    return _finish_task(
        space, task, led, tid, lease, output, timeout, out, hold, before_files, lease_authority=lease_authority,
    )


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


# --- the run -----------------------------------------------------------------------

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


def _space_bucket_activity(rec, where, here, ids) -> bool:
    if any(t.get("space") == here for t in rec["tasks"]):
        return True
    for bucket in ("adopted", "plan_only", "refused", "deferred"):
        if any(where.get(i) == here for i in rec[bucket]):
            return True
    return any(i in ids or where.get(i) == here for i in rec["released"])


def _space_has_activity(rec, where, here, ids, problems) -> bool:
    flags = (rec["stopped"], here in rec["sat_out"], here in rec["not_synced"], problems)
    return any(flags) or _space_bucket_activity(rec, where, here, ids)


def _space_run_payload(rec, where, here, ids, problems) -> dict:
    buckets = {k: [i for i in rec[k] if where.get(i) == here] for k in ("adopted", "plan_only", "refused", "deferred")}
    return {
        "run": rec["run"], "started": rec["started"], "finished": rec["finished"], "stopped": rec["stopped"],
        "sat_out": here in rec["sat_out"], "why_sat_out": rec["why_sat_out"].get(here),
        "not_synced": here in rec["not_synced"], "problems": problems,
        "tasks": [t for t in rec["tasks"] if t.get("space") == here],
        **buckets,
        "released": [i for i in rec["released"] if i in ids or where.get(i) == here],
    }


def _write_space_record(space, writer, rec, where) -> None:
    here = str(space)
    try:
        problems, ids = (L.state_of(space)[1], set(L.state_of(space)[0])) if space.exists() else ([], set())
    except Exception as err:
        problems, ids = [f"{type(err).__name__}: {err}"], set()
    if _space_has_activity(rec, where, here, ids, problems):
        L.Log(space, writer).write("run", _space_run_payload(rec, where, here, ids, problems))


def one_locked(space, *args, **kwargs):
    """One task, holding the space's sync lock while it runs: no sync writes the checkout meanwhile (DIP-0051)."""
    import gitsync
    if not gitsync.out(space, "rev-parse", "--git-common-dir"):  # not a git checkout: no sync to keep out
        return one(space, *args, **kwargs)
    with gitsync.lock(space, wait=600):
        return one(space, *args, **kwargs)


def _run_batch(batch, live, writer, agent, rec, dirty, where, paused, execute, is_person, timeout,
               guard, escaped, before_claim, today, overnight, online, lease_authority_factory=None):
    import taskrun_guards

    gate = taskrun_guards.ResilienceGate()
    for idx, (space, task) in enumerate(batch):
        if space in dirty:
            continue
        why = paused(agent) or taskrun_guards.budget_exceeded(live, agent, today)
        if why:
            rec["stopped"] = why
            taskrun_guards.defer_remaining(rec, batch, idx)
            break
        if not gate.admit(task):
            rec.setdefault("deferred", []).append(task["id"])
            continue
        try:
            auth = lease_authority_factory(space) if lease_authority_factory else None
            result, stop = one_locked(space, task, writer, rec["run"], execute, is_person, timeout,
                                      guard, escaped, before_claim, today, overnight, online=online,
                                      lease_authority=auth)
        except Exception as err:
            result, stop = {"task": task["id"], "space": str(space), "title": task["title"],
                            "outcome": "error", "why": f"{type(err).__name__}: {err}"}, False
        gate.observe(result, stop)
        taskrun_guards.record_outcome(rec, dirty, where, space, task, result, stop, agent, now, held_marker, claim_backoff)
        if stop:
            taskrun_guards.defer_remaining(rec, batch, idx + 1)
            taskrun_guards.handle_stop(rec, agent, result, stop, claim_backoff)
            break


def run(spaces, writer, execute, limit=20, people=None, today=None, timeout=1800,
        sync=None, guard=guard, escaped=escaped, before_claim=None, online=True, paused=None, overnight=True,
        require_controls=False, morning=None, lease_authority_factory=None):
    """One run over `spaces`. Returns the whole run; each space's log gets the record of its own tasks.
    `overnight`: this is the overnight agent, which also takes on unassigned work and the old runner's tasks.
    `paused(agent)` says why nothing may start ('' when it may); asked before the run and before every task.
    `morning()` likewise: why nothing may start while the morning briefing runs on this machine."""
    agent = L.actor(writer)
    synced = []  # the spaces that synced: only their committed copies count, and only after the sync
    after_sync = []  # set once the spaces have synced: from then on a pod requires the carried copy
    owner_paused = paused or (lambda a: owners_pause(a, synced, require_controls and bool(after_sync)))
    morning = morning or (lambda: morning_busy(MORNING_RUN, lock=MORNING_LOCK))
    paused = lambda a: owner_paused(a) or morning()  # noqa: E731
    spaces = list(dict.fromkeys(Path(s) for s in spaces))  # a space named twice runs once
    today = today or now()[:10]
    sync = sync or (lambda space: not (lambda r: r["refused"] or r["problems"])(L.cycle(space, writer=writer)))
    is_person = safe(people or roster())
    rec = {"run": f"run-{uuid.uuid4().hex[:12]}", "started": now(), "tasks": [], "adopted": [], "plan_only": [],
           "sat_out": [], "why_sat_out": {}, "not_synced": [], "refused": [], "released": [], "deferred": [],
           "stopped": None}
    live, where, dirty = [], {}, set()
    seen, unique = {}, []
    for space in spaces:  # one checkout per repository: the second is left untouched, not even a record in it
        repo = repository(space)
        if repo in seen:
            rec["sat_out"].append(str(space))
            rec["why_sat_out"][str(space)] = f"another checkout of the same repository is in this run: {seen[repo]}"
        else:
            seen[repo] = str(space)
            unique.append(space)
    spaces = unique

    def write_records():
        rec["plan_only"].sort()
        rec["finished"] = now()
        if (str(rec["stopped"] or "").startswith(("paused by the owner", MORNING_BUSY)) and not rec["tasks"]
                and not rec["adopted"] and not rec["released"]):
            return  # a paused pod's run did nothing: no record to commit every 15 minutes (review of PR 508)
        for space in spaces:  # one record per active space (SYN-12); no empty bookkeeping on idle spaces
            _write_space_record(space, writer, rec, where)

    why = paused(agent)
    if not why:
        blocked, wait = claim_backoff.status(agent)
        why = f"waiting after a usage limit or a login failure: {wait}" if blocked else ""
    if why:  # nothing starts: no claim, no sync, no record (the same as `nightshift run` when paused)
        rec["stopped"] = why
        return rec
    if claim_backoff.probing(agent):  # the quiet interval is over: one task probes, not a batch
        limit = 1
    try:
        lock = one_run(writer)
        lock.__enter__()
    except BlockingIOError as err:
        rec["stopped"] = str(err)
        with refusals_path(writer).open("a") as h:
            h.write(f"{now()} {rec['run']} {', '.join(map(str, spaces))}: {err}\n")
        return rec
    import taskrun_guards
    try:
        with taskrun_guards.runner_actor(agent):
            try:
                for space in spaces:
                    try:
                        why = taskrun_guards.space_fault(space, git, held_marker, safe_to_sync, online)
                        ok = not why and sync(space)
                    except Exception as err:  # a space that cannot sync sits out; the others run
                        ok, why = False, f"sync failed: {type(err).__name__}: {err}"
                    if ok:
                        live.append(space)
                    else:
                        rec["sat_out"].append(str(space))
                        rec["why_sat_out"][str(space)] = why or "sync failed"
                synced.extend(live)
                after_sync.append(True)
                why = paused(agent)  # read again: the sync may have brought the owner's pause (or its absence)
                if why:
                    rec["stopped"] = why
                for space in live:
                    before_rel = len(rec["released"])
                    release_left_over(space, writer, rec)
                    where.update({tid: str(space) for tid in rec["released"][before_rel:]})
                    if not rec["stopped"]:
                        _release_quota_holds(space, writer, agent, overnight)
                        refused = []
                        taskrun_guards.bounce_missing_acceptance(
                            space, writer, agent, today, overnight, is_person, refused,
                            (readable, free, is_mine, tags_of, prop, approved, human_only_reason, fixes_itself),
                        )
                        rec["refused"] += refused
                        where.update({tid: str(space) for tid in refused})
                for space in live if overnight and not rec["stopped"] else []:  # the tag is enough: take on approved AI work, up to the limit
                    state, events = L.state_of(space)[0], L.load(space)[0]
                    mine = [t for t in readable(state, []) if is_mine(t, agent, overnight) and t["state"] in OPEN]
                    refused = []
                    for t in adoptable(state, events, today, is_person, refused)[:max(limit - len(mine), 0)]:
                        L.Ledger(space, writer).set(t["id"], assignee=agent)
                        rec["adopted"].append(t["id"])
                        where[t["id"]] = str(space)
                    rec["refused"] += refused
                    where.update({tid: str(space) for tid in refused})
                picked = []
                for space in live:
                    refused = []
                    picked += [(space, t) for t in query(L.state_of(space)[0], agent, today, refused, overnight)]
                    rec["refused"] += refused
                    where.update({tid: str(space) for tid in refused})
                if not rec["stopped"]:
                    picked = taskrun_guards.filter_by_intents(picked, tags_of, rec["refused"], where)
                    picked = taskrun_guards.filter_by_lanes(picked, agent, writer, tags_of, rec, where)
                    batch = taskrun_guards.prioritize(picked, PRIORITY)[:limit]
                    where.update({t["id"]: str(sp) for sp, t in batch})
                    _run_batch(batch, spaces, writer, agent, rec, dirty, where, paused, execute, is_person,
                               timeout, guard, escaped, before_claim, today, overnight, online,
                               lease_authority_factory=lease_authority_factory)
                for space in live:
                    here = str(space)
                    if (space / "org" / "nightshift.org").exists() or _space_has_activity(rec, where, here, set(), []):
                        print_view(space, agent, today, overnight)
            finally:
                for space in live:
                    why = "held for a person" if space in dirty else safe_to_sync(space, online)
                    if why:
                        rec["not_synced"].append(str(space))
                        rec["why_sat_out"].setdefault(str(space), why)
                write_records()
            for space in live:
                if str(space) in rec["not_synced"]:  # never push what a person has not seen
                    continue
                try:
                    sync(space)
                except Exception:
                    pass
    finally:
        lock.__exit__(None, None, None)
    return rec


# --- command line --------------------------------------------------------------------

def standin(task, plan_only, timeout):
    """The executor stand-in, for tests and a dry look."""
    return "finished", f"stand-in ran {task['title']!r} (plan only: {plan_only})"


def agent_executor(name, writer):
    """The real agent (lib/executors), through taskrun_agent. Its spend goes to the task's space log.
    Another agent's executor works under the agent's own name and in the task's space, so the executor's own guard
    runs a task only for the actor holding its claim (executors/base.py)."""
    import taskrun_agent
    from executors import get_executor
    return taskrun_agent.live(get_executor(name), str(taskrun_agent.ROOT), None,
                              spent=lambda s: L.Log(s.pop("space"), writer).write("spend", s),
                              actor=None if name == "claude-code" else L.actor(writer))


def claude_code(writer):
    return agent_executor("claude-code", writer)


#: The overnight agent's executors: only these (and only for the overnight agent's writer) take on unassigned work
#: and the old runner's tasks.
OVERNIGHT = ("standin", "claude-code")
#: Each starts the agent as a child of this process, so NIGHTSHIFT_RUN (the commit guard) and the executor's policy
#: settings reach every command it runs -- except the routes in GUARD_IN_GATEWAY, whose tools run in the gateway's
#: own server process, which this run's environment never reaches (independent review, 13 December). Such a route
#: carries the guard only in the gateway's own configuration (owner, 14 December: Data stays on his gateway and
#: subscription; fleet chart agents.<name>.gateway.env sets NIGHTSHIFT_RUN=1).
GUARD_IN_GATEWAY = ("openclaw-gateway",)
EXECUTORS = {"standin": lambda writer: standin,
             **{name: (lambda writer, name=name: agent_executor(name, writer))
                for name in ("claude-code", "hermes", "openclaw", *GUARD_IN_GATEWAY)}}
#: A stop that needs a person or a reset: the run fails, so the caller's status line and the job check say so.
FAILED_STOPS = ("usage limit", "login failure", "waiting after a usage limit", "the pause control cannot be read",
                "the owner's controls are not here", MORNING_HUNG)


def is_overnight_writer(writer):
    """The overnight agent: the old runner's own name, or another name of the same agent in the roster."""
    agent = L.actor(writer)
    return agent == OLD_RUNNER or same_agent(agent, OLD_RUNNER)


def switched_in(root):
    """The spaces on the task ledger under `root` (their marker says `taskledger`), in name order."""
    return [p for p in sorted(Path(root).glob("[0-9]*-*")) if p.is_dir() and L.switched(p)]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="taskrun", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--writer", default=os.environ.get("DATACORE_LEDGER_WRITER"), required=False)
    r.add_argument("--space", action="append", default=[])
    r.add_argument("--all-in", action="append", default=[], help="every space on the task ledger in this folder")
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--offline", action="store_true", help="do not sync (tests, a dry look)")
    r.add_argument("--executor", choices=sorted(EXECUTORS), required=True)
    r.add_argument("--today")
    r.add_argument("--require-controls", action="store_true",
                   help="an agent pod: refuse unless the owner's controls are carried into a space of the run")
    r.add_argument("--people", help="comma-separated actors counted as people (default: the identity roster)")
    a = ap.parse_args(argv)
    if not a.writer:
        print("a writer is required: --writer actor@machine or $DATACORE_LEDGER_WRITER", file=sys.stderr)
        return 1
    missing = [s for s in a.space + a.all_in if not Path(s).is_dir()]
    spaces = a.space + [str(p) for root in a.all_in for p in switched_in(root)]
    if missing or a.limit < 1 or not spaces:
        print(f"refused: {'no such space: ' + ', '.join(missing) if missing else '--limit must be at least 1' if a.limit < 1 else 'no space given or on the task ledger'}",
              file=sys.stderr)
        return 1
    people = set(a.people.split(",")).__contains__ if a.people else None
    rec = run(spaces, a.writer, EXECUTORS[a.executor](a.writer), limit=a.limit, today=a.today, people=people,
              sync=(lambda space: True) if a.offline else None, online=not a.offline,
              overnight=a.executor in OVERNIGHT and is_overnight_writer(a.writer),
              require_controls=a.require_controls)
    print(json.dumps(rec, indent=1))
    stopped = rec["stopped"] or ""
    return 2 if stopped.startswith("another run") else 3 if stopped.startswith(FAILED_STOPS) else 0


if __name__ == "__main__":
    raise SystemExit(main())
