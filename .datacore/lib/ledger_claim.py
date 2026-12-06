#!/usr/bin/env python3
"""Claim -> route -> execute -> complete. The consumer the action loop lacked.

Renamed from `ledger_dispatch` on 2026-08-15. "Dispatch" reads as sending work
OUT, which is the one thing this does not do -- creation lives in
`materialize()`, publication in `ledger_transport.converge`. This process only
ever pulls: it folds the log, claims what is addressed to it, runs it, and
records the result. Calling that dispatch cost real confusion about which half
of the loop was broken.

DIP-0038 built `materialize()` (proposals become ledger items) and `act()`
(items move between states). `briefing_materialize.py` then supplied the caller
for the first half. Nothing supplied the second: no process ever READ the
ledger and did the work, so every delegated item sat at status `created`
forever. Winston could propose; nobody could pick up.

This is that consumer, and deliberately the smallest one that closes the loop:

    fold the log -> take unclaimed items -> classify a route -> item.claim
    -> run it -> item.complete (or item.release on failure)

Three properties are the point, and each is checkable in the log afterwards:

  THE CLAIM IS RECORDED BEFORE THE WORK. `item.claim` is appended first, so a
  crash mid-execution leaves a claimed-but-incomplete item -- visible, and
  recoverable -- rather than work that happened with no trace that anyone
  started it.

  THE ROUTE IS RECORDED, NOT INFERRED LATER. Which agent family picked an item
  up is written into the claim payload. "The right agent picked it up" is then
  a question you answer by reading the ledger, not by trusting a log line.

  SIDE EFFECTS ARE NOT AUTO-RUN. An item carrying an `effects` tag is refused
  here even though it exists: `guarded_append` gates CREATION against a
  recorded grant, and creation-time gating says nothing about whether running
  it now, unattended, is wanted. Execution requires --execute; without it this
  plans and writes nothing.

Usage:
    ledger_claim.py --space DIR [--actor NAME] [--limit N] [--execute]
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import subprocess
from process_run import run as run_process
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from briefing.actions import act  # noqa: E402
from ledger.fold import fold  # noqa: E402
from ledger.log import EventLog, read_events, read_task_events  # noqa: E402
from ledger.policy import guarded_append, PolicyError, approval_payload_hash
from executors import get_executor  # noqa: E402
from ops_markers import AUTH_FAILURE_MARKERS  # noqa: E402

CLAIMABLE = "created"
# Three strikes. Enough for a transient network or rate-limit blip to clear,
# few enough that a genuinely unsatisfiable item stops within one hour of a
# 15-minute timer instead of running for days.
MAX_ATTEMPTS = 3

#: A check that exits this says: the agent's part is done and the rest is a
#: person's -- jobs/fix_check.py --stage merged on an OPEN pull request (the
#: owner merges, 2026-09-25). It is not a failed attempt: counted as one, a
#: finished repair was re-run and dead-lettered as "gave up" after three ticks
#: (NS-9, 2026-09-26). The item is released as `waiting_on_owner`, never
#: counted, and later ticks re-run only its CHECK until the owner has acted.
WAITING_ON_OWNER = 3
#: Release kinds that are not an attempt at the task (see the dead-letter count).
#: `usage_limit`: the model allowance ran out (W1) -- the budget, not the task.
#: A check that exits this says: nothing can be judged yet -- the repaired job
#: has not run since the repair (jobs/fix_check.py, OPS-18). Like waiting on the
#: owner: released as `waiting_on_job`, not counted, and later ticks re-run only
#: the CHECK. Until 2026-11-17 it was a failed attempt, so a good repair of a
#: daily job was dead-lettered within the hour, hours before the job ran again.
WAITING_ON_JOB = 4
NOT_JUDGED = (WAITING_ON_OWNER, WAITING_ON_JOB)
NOT_AN_ATTEMPT = ("infrastructure", "waiting_on_owner", "waiting_on_job", "usage_limit", "stale_claim")

#: How long this writer's own claim may sit before the next run releases it. A
#: run is bounded (the executor's limit plus the check's), so a claim older than
#: this is a run that died, not one still working. Until 2026-11-15 such an
#: item stayed claimed forever.
STALE_CLAIM_S = int(os.environ.get("DATACORE_STALE_CLAIM_S") or 3 * 3600)


def _task_text(title: str, payload: dict, last_error: str = "") -> str:
    """What the agent is told: the title, the item's body, the last failure.

    The prompt used to be the title alone. For a repair that is "Repair X:
    failing on box since ..." -- the job's real error, carried in the item's
    body by autofix, never reached the agent, and its retries saw only the
    check's one-line verdict (W1, 2026-10-23)."""
    body = str((payload or {}).get("body") or "").strip()
    parts = [title] + ([body] if body else [])
    # 2026-11-08: Winston's filings carry done_when and check, not a body, and
    # the doer never saw them: it learned the check only from a failed attempt.
    done_when = str((payload or {}).get("done_when") or "").strip()
    check = str((payload or {}).get("check") or "").strip()
    if done_when:
        parts.append(f"Done when: {done_when}")
    if check:
        parts.append("The result is accepted only if this check passes, run from the root of "
                     "this space on your committed work (paths in it are relative to that root; "
                     f"commit the result):\n{check}")
    if last_error:
        parts.append(f"The previous attempt failed: {last_error[:600]}")
    return "\n\n".join(parts)


