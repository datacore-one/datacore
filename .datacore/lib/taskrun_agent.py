"""The overnight runner's agent executor: the real agent (lib/executors) behind taskrun's one function.

The prompt carries the task's done-condition, SURFACE and boundary. The work lands in the first folder
the task's SURFACE names (owner, 6 December 2026), else the space's 0-inbox. Success needs a delivered
file in that folder, not the agent's words: a headless answer may end in the memory footer alone
(live trial, 5 December 2026). Plan-only work never starts the agent: there is no read-only mode yet.
"""
import os
import re
from pathlib import Path

import claim_backoff
from taskrun import prop

ROOT = Path.home() / "Data"


def _safe_rel(path: Path) -> bool:
    return bool(path.parts) and not path.is_absolute() and not any(
        x in ("..", "ledger", "log") or x.startswith(".") for x in path.parts
    )


def _space_root(task, root: Path) -> Path | None:
    space = Path(task["space"]) if task.get("space") else None
    sroot = space.resolve() if space and space.is_dir() else None
    return sroot if (sroot is not None and sroot.is_relative_to(root)) else None


def _match_surface_dir(p: Path, root: Path, workdir: Path, sroot: Path | None) -> str | None:
    if sroot is not None:
        scand = sroot / p
        resolved = scand.resolve()
        if (resolved.is_relative_to(sroot)
                and _safe_rel(resolved.relative_to(sroot))
                and (scand.is_dir() or (sroot / p.parts[0]).is_dir())):
            return str(resolved.relative_to(root))
    cand = workdir / p
    if cand.is_dir() and cand.resolve().is_relative_to(root):
        return str(p)
    return None


def landing(task, workdir, inbox):
    """Where the work lands: the first folder the task's SURFACE names that exists inside the installation
    (either relative to workdir, or relative to the task's space under an existing top-level folder of that space),
    else the inbox (owner, 6 December: the task's own SURFACE wins). No hidden folder, no way out by a link."""
    wd = Path(workdir)
    root = wd.resolve()
    sroot = _space_root(task, root)
    for word in re.findall(r"[\w.\-/]+/", prop(task, "surface") or ""):
        p = Path(word)
        if not _safe_rel(p):
            continue
        hit = _match_surface_dir(p, root, wd, sroot)
        if hit is not None:
            return hit
    return inbox


def prompt_for(task, inbox, plan_only):
    p = lambda name: prop(task, name) or "(not given)"
    space_line = ([f"Space: {task['space']} (resolve relative paths in this task inside this space)"]
                  if task.get("space") else [])
    return "\n".join([
        f"You are the overnight agent. Do this one task now, completely, in one go: {task['title']}",
        "",
        f"Task id: {task['id']}",
        *space_line,
        f"Done when: {p('done_when')}",
        f"Where the work lands (SURFACE): {p('surface')}",
        f"What you must not do (BOUNDARY): {p('boundary')}",
        f"Context: {p('context')}",
        f"Key files: {p('key_files')}",
        "",
        (task.get("body") or "").strip(),
        "",
        "Rules of the run:",
        f"- Write your output files into {inbox}/. In a reports folder name them YYYY-MM-DD-<topic>-report.md; "
        f"elsewhere nightshift-{task['id'][:8]}-<what>.md (unless the task names an exact file). "
        "A person reviews them there.",
        "- You never commit, push, merge or switch branches in any repository, and you change no task.",
        "- Do not start subagents; this is a one-shot process.",
        "- Anything you could not trace or check, write 'not verified' next to it.",
        "- End your reply with one line: the path of each file you wrote.",
    ] + (["- PLAN ONLY: propose what you would do. Change nothing."] if plan_only else []))


def files_in(workdir, folder):
    """Every file under the landing folder with its change time (subfolders included)."""
    d = Path(workdir) / folder
    skip = lambda rel: any(x in ("ledger", "log") or x.startswith(".") for x in rel.parts)  # the run's own files
    return ({str(p.relative_to(d)): p.stat().st_mtime_ns for p in d.rglob("*")
             if p.is_file() and not skip(p.relative_to(d))} if d.is_dir() else {})


def delivered_files(task, workdir, folder, before):
    """What the agent delivered: files under the landing folder that are new or changed since `before`.
    A file left by an earlier attempt does not count (independent review, 6 December)."""
    return sorted(str(Path(folder) / n) for n, t in files_in(workdir, folder).items() if before.get(n) != t)


# The subscription is used up (usage, weekly, session limit): the run stops instead of setting every task aside.
LIMIT = re.compile(r"usage limit|(weekly|monthly|session|hour) limit|hit your (\w+ )?limit", re.I)


def is_limit(error):
    """A usage limit, or a login or credit failure: nothing more runs until a person acts or the limit resets
    (house rules: reported, then the agent waits). OpenRouter's empty account says "requires more credits"."""
    return bool(LIMIT.search(error) or claim_backoff.is_usage_limit(error) or claim_backoff.is_access_failure(error))


def _classify_error(error):
    if claim_backoff.is_login_failure(error):
        return "auth_failed", error
    if is_limit(error):
        return "limit", error
    if error != "[spend-emit-failed]":
        return "unknown", error
    return None


def _classify_result(res, task, workdir, folder, before, delivered):
    if res.error:
        err_out = _classify_error(res.error)
        if err_out is not None:
            return err_out
    if not (res.text or "").strip():
        return "unknown", "the agent returned nothing"
    if not (delivered(res.text) if delivered else delivered_files(task, workdir, folder, before)):
        return "unknown", f"nothing delivered in {folder}/: " + res.text[-1500:]
    return "finished", res.text


def live(executor, workdir, inbox, spent, delivered=None, actor=None):
    """The runner's one executor function over a lib/executors adapter. Spend goes to `spent`, not the old ledger.
    An answer naming no file that exists is not a success: the agent delivered nothing (live trial, 5 December).
    With `actor` (another agent's runner) the executor is told whose task it is and in which space, so its own
    guard refuses a task that agent does not hold."""

    def execute(task, plan_only, timeout):
        if plan_only:  # no read-only mode yet: unapproved work is never started; it waits for a person
            return "finished", ("not run: this task needs a person's approval (a person creates or assigns it, "
                                "or sets APPROVED_BY) before the agent works on it")
        os.environ["DATACORE_NO_SPEND"] = "1"
        here = inbox or os.path.join(os.path.relpath(task["space"], workdir), "0-inbox")
        folder = landing(task, workdir, here)
        before = files_in(workdir, folder)
        os.environ["NIGHTSHIFT_RUN"] = "1"  # the agent only: its commit on a code repository's main is refused
        try:
            res = executor.run(prompt_for(task, folder, plan_only), timeout_s=timeout, cwd=workdir, item=task["id"],
                               **({"actor": actor, "space": task["space"]} if actor else {}))
        finally:
            del os.environ["NIGHTSHIFT_RUN"]
        spent({"task": task["id"], "cost_cents": res.cost_cents, "model": res.model,
               **({"space": task["space"]} if task.get("space") else {})})
        return _classify_result(res, task, workdir, folder, before, delivered)
    return execute