def _publish_claim(space: Path) -> str:
    """Publish the claim before the work starts. "published", "skipped" or "failed"; never raises.

    The claim used to leave this machine only with the converge after the work,
    so for the whole run the owner's watcher saw no claim and the 15-minute
    "not picked up" (AGT-14) fired on requests being worked (2026-11-08)."""
    try:
        r = subprocess.run(["git", "-C", str(space), "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0 or not (r.stdout or "").strip():
            return "skipped"
        transport = Path(__file__).resolve().parent / "ledger_transport.py"
        r = subprocess.run([sys.executable, str(transport), "converge", "--space", str(space)],
                           capture_output=True, text=True, timeout=180)
        return "published" if r.returncode == 0 else "failed"
    except Exception:  # noqa: BLE001 -- publishing early is a courtesy; the run converges at the end
        return "failed"


def _outcome(payload: dict, outcome: str, detail: str = "", actor: str = "") -> None:
    """A repair item's outcome becomes a learning candidate (autofix). Never raises."""
    if not ((payload or {}).get("autofix") or str((payload or {}).get("id", "")).startswith("autofix")):
        return
    try:
        from jobs.autofix import record_outcome
        record_outcome(payload, outcome, detail, actor=actor)
    except Exception:  # noqa: BLE001
        pass


TIMEOUT = 600

# Phrases that mean the agent declined or was prevented, in a run that exits 0
# with a long, confident-looking explanation. Checked against the START of the
# output only: a task ABOUT blocked work ("summarise why the deploy is
# blocked") legitimately contains these words further down.
REFUSAL_MARKERS = (
    "i can't complete",
    "i cannot complete",
    "i'm unable to",
    "i am unable to",
    "cannot proceed",
    "what's blocking it",
    "blocks every tool call",
)

# Route -> how the executing agent should be framed. Kept deliberately thin:
# the nightshift classifier already owns route SELECTION, and duplicating its
# taxonomy here is how two routers drift into disagreeing about the same task.
ROUTE_FRAMING = {
    "dev": "You are a careful software engineer. Investigate and report.",
    "research": "You are a research assistant. Find and summarise what is known.",
    "strategic": "You are a project manager. Assess status, blockers and next step.",
    "trading": "You are a trading analyst. Report position and risk facts only.",
    # Every framing above investigates; a delegated action needs one that acts
    # (Data reported on an approved post instead of posting it, 2026-10-27).
    "do": ("You are carrying out a task assigned to you. Do exactly what it says, using the "
           "commands it names, once. Then say what you did and the result, or the exact "
           "error if a step failed. Do nothing beyond the task."),
}
DEFAULT_ROUTE = "research"


def _start_time_reached(not_before) -> bool:
    """True when an item has no start time or it has passed; False when it is
    still ahead or cannot be read (held rather than run early)."""
    if not not_before:
        return True
    from datetime import datetime, timezone
    try:
        start = datetime.fromisoformat(str(not_before))
    except ValueError:
        return False
    if start.tzinfo is None:
        return False
    return datetime.now(timezone.utc) >= start


def classify_route(text: str) -> tuple[str, str]:
    """(route, reason). Reuses the nightshift classifier's heuristics when it
    is importable, so there is ONE routing taxonomy rather than a second one
    invented here. Falls back to the default route if the module is absent --
    a missing classifier must not stop the loop, only make it less specific."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules" / "nightshift" / "lib"))
        from classifier import HEURISTIC_PATTERNS  # type: ignore
    except Exception:  # noqa: BLE001
        return DEFAULT_ROUTE, "classifier unavailable; default route"
    for pattern, route, why in HEURISTIC_PATTERNS:
        if pattern.search(text):
            return route, f"heuristic: {why}"
    return DEFAULT_ROUTE, "no heuristic matched; default route"


def _code_outside_space(payload: dict, space: Path) -> str:
    """Non-empty refusal reason when a dev item's code_root is outside the space.

    morning_repair.delegate() stamps unit and v2 findings with the root install
    path as code_root. When the claim job runs in a sub-space (e.g., 2-datacore)
    that path falls outside; claiming would succeed but the agent cannot reach the
    files it needs to fix -- it will always report "not repairable from this sandbox"
    (L4 audit, 2026-10-17). Refuse here before spending a model call on work that
    cannot succeed.
    """
    code_root = (payload or {}).get("code_root")
    if not code_root:
        return ""
    try:
        Path(code_root).resolve().relative_to(space.resolve())
        return ""
    except ValueError:
        return f"code lives at {code_root!r}, outside this checkout ({space})"


def _declared_mode(actor: str) -> str | None:
    """The principal's `permission_mode` in principals.yaml, or None."""
    try:
        from actor_identity import principal_of
        return (principal_of(str(actor))[1] or {}).get("permission_mode")
    except Exception:  # noqa: BLE001 -- an unknown actor gets the safe default
        return None


def _check_failed_release(item_id: str, actor: str, sha: str, check_why: str, check: str, detail: str) -> dict:
    """The release written when a check fails. `doer_said` keeps the end of the
    doer's own answer: the reason the owner needs ("no record of the outage, so
    writing it would mean inventing it") is not in the check's error."""
    p = {"id": item_id, "owner": actor, "artifact_commit": sha,
         "error": f"check failed: {check_why or check}"[:1000]}
    words = (detail or "").strip()
    if words:
        p["doer_said"] = words[-500:]
    return p


def run_task(title: str, route: str, cwd: Path, item_id: str = "", hops: int = 0, actor: str = "") -> tuple[bool, str, dict]:
    """Execute one item. Returns (ok, detail).

    Runs through the executors registry (.datacore/lib/executors) rather than
    shelling out to a runtime this module picks itself. An earlier version of
    this file probed for `openclaw`/`hermes`/`claude` binaries by hand, which
    duplicated an abstraction that already existed AND skipped what it gives
    you: per-adapter cost accounting, schema contracts, and a `run()` that
    never raises. Which adapter runs is configuration ($DATACORE_EXECUTOR),
    not a guess made here -- so a machine with two runtimes installed uses the
    one its operator chose instead of whichever the probe happened to try first.
    """
    framing = ROUTE_FRAMING.get(route, ROUTE_FRAMING[DEFAULT_ROUTE])
    prompt = f"{framing}\n\nTask: {title}\n\nBe brief. Report what you found. If you change files, commit only your task changes; preserve unrelated staged and working-tree changes."

    import time as _time
    meta: dict = {}
    try:
        ex = get_executor()
    except ValueError as exc:               # unknown $DATACORE_EXECUTOR
        return False, str(exc), meta

    # cwd is passed, not assumed. The agent must work in the space it was
    # dispatched for -- `acceptEdits` is scoped to the working directory, so a
    # missing cwd turns every write into a denied out-of-scope write. The
    # guard-bypass env is set by the adapter that spawns the process, rather
    # than by mutating this process's os.environ and hoping it is inherited.
    # The principal's own limits, as cadence_run sets them: the policy guard
    # judges tool calls for THIS principal, and a principal declared `bypass`
    # (Miles) runs claude with bypassPermissions -- acceptEdits refuses every
    # Bash step that needs approval, so a claimed item that runs a script
    # could never pass (2026-11-09 claim-pass findings, item 1). The guard
    # hook still refuses the principal's never-effects.
    # Set for this call only and restored after, so one item's principal never
    # carries over to the next item, or into anything else in the process.
    _env_keys = ("DATACORE_POLICY_PRINCIPAL", "DATACORE_CLAUDE_PERMISSION_MODE")
    _saved = {k: os.environ.get(k) for k in _env_keys}
    if actor:
        os.environ["DATACORE_POLICY_PRINCIPAL"] = actor
        os.environ["DATACORE_CLAUDE_PERMISSION_MODE"] = (
            "bypassPermissions" if _declared_mode(actor) == "bypass" else "acceptEdits")
    started = _time.monotonic()
    # space and item travel with the call so the spend event lands in a log
    # that gets folded, under the declared actor, linked to what incurred it.
    try:
        res = ex.run(prompt, timeout_s=TIMEOUT, cwd=cwd, space=cwd, item=item_id, actor=actor or None)
    finally:
        for k, v in _saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    # Recorded for EVERY outcome, not just success: a failure that cost real
    # money is exactly the one worth being able to add up later.
    meta = {"executor": ex.name,
            "model": res.model,
            "cost_cents": res.cost_cents,
            "duration_s": round(_time.monotonic() - started, 1)}
    if res.error:
        return False, f"{ex.name}: {res.error[:250]}", meta

    out = (res.text or "").strip()
    if not out:
        return False, f"{ex.name} returned no output", meta

    combined = out.lower()[:400]
    marker = next((m for m in AUTH_FAILURE_MARKERS if m in combined), None)
    if marker:
        return False, f"{ex.name} auth rejected ({marker!r}): {out[:200]}", meta
    return True, out, meta


def _journal(space: Path, actor: str, lines: list[str]) -> None:
    """Append this run's outcomes to the space journal. Never raises.

    WHY THE WORKER WRITES THIS AND NOT THE AGENT.

    After a 15-item unattended run, Data had journal entries and Miles and Tris
    had none -- because Data's runtime happens to journal on its own and the
    other two do not. Ten completed tasks left no narrative trace at all, so a
    human reading the journal would conclude nothing happened on two of three
    hosts while the ledger proved otherwise.

    Asking each agent to journal in its prompt was the obvious fix and is the
    wrong one: it makes the record depend on the agent's own account, and this
    system already learned that agent prose is not evidence -- `_isolated_check`
    exists because two attempts at trusting self-reports passed failures as
    DONE. A record that can be forgotten or embellished is not a record.

    So this is DERIVED bookkeeping: written from events already committed,
    identical in form for every agent and every runtime, and impossible to
    fabricate because nothing here is reported -- it is all read back from what
    just happened. The reflective layer (what was learned) is a separate
    concern and deliberately not attempted here.
    """
    if not lines:
        return
    try:
        import datetime
        day = datetime.date.today().isoformat()
        jdir = space / "journal"
        if not jdir.is_dir():                     # some spaces use notes/journals
            alt = space / "notes" / "journals"
            jdir = alt if alt.is_dir() else jdir
        jdir.mkdir(parents=True, exist_ok=True)
        path = jdir / f"{day}.md"
        stamp = datetime.datetime.now().strftime("%H:%M")
        body = [f"\n## {actor} — {stamp} — ledger claim run\n"]
        body += [f"- {ln}" for ln in lines]
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(body) + "\n")
        # AND COMMIT IT, because this function writes into the very tree
        # `_artifact_tree_clean` insists is clean. An uncommitted journal is a
        # dirty path that is neither a ledger append nor the agent's artifact,
        # so the NEXT run in this space fails every check closed -- "commit task
        # changes before artifact verification" -- about a file the dispatcher
        # itself left there. Until an hourly converge autosaved it, a space
        # could not complete a delegated item twice in a row.
        #
        # The actor's events file (claim + release written this run) is included
        # in the SAME commit. Without this the run leaves two records: the
        # journal commit and a later autosave commit for the uncommitted events.
        # Only the events file for this actor is staged -- never `git add -A`,
        # which would sweep up unverified agent artifacts.
        # Only when it exists: `git add` with a pathspec that matches nothing
        # stages NOTHING, so a run that wrote no event left its journal
        # uncommitted too (the dirty tree this commit exists to prevent).
        events_path = space / ".datacore" / "events" / f"{actor}.jsonl"
        staged = [str(path)] + ([str(events_path)] if events_path.exists() else [])
        subprocess.run(["git", "-C", str(space), "add", "--", *staged],
                       capture_output=True, timeout=60)
        subprocess.run(["git", "-C", str(space), "commit", "-q", "-m",
                        f"journal: {actor} ledger claim run"],
                       capture_output=True, timeout=60)
    except Exception:  # noqa: BLE001 -- a journal failure must not fail the work
        pass


#: Failure text that means "this host could not run ANYTHING", as opposed to
#: "this task did not work". The distinction decides whether an item counts
#: down towards being dead-lettered, so it is kept narrow and literal: every
#: marker below is produced by the executor layer itself, never by a task.
#:
#: "timed out after" IS NOT ONE (2026-11-04). A run that hits the timeout reached
#: the model and spent ten minutes of it, so it is an attempt. Listing it let one
#: repair item run 14 times and helped burn $29 of credit in 8 hours on 2026-11-03.
INFRASTRUCTURE_MARKERS = (
    "binary not found",
    "not installed",
    "unknown executor",
    "auth rejected",
    "returned no output",
    "returned an invalid result",
    "execution failed (exit",
    "incomplete provider result",   # hermes_oneshot: the model never answered (OPS-18)
)


def _infrastructure_failure(detail: str) -> bool:
    low = (detail or "").lower()
    return any(marker in low for marker in INFRASTRUCTURE_MARKERS)


def _commit_result(space: Path, item_id: str, baseline: dict | None = None) -> tuple[bool, str]:
    """Record whatever this execution produced, so the check has something to read.

    COMPLETION USED TO DEPEND ON THE AGENT REMEMBERING TO COMMIT. The prompt
    asks it to; `_isolated_check` requires it, because a pass must mean
    something durable anyone can verify later from the sha. Measured 2026-09-18
    across two hosts and two runtimes: the agents computed the right answer
    (216, exactly correct) every time and committed it none of the time, so
    every delegated item failed a check its work had actually satisfied. A
    mechanical step that decides whether correct work counts is not something
    to leave to model compliance.

    This does not weaken the guarantee, because COMMITTING IS NOT VERIFYING.
    The check still runs afterwards, in an isolated worktree, and it still
    decides. What changes is only that the evidence exists to be checked.

    ATTRIBUTION is what makes it safe. `baseline` is what was already
    uncommitted before the agent ran (`_dirty_snapshot`): a path in it that is
    unchanged belongs to another writer and is left exactly as it is; a path
    not in it was produced by THIS execution and is committed. A path that was
    already dirty AND changed during the run holds two writers' edits that
    cannot be told apart, so nothing is committed and the reason names it.
    (Until 2026-11-15 the dispatcher refused to start unless the whole tree was
    clean, and then swept every dirty path into the result.)

    Ledger logs are left alone. They are appends, `_artifact_tree_clean`
    already excludes them, and the transport publishes them on its own terms.
    """
    rc, staged, _ = _git_out(space, "status", "--porcelain", "-uall")
    if rc != 0:
        return False, "the working tree could not be read"
    baseline = baseline or {}
    root = _repo_root(space)
    paths, mixed = [], []
    for line in staged.splitlines():
        name = line[3:].strip().strip('"')
        if " -> " in name:                    # a rename: the new path is the artifact
            name = name.split(" -> ", 1)[1].strip().strip('"')
        if not name or _is_ledger_path(space, root, name):
            continue
        if name in baseline:
            if root is not None and _file_sig(root / name) != baseline[name]:
                mixed.append(name)
            continue                          # another writer's, untouched: not ours to commit
        paths.append(name)
    if mixed:
        return False, ("the agent changed " + ", ".join(sorted(mixed)[:4]) + ", which already held "
                       "another writer's uncommitted change; the two cannot be told apart, so "
                       "nothing was committed")
    if not paths:
        return True, ""                       # the agent committed, or produced nothing
    rc, _, err = _git_out(space, "add", "--", *paths)
    if rc != 0:
        return False, f"git add refused: {err.strip()[:200]}"
    rc, _, err = _git_out(space, "commit", "-q", "-m",
                          f"result: {item_id}", "--", *paths)
    if rc != 0:
        # A pre-commit hook refusing (DIP-0015 structure, a boundary scan) is
        # the interesting case and the one that reads as a mystery otherwise:
        # the artifact stays uncommitted, the check fails closed, and the
        # message blames the agent. Say what actually refused.
        _git_out(space, "reset", "-q", "HEAD", "--", *paths)
        return False, f"commit refused: {err.strip()[-300:]}"
    return True, ""


def _git_out(space: Path, *args: str) -> tuple[int, str, str]:
    p = subprocess.run(["git", "-C", str(space), *args],
                       capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout or "", p.stderr or ""


def _repo_root(space) -> Path | None:
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=space, capture_output=True, text=True)
    return None if root.returncode else Path(root.stdout.strip()).resolve()


# THE LIVE CHECKOUT IS NOT THE AGENT'S TO MOVE. 2026-11-28, Miles on dayshift:
# a repair run checked out its own branch in ~/Data (told to open a pull
# request, it branched where it stood) and left it there. Off main, every later
# pull failed and Miles silently stopped receiving updates. The branch and its
# commits are the agent's work and stay; the checkout goes back to the branch
# the run found it on. Uncommitted tracked changes are never moved or
# discarded: that checkout is left as it is and the run asks for attention.
def _checkout_snapshot(space) -> dict[Path, str]:
    import os
    repos = {_repo_root(space)}
    code = Path(os.environ.get("DATACORE_ROOT") or Path(__file__).resolve().parents[2])
    if (code / ".git").exists():
        repos.add(_repo_root(code))
    snap = {}
    for repo in repos - {None}:
        rc, branch, _ = _git_out(repo, "symbolic-ref", "--short", "-q", "HEAD")
        branch = branch.strip()
        if rc == 0 and branch:
            snap[repo] = branch
    return snap


def _put_checkouts_back(snap: dict[Path, str]) -> list[str]:
    """Return the checkouts that could not be put back, each with why."""
    left = []
    for repo, branch in snap.items():
        rc, now, _ = _git_out(repo, "symbolic-ref", "--short", "-q", "HEAD")
        now = now.strip()
        if rc == 0 and now == branch:
            continue
        now = now or "a detached HEAD"
        _, dirty, _ = _git_out(repo, "status", "--porcelain", "--untracked-files=no")
        if dirty.strip():
            left.append(f"{repo.name} left on {now} (not {branch}): it has uncommitted changes")
            continue
        rc, _, err = _git_out(repo, "checkout", "-q", branch)
        if rc:
            left.append(f"{repo.name} left on {now} (not {branch}): {err.strip()[:120]}")
        else:
            print(f"         (put {repo.name} back on {branch}; the agent had left it on {now})")
    return left


def _ledger_prefixes(space, root: Path) -> tuple[str, ...] | None:
    try:
        rel = Path(space).resolve().relative_to(root)
    except ValueError:
        return None
    return tuple((rel / ".datacore" / d).as_posix() + "/" for d in ("events", "telemetry"))


def _is_ledger_path(space, root: Path | None, name: str) -> bool:
    """An append-only ledger record (event or telemetry log, or its lock): written
    by the writers themselves, never the agent's artifact."""
    prefixes = _ledger_prefixes(space, root) if root is not None else None
    if prefixes is None:
        return "/.datacore/events/" in f"/{name}"
    # The writer's runtime state (sequence marks, locks) is written by the loop
    # itself on every append. A real space ignores it; one that does not must
    # still never see it as an artifact or as another writer's work.
    state = prefixes[0][: -len("events/")] + "state/"
    if name.startswith(state):
        return True
    return any(name.startswith(pre) and "/" not in name[len(pre):]
               and (name.endswith(".jsonl") or name.endswith(".lock")) for pre in prefixes)


def _file_sig(path: Path) -> str:
    """A content signature for attribution: the bytes, or that the path is gone."""
    import hashlib
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()
    except IsADirectoryError:
        return "dir"
    except OSError:
        return "gone"


def _uncommitted(space) -> tuple[Path, list[str]] | None:
    """(repo root, every path that differs from HEAD or is untracked), ledger
    records excluded; None when the tree cannot be read."""
    root = _repo_root(space)
    if root is None or _ledger_prefixes(space, root) is None:
        return None
    paths = []
    for command in (["git", "diff", "--name-only", "-z", "HEAD"],
                    ["git", "ls-files", "--others", "--exclude-standard", "-z"]):
        result = subprocess.run(command, cwd=root, capture_output=True)
        if result.returncode:
            return None
        paths.extend(os.fsdecode(name) for name in result.stdout.split(b"\0") if name)
    return root, [name for name in paths if not _is_ledger_path(space, root, name)]


def _dirty_snapshot(space) -> dict | None:
    """{path: content signature} of what is uncommitted right now, or None when
    the tree cannot be read. Taken before an agent runs, it is the line between
    another writer's work in progress and what this run produced."""
    found = _uncommitted(space)
    if found is None:
        return None
    root, paths = found
    return {name: _file_sig(root / name) for name in sorted(set(paths))}


def _artifact_tree_clean(space, offenders: list | None = None, baseline: dict | None = None):
    """Only ledger append records -- and what `baseline` says was already
    uncommitted, unchanged -- may differ from the checked commit.

    `offenders`, when given, is filled with the paths that made this False, so
    the caller can NAME them. It said only "commit task changes", which points
    at the agent -- and on 2026-09-18 the real cause was a DIP-0015 structure
    hook refusing a top-level `drill/` directory, so the agent's commit could
    never have succeeded and no amount of retrying would have helped. A refusal
    that describes the wrong cause costs more than one that says nothing.

    The event logs and the telemetry logs (plan phase C) are both append-only
    ledger records, written by the writers themselves -- the verifier's own
    writer appends telemetry continuously, so refusing it meant no check ever
    ran in that copy (2026-11-06). Neither is the agent's artifact.
    """
    found = _uncommitted(space)
    if found is None:
        return False
    root, paths = found
    baseline = baseline or {}
    bad = [name for name in paths
           if not (name in baseline and _file_sig(root / name) == baseline[name])]
    if offenders is not None:
        offenders.extend(bad)
    return not bad


def _isolated_check(space: Path, check: str) -> tuple[bool, str]:
    """(passed, sha) -- see _isolated_check_rc, which this answers for."""
    rc, sha = _isolated_check_rc(space, check)
    return rc == 0, sha


#: How long one check may run before it is stopped and reported as timed out.
CHECK_TIMEOUT_S = 120


def _isolated_check_rc(space: Path, check: str) -> tuple[int, str]:
    """(status, sha) -- see _isolated_check_explained, which this answers for."""
    rc, sha, _why = _isolated_check_explained(space, check)
    return rc, sha


def _isolated_check_explained(space: Path, check: str, baseline: dict | None = None) -> tuple[int, str, str]:
    """Check a fresh worktree of the committed result, not the agent's directory.

    Returns (status, sha, why): 0 passed, WAITING_ON_OWNER when the check said
    so (under the same isolation conditions as a pass), 1 for anything else.
    `why` is "" on a pass, otherwise one plain sentence (check_diagnosis) naming
    the repository and commit the check ran in, the command, and the most likely
    cause. ERRORS SAY WHAT THEY ARE (owner, 2026-10-02): the raw line "can't open
    file '/tmp/check-xxxx/verify/.datacore/lib/jobs/fix_check.py'" named neither
    the repository nor the reason, and was read as "an old snapshot" when the copy
    was of a different repository that has no .datacore/lib at all.

    What this DOES buy, and it is worth having:

      The artifact must be COMMITTED to be checkable, so a pass means something
      durable that anyone can verify later from the sha — not a fact about one
      machine's /tmp that disappears on reboot. This is what makes the
      `artifact_commit` sequencing meaningful.

      Checks cannot quietly depend on machine-local state.

    What it does NOT buy, stated plainly because an earlier version of this
    claimed otherwise: **it does not prevent a fabricated artifact.** Measured —
    an "agent" that writes `faked` into proof.txt without doing the work still
    passes `test -s proof.txt` here, because committing the agent's output is
    precisely what isolation does, and for a file-producing task producing the
    file IS the work.

    The defence against fabrication is CHECK STRENGTH, not isolation:

        test -s proof.txt              passes on "faked"   <- asserts existence
        grep -qx verified proof.txt    fails on "faked"    <- asserts content

    So a check must assert the OUTCOME, never merely that something appeared. A
    check that only tests existence is a check an agent satisfies by touching a
    file, and no amount of sandboxing repairs that.

    A worktree that cannot be created fails CLOSED. An isolation mechanism that
    silently degrades to the unisolated path is worse than none: it reports the
    same green.
    """
    import tempfile
    from check_diagnosis import describe_repo, diagnose

    def fail(why: str, sha: str = "") -> tuple[int, str, str]:
        print(f"         -> {why}")
        return 1, sha, why

    # The check reads the COMMITTED result in a fresh worktree. `baseline` is
    # what the caller knows was uncommitted before the work (another writer's):
    # that is ignored. With none given, any uncommitted path fails closed -- an
    # uncommitted result must never be "verified" against the old HEAD.
    dirty: list[str] = []
    if not _artifact_tree_clean(space, dirty, baseline):
        return fail(f"check FAILED CLOSED in {describe_repo(space)}: commit task changes before "
                    "artifact verification; existing index and files preserved"
                    + (f" (uncommitted: {', '.join(sorted(dirty)[:4])})" if dirty else ""))
    rc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=space,
                        capture_output=True, text=True)
    if rc.returncode != 0:
        return fail(f"check FAILED CLOSED: cannot resolve HEAD of {space} for isolation "
                    f"({(rc.stderr or '').strip()[:120]})")
    head = rc.stdout.strip()
    with tempfile.TemporaryDirectory(prefix="check-") as tmp:
        wt = Path(tmp) / "verify"
        add = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(wt), head],
                             cwd=space, capture_output=True, text=True)
        if add.returncode != 0:
            return fail(f"check FAILED CLOSED: could not make an isolated copy of "
                        f"{describe_repo(space, head)} ({(add.stderr or '').strip()[:160]})", head)
        try:
            # THE CHECK'S OWN STDERR IS THE DIAGNOSIS, and it was thrown away.
            # A check runs against the COMMITTED tree, so every input it reads
            # must be committed too -- and in a Phase 1 space `next_actions.org`
            # is generated and gitignored, so a check that reads it fails with
            # "No such file or directory" no matter what the agent does.
            # Reported as "check failed" alone, that is indistinguishable from
            # a wrong answer, and it cost a full live round to tell apart.
            #
            # And the stderr alone is not enough: it names a /tmp path, not the
            # repository the copy is of, the commit, or why the file is absent.
            # check_diagnosis says all of that in one sentence. It decodes the
            # output defensively: without `text=True` these are BYTES, and a
            # diagnostic that crashes mid-dispatch leaves the item claimed with
            # no completion -- worse than no diagnostic.
            try:
                proc = run_process(check, shell=True, cwd=str(wt),
                                   capture_output=True, timeout=CHECK_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                return fail(diagnose(cmd=check, rc=None, cwd=wt, repo=space, sha=head,
                                     timed_out=CHECK_TIMEOUT_S), head)
            why = ""
            if proc.returncode not in (0, *NOT_JUDGED):
                # WAITING's own words are printed by the caller's WAITING line.
                why = diagnose(cmd=check, rc=proc.returncode, cwd=wt, repo=space, sha=head,
                               stderr=proc.stderr, stdout=proc.stdout)
            current = subprocess.run(["git", "rev-parse", "HEAD"], cwd=space, capture_output=True, text=True)
            intact = current.returncode == 0 and current.stdout.strip() == head and _artifact_tree_clean(space, None, baseline)
            if intact and proc.returncode in (0, *NOT_JUDGED):
                return proc.returncode, head, ""
            if not why:
                why = (f"the check passed, but {describe_repo(space)} moved or gained uncommitted "
                       f"changes while it ran (HEAD was {head[:10]}), so the pass cannot be trusted")
            return fail(why, head)
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                           cwd=space, capture_output=True)


REQUIRED_THEN = ("id", "title", "assignee", "check")


def chain_follow_up(space: Path, actor: str, payload: dict) -> tuple[bool, str]:
    """Create the follow-up an item carries in `then`, once it has completed.

    A two-stage repair (autofix, 2026-09-22): the repairer merges a fix from
    its own host, and the failing host's principal pulls and verifies there.
    The second item is written by the loop that completed the first, under
    the completing actor, addressed to the follower -- so the hand-off is in
    the ledger, not in an agent's prose, and the same claim rules apply to it.
    """
    then = payload.get("then")
    if not isinstance(then, dict):
        return False, ""
    missing = [k for k in REQUIRED_THEN if not then.get(k)]
    if missing:
        return False, f"follow-up not created: `then` lacks {', '.join(missing)}"
    # One hop deeper than the item that carried it, whatever `then` says: the
    # delegation limit in claim_gate is only as sound as this count, and a
    # `then` written by the parent's creator is not the chain's own record.
    # (Lean: DatacoreSpec.LedgerPolicy.Hops.follow_up_passes_floor.)
    from claim_gate import recorded_hops
    try:
        guarded_append(EventLog(space, actor), "item.create",
                       {**then, "requested_by": actor, "after": payload.get("id"),
                        "hops": recorded_hops(payload) + 1})
    except PolicyError as exc:
        return False, f"follow-up refused by the gate: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"follow-up not created: {type(exc).__name__}: {exc}"
    return True, f"CHAINED  {then['id']} -> {then['assignee']}"


#: `main(transport=...)` default: the hub DATACORE_HUB_URL / DATACORE_HUB_TOKEN_ID name.
_FROM_ENV = object()


@dataclass
class Plan:
    """What one dispatcher may take from one fold, and everything it may not, by reason."""
    ready: list
    exhausted: list
    later: list
    mirrored: int
    ambiguous: list
    addressed: list
    siblings: list
    unaddressed: list
    left_to_runner: list
    attempts: dict
    last_error: dict
    waiting: set
    mine: str | None


def plan(state, events, actor: str, runner: str | None = None) -> Plan:
    """The dispatch rules, shared by the claim loop and a named runner (phase E).

    Pure: reads the fold and the admitted events, writes nothing. `runner=None`
    is the claim loop (items that name no runner); a runner name gives that
    runner's items. Either way the same addressing, mirror, attempt and
    start-time rules apply.
    """
    claimable = [i for i in state.items.values() if i.status == CLAIMABLE]

    # A TASK BECOMES A DELEGATION WHEN IT IS ASSIGNED (owner, 2026-11-15) --
    # at creation or any time later. The owner's backlog is not a queue: an org
    # task with no assignee is never dispatched, and is counted, not listed
    # (one space held 343 of them when this filter was first written).
    #
    # Until 2026-11-15 this dropped EVERY item that came from an org file (its
    # payload carries the `org` block genesis writes), assigned or not, so a
    # task added the normal way could never reach an agent, and the GTD spec's
    # way of assigning (`:ASSIGNEE:`) had no effect. Assignment is the
    # discriminator now, the same one every later rule below already uses.
    from ledger.genesis import is_backlog
    pending = [i for i in claimable if not is_backlog(i.payload)]
    mirrored = len(claimable) - len(pending)

    # ADDRESSED WORK GOES TO ITS ADDRESSEE. `item.claim` is an append, not a
    # lock: every dispatcher folds its OWN copy of the log, so a claim written
    # on one machine does not exist on another until it converges. Two
    # dispatchers watching one space therefore both see `created` and both
    # claim legitimately -- item 929eb69d6b was claimed AND completed by both
    # winston and miles, two models, two costs, one task. The answers happened
    # to agree, which is the hardest kind of duplication to notice.
    #
    # An `assignee` in the payload makes the race impossible instead of
    # unlikely: a dispatcher simply declines what is addressed to someone else.
    # This is cheaper and stricter than a claim-lease, which would still be
    # racy across an eventually-consistent log.
    #
    # WHO COUNTS AS THE ADDRESSEE is the EXACT writer named (owner decision L4,
    # 2026-09-23): `actor_identity.dispatchable_by`. It used to be
    # `addressed_to`, the gate's rule, which accepts any writer of the
    # assignee's principal -- and the policy lock is per host, so `miles` on
    # one host and `nightshift` on another both claimed one item on their own
    # copies of the log and both ran it (Lean: Dispatch.cross_host_race). An
    # assignee naming only a principal is dispatched only when that principal
    # has exactly one writer. Everything this skips is COUNTED AND NAMED below,
    # never silently declined: an item addressed to a sibling writer of this
    # principal waits for that writer's dispatcher, and an ambiguous principal
    # waits for its delegator to name one writer.
    from actor_identity import dispatch_ambiguity, dispatchable_by, principal_of
    ambiguous = [i for i in pending if dispatch_ambiguity((i.payload or {}).get("assignee"))]
    pending = [i for i in pending if i not in ambiguous]
    addressed = [i for i in pending
                 if not dispatchable_by(actor, (i.payload or {}).get("assignee"))]
    pending = [i for i in pending if i not in addressed]
    mine = principal_of(actor)[0]
    siblings = [i for i in addressed if mine is not None
                and principal_of(str((i.payload or {}).get("assignee")))[0] == mine]
    addressed = [i for i in addressed if i not in siblings]

    # AND AN ITEM ADDRESSED TO NOBODY IS NOT DISPATCHED AT ALL. This used to
    # stay open to whoever got there first, kept because changing it would
    # change the meaning of work already in flight -- but first-come is the
    # race above, not a mitigation of it, and the 2026-09-18 drill reproduced
    # it: both hosts claim, both run the model, the loser's `item.complete`
    # folds to "no-op (already claimed)" and its answer is discarded. Two
    # costs, one result, no error anywhere.
    #
    # Refused rather than auto-addressed: choosing who does the work is the
    # delegator's call, and a dispatcher that picked for itself would be
    # answering the question the assignee field exists to ask. Counted and
    # named in the summary so an unaddressed item is a visible queue instead
    # of the silent skip this filter would otherwise be. Measured before the
    # change: no space had one.
    unaddressed = [i for i in pending if not (i.payload or {}).get("assignee")]
    pending = [i for i in pending if i not in unaddressed]

    # ONE ROUTE, ONE EXECUTOR PER ITEM (plan 2026-10-31, phase E). An item that
    # names a `runner` belongs to that runner -- "nightshift" is Miles's hourly
    # run, which executes a task spec through its own pipeline -- and the claim
    # loop leaves it alone, counted and named. With `runner` given, the plan is
    # that runner's: only the items that name it.
    left_to_runner = [i for i in pending if (i.payload or {}).get("runner") != runner]
    pending = [i for i in pending if i not in left_to_runner]

    # GIVE UP AFTER MAX_ATTEMPTS. `item.release` returns an item to `created`,
    # which is claimable, so a 15-minute timer re-claims it forever: item
    # 4e6e2c5be4521870 was released 40 times, and winston released one item 38
    # times over 48.9h on a dead OAuth token. Nothing counted, nothing backed
    # off, nothing gave up. One unsatisfiable item becomes a permanent
    # fleet-wide loop that also crowds out real work behind --limit.
    #
    # Counted from the log rather than a payload field, because the count must
    # survive across machines and processes -- two dispatchers on one space
    # (winston and miles both watch 2-datacore) share the item but share no
    # memory. The events are the only common ground.
    #
    # Exhausted items are DISMISSED, once, with the reason. Dismissal takes
    # them out of `created`, so they stop being claimable and become visible as
    # a decision in the log rather than disappearing behind a filter.
    #
    # AN ATTEMPT IS A RELEASE THE FOLD APPLIED. Counting every `item.release`
    # line let any writer dismiss real work for good: three releases by a
    # stranger fold to "no-op (not owner)", yet counted as three failures.
    # Only the owner's release of its own claim returns an item to the pool.
    # (Lean: DatacoreSpec.LedgerPolicy.Dispatch.deadletter_counts_applied.)
    applied_releases = {line.rsplit(" item.release: ", 1)[0]
                        for i in state.items.values() for line in i.history
                        if line.endswith(" item.release: applied")}
    attempts: dict[str, int] = {}
    #: The last attempt's error, carried into the give-up reason: "gave up after
    #: 3 failed attempts" alone is what reached the owner, with the cause left
    #: behind in the release events nobody reads (owner, 2026-10-02).
    last_error: dict[str, str] = {}
    for ev in events:
        if ev.type == "item.release" and f"{ev.hlc} {ev.actor}" in applied_releases:
            payload = ev.payload or {}
            iid = payload.get("id")
            # An infrastructure release is not an attempt at the TASK. Counting
            # it dismissed good items because a host's runtime was down rather
            # than because the work was unsatisfiable -- see the release path.
            if iid and payload.get("kind") not in NOT_AN_ATTEMPT:
                attempts[iid] = attempts.get(iid, 0) + 1
                if payload.get("error"):
                    last_error[iid] = str(payload["error"])

    # WAITING ON THE OWNER: the item's latest claim/release is a release of
    # kind `waiting_on_owner` -- the agent finished, a person has the next
    # move. Such an item is not sent to the agent again; its check is re-run.
    last_turn: dict[str, str] = {}
    for ev in events:
        iid = (ev.payload or {}).get("id")
        if not iid:
            continue
        if ev.type == "item.claim":
            last_turn[iid] = "claim"
        elif ev.type == "item.release" and f"{ev.hlc} {ev.actor}" in applied_releases:
            last_turn[iid] = (ev.payload or {}).get("kind") or "release"
    waiting = {iid for iid, kind in last_turn.items() if kind in ("waiting_on_owner", "waiting_on_job")}


    exhausted = [i for i in pending if attempts.get(i.id, 0) >= MAX_ATTEMPTS]
    pending = [i for i in pending if attempts.get(i.id, 0) < MAX_ATTEMPTS]
    # NOT BEFORE ITS TIME (2026-10-27, AGT-12): a post approved for 12:49 is
    # delegated ahead and waits here. An unreadable time is held, never run.
    later = [i for i in pending if not _start_time_reached((i.payload or {}).get("not_before"))]
    pending = [i for i in pending if i not in later]
    # REQUESTED WORK BEFORE SELF-REPAIRS (2026-11-28). In plain id order the
    # `autofix-` items job_verify files -- each retried up to three times --
    # sorted ahead of everything a person or an agent asked for, and a task
    # Winston filed for the owner waited hours behind them. (`repair-` items
    # are Winston's delegations and stay with requested work: AGT-12 counts
    # them.) Id order still decides within each group: the queue is
    # deterministic.
    pending.sort(key=lambda i: (i.id.startswith("autofix-"), i.id))
    return Plan(ready=pending, exhausted=exhausted, later=later, mirrored=mirrored,
                ambiguous=ambiguous, addressed=addressed, siblings=siblings,
                unaddressed=unaddressed, left_to_runner=left_to_runner, attempts=attempts,
                last_error=last_error, waiting=waiting, mine=mine)


def runner_queue(space: Path, actor: str, runner: str, transport=None):
    """(ready items, state, read-from) for `runner` writing as `actor` (phase E).

    The same read as the claim loop -- the hub's admitted log first, the git copy
    when it does not answer -- and the same rules (`plan`). `transport`: a hub
    transport, None for none, or `_FROM_ENV` for DATACORE_HUB_URL.
    """
    from ledger.hub import (authoritative_events, authoritative_state,
                            task_events_hub_first, transport_from_env)
    if transport is _FROM_ENV:
        transport = transport_from_env(space, "ledger-claim")
    raw, source = task_events_hub_first(space, transport)
    events, _ = authoritative_events(space, raw)
    state = authoritative_state(space, events)
    return plan(state, events, actor, runner=runner).ready, state, ("hub" if source == "hub" else "git")


def _hlc_ms(hlc) -> int | None:
    try:
        return int(str(hlc).split(".", 1)[0])
    except (TypeError, ValueError):
        return None


def release_stale_claims(space: Path, actor: str, state, events, now_ms: int | None = None) -> int:
    """Release this writer's own claims older than STALE_CLAIM_S; return how many.

    Only an item that carries a check: one without is left claimed ON PURPOSE,
    waiting for the owner's review (`item.verify` needs_review). The release is
    kind `stale_claim`, which is not an attempt at the task -- the run died, the
    task was not tried and found wanting.
    """
    import time as _time
    now_ms = int(_time.time() * 1000) if now_ms is None else now_ms
    last_claim: dict[str, int | None] = {}
    for ev in events:
        if ev.type == "item.claim" and ev.actor == actor:
            last_claim[(ev.payload or {}).get("id")] = _hlc_ms(ev.hlc)
    released = 0
    for item in state.items.values():
        if item.status != "claimed" or item.owner != actor or not (item.payload or {}).get("check"):
            continue
        at = last_claim.get(item.id)
        if at is None or (now_ms - at) / 1000 < STALE_CLAIM_S:
            continue
        title = ((item.payload or {}).get("title") or item.id)[:70]
        try:
            EventLog(space, actor).append("item.release", {
                "id": item.id, "owner": actor, "kind": "stale_claim",
                "reason": f"claimed {int((now_ms - at) / 60000)} min ago and never finished: "
                          "the run that took it did not complete"})
        except Exception as exc:  # noqa: BLE001 -- one bad release must not stop the run
            print(f"         -> could not release the stale claim on {title}: {exc}")
            continue
        print(f"RELEASED {title}\n         -> a claim older than {STALE_CLAIM_S // 60} min; back in the queue")
        released += 1
    return released


def _claim_status(space: Path, attention: list[str], **counts) -> str:
    """The one line a job contract reads: OK, or ATTENTION with the reason."""
    facts = " ".join(f"{k}={v}" for k, v in counts.items() if v)
    if attention:
        return f"CLAIM-STATUS {space.name} ATTENTION {'; '.join(attention)}" + (f" ({facts})" if facts else "")
    return f"CLAIM-STATUS {space.name} OK" + (f" {facts}" if facts else " nothing to do")


def hand_unassigned_to_owner(space: Path, actor: str, items: list) -> list:
    """Work nobody is assigned to goes to the owner ONCE, as an inbox item (TSK-12).

    It used to be one log line on every run ("N addressed to NOBODY"): 717
    times in five days on one machine, read by nobody. Each item becomes one
    task in the owner's inbox, through the task tool, naming the space and the
    item; the item is then marked `handed_to_owner` in the ledger, so no other
    run and no other machine files it again. Returns the items that could NOT
    be handed over; those are still named in the run's summary.
    """
    from datetime import datetime, timezone
    root = Path(os.environ.get("DATACORE_ROOT") or Path.home() / "Data")
    inbox = root / "0-personal" / "org" / "inbox.org"
    left = []
    for item in items:
        payload = item.payload or {}
        marker = f"{space.name}/{item.id}"
        title = str(payload.get("title") or item.id)
        try:
            if marker not in inbox.read_text(encoding="utf-8"):
                r = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve().parent / "org_workspace_adapter.py"), "add",
                     "--file", str(inbox), "--heading", f"Assign or drop: {title}"[:200],
                     "--property", f"LEDGER_ITEM={marker}",
                     "--body", f"A task in {space.name} has no assignee, so no agent will take it. "
                               f"Give it one with the task tool, or dismiss it. (item {marker})"],
                    capture_output=True, text=True, timeout=120,
                    env={**os.environ, "DATACORE_ROOT": str(root)})
                if r.returncode != 0 or marker not in inbox.read_text(encoding="utf-8"):
                    raise RuntimeError((r.stdout + r.stderr).strip()[-200:] or "the task tool wrote nothing")
            guarded_append(EventLog(space, actor), "item.update",
                           {"id": item.id,
                            "handed_to_owner": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
            print(f"TO OWNER {title[:70]} -> one inbox item ({marker})")
        except Exception as exc:  # noqa: BLE001 -- said in the summary; the run goes on
            print(f"could not hand {marker} to the owner's inbox: {type(exc).__name__}: {str(exc)[:160]}")
            left.append(item)
    return left


def verify_others(space: Path, actor: str, state) -> tuple[int, int]:
    """Someone other than the doer checks the owner's requests (Winston path step 5,
    owner goal 2026-11-05). (verified, recheck failed).

    Each COMPLETED item that a person asked for (`asked_by`) and that someone else
    completed has its own check re-run here, on this machine, against the
    committed result (`_isolated_check`, as the doer's run did). A pass records
    `item.verify` as this actor; the fold already refuses a completer verifying
    its own work. A failing re-check is printed and left: the delegation watch
    reports the request as done but not yet checked."""
    verified = failed = 0
    for item in state.items.values():
        p = item.payload or {}
        if (item.status != "completed" or not p.get("asked_by") or not p.get("check")
                or item.owner == actor):
            continue
        # A second check judges work that is already committed, so whatever is
        # uncommitted in this copy right now is not what is being judged.
        rc_, sha, _why = _isolated_check_explained(space, p["check"], _dirty_snapshot(space))
        passed = rc_ == 0
        if passed:
            guarded_append(EventLog(space, actor), "item.verify",
                           {"id": item.id, "check": p["check"], "artifact_commit": sha})
            print(f"VERIFIED {item.title[:70]} -> {p['check'][:80]} passed @ {sha[:10]}")
            verified += 1
        else:
            print(f"RECHECK FAILED {item.title[:60]} -> {p['check'][:80]} (left completed, not verified)")
            failed += 1
    return verified, failed


def main(argv=None, *, transport=_FROM_ENV) -> int:
    """One run: the claim pass, then -- when it executes -- the second check.

    THE SECOND CHECK BELONGS TO THE RUN. It lived in `ledger_claim_run.sh`, and
    on 2026-11-16 one of four agents ran that script; the other three called
    this file from their own schedules and never second-checked anyone's work.
    A second check that cannot run is said and makes the run exit 3: the claim
    pass's own status line is already printed and is not withdrawn.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    rc = _claim_pass(argv, transport=transport)
    if "--execute" not in argv or "--verify-others" in argv or rc == 2:
        return rc
    try:
        _claim_pass([a for a in argv if a != "--execute"] + ["--verify-others"], transport=transport)
    except Exception as exc:  # noqa: BLE001 -- reported; the claim pass has already answered
        print(f"second check could not run: {type(exc).__name__}: {exc}")
        return 3
    return rc


def _claim_pass(argv, *, transport=_FROM_ENV) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--space", required=True, type=Path)
    ap.add_argument("--actor", default=None,
                    help="writer name (default: this machine's declared actor, resolved strictly)")
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--execute", action="store_true",
                    help="actually claim and run; without it, plan only and write nothing")
    ap.add_argument("--hub-url", default=None,
                    help="the hub to read first (default: $DATACORE_HUB_URL); its git copy when it does not answer")
    ap.add_argument("--token-id", default=None,
                    help="broker id of the hub's bearer token (default: $DATACORE_HUB_TOKEN_ID)")
    ap.add_argument("--verify-others", action="store_true",
                    help="re-run the check of owner requests others completed; verify on a pass, claim nothing")
    args = ap.parse_args(argv)
    # IDENTITY AT STARTUP (owner follow-up Q2): an undeclared host is refused
    # here, naming identity.env and the registry, rather than dispatching as a
    # guessed hostname (the default used to be evaluated non-strictly even
    # when --actor was passed). An explicit --actor is not resolved at all.
    if not args.actor:
        from actor_identity import UndeclaredActor, this_actor
        try:
            args.actor = this_actor(strict=True)
        except UndeclaredActor as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2

    space = args.space.resolve()
    import taskledger
    if taskledger.switched(space):  # phase E: the overnight runner over the task ledger runs this space
        print(f"{space.name}: on the task ledger; taskrun runs it, the claim loop leaves it")
        return 0
    from ledger.hub import authoritative_events, authoritative_state  # hub spaces: admission + policy
    # THE HUB FIRST (plan 2026-10-31, phase D2): its admitted log when it
    # answers -- a task delegated by day is claimable on the next tick with no
    # git publish -- and this host's git copy when it does not. What the hub
    # sends is admitted below by the same rule as the git copy; never trusted more.
    from ledger.hub import task_events_hub_first, transport_from_env
    if transport is _FROM_ENV:
        transport = transport_from_env(space, "ledger-claim", hub_url=args.hub_url, token_id=args.token_id)
    raw, source = task_events_hub_first(space, transport)  # task fold: no telemetry (phase C)
    print("read from: " + ("hub (its admitted log)" if source == "hub" else "git copy"))
    # The dead-letter and waiting scans below read the same admitted events (round 6).
    events, _ = authoritative_events(space, raw)
    if args.verify_others:
        v, f = verify_others(space, args.actor, authoritative_state(space, events))
        print(f"verified {v}, recheck failed {f}")
        return 0
    state = authoritative_state(space, events)
    stale_released = 0
    if args.execute:
        stale_released = release_stale_claims(space, args.actor, state, events)
        if stale_released:
            raw, source = task_events_hub_first(space, transport)
            events, _ = authoritative_events(space, raw)
            state = authoritative_state(space, events)
    from actor_identity import dispatch_ambiguity
    p = plan(state, events, args.actor)
    mirrored, ambiguous, addressed, siblings = p.mirrored, p.ambiguous, p.addressed, p.siblings
    unaddressed, attempts, last_error, waiting, mine = (p.unaddressed, p.attempts, p.last_error,
                                                        p.waiting, p.mine)
    exhausted = p.exhausted
    for item in exhausted:
        n = attempts.get(item.id, 0)
        title = (item.payload or {}).get("title", item.id)[:60]
        # Dismissal is a WRITE, so it obeys --execute like every other write
        # here. The module contract is that a run without it plans and writes
        # nothing; a dead-letter that fired during a dry run would break that
        # for the one path an operator is most likely to run while diagnosing.
        if not args.execute:
            print(f"would deadletter  {title}  ({n} failed attempts)")
            continue
        # Through the gate like every other dismissal, so stage-5 arbitration
        # (who may close whose item) applies here too.
        try:
            guarded_append(EventLog(space, args.actor), "item.dismiss",
                           {"id": item.id, "owner": args.actor, "kind": "dropped",
                            "reason": f"gave up after {n} failed attempts"
                                      + (f"; last: {last_error[item.id][:400]}"
                                         if item.id in last_error else "")})
        except PolicyError as exc:
            print(f"DEADLETTER REFUSED  {title}\n         -> {exc}")
            continue
        print(f"DEADLETTER  {title}\n         -> {n} failed attempts; dismissed")
        _outcome(item.payload or {}, "gave_up", last_error.get(item.id, ""), args.actor)
    for i in p.later:
        print(f"NOT YET  {((i.payload or {}).get('title') or i.id)[:70]} -- starts {(i.payload or {}).get('not_before')}")
    pending = p.ready

    mirror_note = f" ({mirrored} unassigned task(s) in the backlog -- not delegations until assigned)" if mirrored else ""
    if addressed:
        mirror_note += f"; {len(addressed)} addressed to another agent"
    for i in siblings:
        who = (i.payload or {}).get("assignee")
        mirror_note += (f"; 1 addressed to {who}, a sibling writer of {mine} -- "
                        f"only {who}'s dispatcher takes it: "
                        + (i.payload or {}).get("title", i.id)[:40])
    if ambiguous:
        mirror_note += (f"; {len(ambiguous)} AMBIGUOUS -- not dispatched, "
                        + dispatch_ambiguity((ambiguous[0].payload or {}).get("assignee"))
                        + ": " + ", ".join((i.payload or {}).get("title", i.id)[:40]
                                           for i in ambiguous[:3]))
    # Already in the owner's inbox: not a queue to announce again (TSK-12).
    unaddressed = [i for i in unaddressed if not (i.payload or {}).get("handed_to_owner")]
    if unaddressed and args.execute:
        unaddressed = hand_unassigned_to_owner(space, args.actor, unaddressed)
    if unaddressed:
        mirror_note += (f"; {len(unaddressed)} addressed to NOBODY -- not dispatched, "
                        f"give each an assignee: "
                        + ", ".join((i.payload or {}).get("title", i.id)[:40] for i in unaddressed[:3]))
    for runner in sorted({str((i.payload or {}).get("runner")) for i in p.left_to_runner}):
        n = sum(1 for i in p.left_to_runner if str((i.payload or {}).get("runner")) == runner)
        mirror_note += f"; {n} left to the {runner} runner"
    if not pending:
        print(f"nothing to dispatch: no delegated items awaiting claim{mirror_note}")
        print(_claim_status(space, [], stale_released=stale_released))
        return 0

    print(f"{len(pending)} delegated item(s) awaiting claim; limit {args.limit}{mirror_note}")
    dispatched = failed = refused = review = waiting_n = 0

    # A LOGIN OR CREDIT FAILURE PAUSES THIS HOST (claim_backoff): items stay
    # queued, one probe per quiet interval, the first success resumes.
    import claim_backoff
    limit = args.limit
    if args.execute:
        paused, why = claim_backoff.status(args.actor)
        if paused:
            print(f"PAUSED   claiming on this host -- {why}")
            # Reported by claim_backoff's own alert; the queue is intact.
            print(_claim_status(space, [], paused=1, waiting_items=len(pending)))
            return 0
        if claim_backoff.probing(args.actor):
            limit = 1

    journal_lines: list[str] = []
    # THE LIMIT COUNTS ITEMS TAKEN, NOT ITEMS LOOKED AT. A refused item stays in
    # the queue (it needs a person), so slicing the queue to the limit let two
    # of them fill every run and block all the work behind them for good.
    taken = 0
    stopped = False
    checkouts = _checkout_snapshot(space)
    left_off: list[str] = []
    for item in pending:
        left_off += _put_checkouts_back(checkouts)
        if taken >= limit:
            break
        title = (item.payload or {}).get("title") or item.id
        effects = (item.payload or {}).get("effects") or []
        # A CREATOR THAT KNOWS THE ROUTE MAY SAY SO. The heuristics infer a
        # route from a title, which is the right default when nobody knows
        # better -- but job_verify knows exactly what a repair item is, and
        # inferring "research" from "Repair mac-seq-gap: failing on mac" sent a
        # code fix to an agent framed as a literature reviewer. An explicit
        # route is honoured only when it names a framing that exists; an
        # unknown one falls back rather than dispatching with no framing at all.
        declared = (item.payload or {}).get("route")
        check = (item.payload or {}).get("check")
        if declared in ROUTE_FRAMING:
            route, why = declared, "route declared by the item's creator"
        else:
            route, why = classify_route(title)
            # A task that carries its own check names a result someone can
            # verify: it is to be carried out. Defaulting it to "research" framed
            # Data to report on an approved post instead of posting it (AGT-12).
            if check and why.endswith("default route"):
                route, why = "do", "a delegated task with a check is carried out (no route declared)"

        if effects:
            # Gated at creation against a grant; that is not consent to run it
            # unattended right now. Refuse loudly rather than quietly skip.
            print(f"REFUSED  [{route}] {title[:70]} -- side effects {effects}, needs a human")
            refused += 1
            continue

        if route == "dev":
            outside = _code_outside_space(item.payload or {}, space)
            if outside:
                print(f"REFUSED  [{route}] {title[:70]}\n         -> {outside}")
                refused += 1
                continue

        taken += 1
        if not args.execute:
            gate = f"check: {check}" if check else "NO CHECK -> cannot auto-complete"
            print(f"would claim [{route}] {title[:70]}  ({why}; {gate})")
            continue

        # WHAT WAS ALREADY UNCOMMITTED IS NOT THIS ITEM'S WORK. A space is
        # written to all day by other jobs, so the snapshot taken here is the
        # line between their work in progress and what this run produces: the
        # commit below takes only what the run changed, and the check ignores
        # what was already there. (Until 2026-11-15 any uncommitted file
        # stopped the whole run -- one stray file, no delegated work at all --
        # and the commit swept every dirty path into the result.)
        #
        # Only a tree that cannot be read at all still stops the run: nothing
        # could be attributed or checked, and each item would spend a model
        # call for a result that cannot be verified.
        baseline: dict | None = None
        if check:
            baseline = _dirty_snapshot(space)
            if baseline is None:
                print("STOPPING: the working tree could not be read (is this a git repository?), "
                      "so no result in this run could be committed or checked")
                stopped = True
                break
            if baseline:
                print(f"         ({len(baseline)} file(s) already uncommitted here are left as they are: "
                      f"{', '.join(sorted(baseline)[:3])}{' ...' if len(baseline) > 3 else ''})")

        # A RETRY CHECKS FIRST. An item released before may have done its work
        # and failed only its check -- Datafund P7 was posted, the check misread
        # the live text, and each retry posted again (three posts, 2026-10-29).
        # Work with an effect outside the repo cannot be undone, so on a retry
        # the check runs before the agent: passed -> complete on that evidence.
        is_waiting = item.id in waiting
        if check and (is_waiting or attempts.get(item.id, 0) > 0):
            # Only the check, never the agent: its part is done. Still waiting
            # -> nothing written; passed -> claim and complete on the check's
            # evidence; anything else (the PR was closed unmerged, the job still
            # fails after the merge, a retry's check still fails) -> to the
            # agent as an ordinary attempt.
            rc, sha, _ = _isolated_check_explained(space, check, baseline)
            # A WAITING ITEM WAS NOT TAKEN: give its slot back. Counted above
            # before this check, two repairs waiting for the owner's merge
            # filled Miles's --limit 2 on every run and blocked every
            # delegation behind them from 2026-11-16 (found 2026-11-28).
            if is_waiting and rc == WAITING_ON_JOB:
                taken -= 1
                print(f"WAITING  [{route}] {title[:70]}\n         -> the repaired job has not run yet; "
                      f"checked again next time")
                continue
            if is_waiting and rc == WAITING_ON_OWNER:
                taken -= 1
                print(f"WAITING  [{route}] {title[:70]}\n         -> still waiting for you "
                      f"(the owner merges); the agent is not re-run")
                waiting_n += 1
                continue
            if rc == 0:
                from claim_gate import check_claim
                _ok, _why = check_claim(args.actor, item.payload or {}, space_dir=space)
                if not _ok:
                    print(f"REFUSED  {title[:60]}\n         -> {_why}")
                    continue
                try:
                    guarded_append(EventLog(space, args.actor), "item.claim",
                                   {"id": item.id, "owner": args.actor, "route": route,
                                    "reason": ("the owner acted on a repair that was waiting for them"
                                               if is_waiting else
                                               "retry: the check already passes; the agent is not re-run"),
                                    "payload_hash": approval_payload_hash(item.payload)})
                except PolicyError as exc:
                    print(f"REFUSED  {title[:70]}: {exc}")
                    refused += 1
                    continue
                why_done = "the owner acted" if is_waiting else "already done; the agent was not re-run"
                act(space, item.id, "complete", args.actor, detail={
                    "owner": args.actor, "route": route, "check": check, "artifact_commit": sha,
                    **({"waited_on": "owner"} if is_waiting else {"done_before_retry": True})})
                journal_lines.append(f"DONE `{item.id[:12]}` {title[:70]} — {why_done}; "
                                     f"check passed @ `{sha[:10]}`")
                print(f"DONE     [{route}] {title[:70]}\n         -> {why_done}; check passed "
                      f"@ {sha[:10]}")
                dispatched += 1
                continue

        # Claim BEFORE working, so an interrupted run is visible as claimed.
        from claim_gate import check_claim
        _ok, _why = check_claim(args.actor, item.payload or {}, space_dir=space)
        if not _ok:
            print(f"REFUSED  {(item.payload or {}).get('title', item.id)[:60]}\n         -> {_why}")
            continue

        try:
            guarded_append(EventLog(space, args.actor),
                "item.claim", {"id": item.id, "owner": args.actor, "route": route, "reason": why,
                               "payload_hash": approval_payload_hash(item.payload)})
        except PolicyError as exc:
            print(f"REFUSED  {title[:70]}: {exc}")
            refused += 1
            continue
        if args.execute:
            _publish_claim(space)
        ok, detail, meta = run_task(_task_text(title, item.payload or {}, last_error.get(item.id, "")),
                                    route, space, item.id, actor=args.actor)
        if ok:
            claim_backoff.clear(args.actor)
        if ok and check:
            committed, why_not = _commit_result(space, item.id, baseline)
            if not committed and why_not:
                print(f"         -> could not record the result: {why_not}")
            # The ONLY thing that completes an item. An agent that declined
            # produces fluent, confident prose and exits 0; two attempts at
            # sniffing that prose for refusal markers both passed a failure as
            # DONE, because the model rephrases ("I can't" / "I could not").
            # Prose is not evidence. A check that passes is.
            rc, sha, check_why = _isolated_check_explained(space, check, baseline)
            passed = rc == 0
            if rc == WAITING_ON_JOB:
                EventLog(space, args.actor).append(
                    "item.release", {"id": item.id, "owner": args.actor, "kind": "waiting_on_job",
                                     "artifact_commit": sha,
                                     "reason": f"the repaired job has not run yet: {check}"})
                journal_lines.append(
                    f"WAITING `{item.id[:12]}` {title[:60]} — done by {args.actor}; judged after the job's next run")
                print(f"WAITING  [{route}] {title[:70]}\n         -> the repair is made; it is judged after "
                      f"the job's next run; not an attempt")
                _outcome(item.payload or {}, "waiting", "", args.actor)
                continue
            if rc == WAITING_ON_OWNER:
                EventLog(space, args.actor).append(
                    "item.release", {"id": item.id, "owner": args.actor,
                                     "kind": "waiting_on_owner",
                                     "artifact_commit": sha,
                                     "reason": f"waiting for you: {check}"})
                journal_lines.append(
                    f"WAITING `{item.id[:12]}` {title[:60]} — done by {args.actor}; waiting for you")
                print(f"WAITING  [{route}] {title[:70]}\n         -> waiting for you: the agent's part "
                      f"is done and the owner has the next move; not an attempt")
                _outcome(item.payload or {}, "waiting", "", args.actor)
                waiting_n += 1
                continue
            if passed:
                act(space, item.id, "complete", args.actor, detail={
                    "owner": args.actor,
                    "route": route,
                    "executor": meta.get("executor"),
                    "model": meta.get("model"),
                    "cost_cents": meta.get("cost_cents"),
                    "duration_s": meta.get("duration_s"),
                    "check": check,
                    "artifact_commit": sha,
                })
                journal_lines.append(
                    f"DONE `{item.id[:12]}` {title[:70]} — {meta.get('executor','?')}"
                    f" / {meta.get('model') or 'model n/a'}, {meta.get('cost_cents','?')}c,"
                    f" {meta.get('duration_s','?')}s, artifact `{sha[:10]}`")
                print(f"DONE     [{route}] {title[:70]}\n         -> check passed "
                      f"@ {sha[:10]} ({meta.get('cost_cents', '?')}c, "
                      f"{meta.get('duration_s', '?')}s)")
                dispatched += 1
                _outcome(item.payload or {}, "fixed", "", args.actor)
                chained, note = chain_follow_up(space, args.actor, item.payload or {})
                if note:
                    print(f"         -> {note}")
            else:
                EventLog(space, args.actor).append(
                    "item.release", _check_failed_release(item.id, args.actor, sha, check_why, check, detail))
                journal_lines.append(
                    f"FAILED `{item.id[:12]}` {title[:60]} — "
                    + (check_why or f"check did not pass: `{check}`"))
                print(f"FAILED   [{route}] {title[:70]}\n         -> check failed: {check}")
                _outcome(item.payload or {}, "failed", check_why or f"check did not pass: {check}", args.actor)
                failed += 1
            continue
        if ok:
            # Ran, but nothing can attest it did the job. Leave it CLAIMED and
            # record the output for a human -- never complete on trust.
            EventLog(space, args.actor).append(
                "item.verify", {"id": item.id, "owner": args.actor,
                                "needs_review": True, "output": detail[:1000]})
            print(f"REVIEW   [{route}] {title[:70]}\n         -> ran, no check to prove it; left claimed")
            review += 1
        else:
            # Release, not complete: an item that failed must return to the
            # pool rather than be recorded as finished work.
            #
            # AND SAY WHOSE FAULT IT WAS. `item.release` is what the dead-letter
            # counter counts, and after MAX_ATTEMPTS the item is dismissed for
            # good. That is right for a task nobody can satisfy and wrong for a
            # host whose agent runtime is down: plur-claw's openclaw stopped
            # answering on 2026-09-18, and every item addressed to `data` would
            # have been dismissed within three ticks -- deleting good work
            # because one machine was sick. An infrastructure release is marked
            # so the counter can skip it; the item stays available for the host
            # when it recovers.
            # A USAGE LIMIT IS THE BUDGET, NOT THE TASK (W1). Released as its own
            # kind, never counted towards the dead-letter, and the host pauses:
            # on 2026-10-21 about 60 repair attempts were spent against "You've
            # hit your weekly limit", each counted as a failed repair.
            usage = claim_backoff.is_usage_limit(detail)
            infra = _infrastructure_failure(detail)
            kind = "usage_limit" if usage else ("infrastructure" if infra else None)
            EventLog(space, args.actor).append(
                "item.release", {"id": item.id, "owner": args.actor, "error": detail[:300],
                                 **({"kind": kind} if kind else {})})
            _outcome(item.payload or {}, "paused" if usage else "failed", detail, args.actor)
            if usage:
                journal_lines.append(f"PAUSED `{item.id[:12]}` {title[:60]} — the model usage limit "
                                     f"was reached: {detail[:110]}")
                print(f"PAUSED   [{route}] {title[:70]}\n         -> usage limit reached: claiming paused "
                      f"on this host; the item stays queued and is not counted as an attempt")
                if claim_backoff.record_failure(args.actor, detail):
                    journal_lines.append(
                        f"ACTION NEEDED — `{args.actor}` reached the model usage limit; claiming "
                        f"paused, one retry every {int(claim_backoff.PROBE_AFTER.total_seconds() // 3600)}h.")
                break
            journal_lines.append(
                f"FAILED `{item.id[:12]}` {title[:60]} — {detail[:110]}")
            print(f"FAILED   [{route}] {title[:70]}\n         -> {detail[:150]}")
            failed += 1
            if claim_backoff.is_access_failure(detail):
                if claim_backoff.record_failure(args.actor, detail):
                    journal_lines.append(
                        f"ACTION NEEDED — `{args.actor}` cannot run work on this host (login or "
                        f"credits): {detail[:140]}. Claiming paused, items stay queued, "
                        f"one retry every {int(claim_backoff.PROBE_AFTER.total_seconds() // 3600)}h.")
                print("         -> login/credit failure: claiming paused on this host")
                break

    # One entry per run, not per item: the batch is the unit of work a reader
    # cares about, and fifteen separate headings would bury the journal.
    _journal(space, args.actor, journal_lines)
    print(f"\ndispatched {dispatched}, needs-review {review}, failed {failed}, refused {refused}"
          + (f", waiting for you {waiting_n}" if waiting_n else ""))
    # A FAILED CHECK IS THE LOOP WORKING (released, retried, the owner told). A
    # run that stopped, or an item that needs a person and will be refused again
    # next time, is the loop NOT working -- and until 2026-11-15 the job's
    # contract could not tell: it asked only for a log that was recent.
    left_off += _put_checkouts_back(checkouts)
    attention = (["stopped: the working tree could not be read"] if stopped else []) \
        + ([f"refused={refused}: item(s) that need a person stay in the queue"] if refused else []) \
        + sorted(set(left_off))
    print(_claim_status(space, attention, dispatched=dispatched, failed=failed, review=review,
                        waiting=waiting_n, stale_released=stale_released))
    if attention:
        return 3
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
