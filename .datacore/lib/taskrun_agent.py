"""The overnight runner's agent executor: the real agent (lib/executors) behind taskrun's one function.

The prompt carries the task's done-condition, SURFACE and boundary. The work lands in the first folder
the task's SURFACE names (owner, 6 December 2026), else the space's 0-inbox. Success needs a delivered
file in that folder, not the agent's words: a headless answer may end in the memory footer alone
(live trial, 5 December 2026). Plan-only work never starts the agent: there is no read-only mode yet.
"""
import os
import re
from pathlib import Path

from taskrun import prop

ROOT = Path.home() / "Data"


def landing(task, workdir, inbox):
    """Where the work lands: the first folder the task's SURFACE names that exists in the installation,
    else the inbox (owner, 6 December: the task's own SURFACE wins)."""
    for word in re.findall(r"[\w.\-/]+/", prop(task, "surface") or ""):
        p = Path(word)
        if not p.is_absolute() and ".." not in p.parts and (Path(workdir) / p).is_dir():
            return str(p)
    return inbox


def prompt_for(task, inbox, plan_only):
    p = lambda name: prop(task, name) or "(not given)"
    return "\n".join([
        f"You are the overnight agent. Do this one task now, completely, in one go: {task['title']}",
        "",
        f"Task id: {task['id']}",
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
        f"elsewhere nightshift-{task['id'][:8]}-<what>.md. A person reviews them there.",
        "- You never commit, push, merge or switch branches in any repository, and you change no task.",
        "- Do not start subagents; this is a one-shot process.",
        "- Anything you could not trace or check, write 'not verified' next to it.",
        "- End your reply with one line: the path of each file you wrote.",
    ] + (["- PLAN ONLY: propose what you would do. Change nothing."] if plan_only else []))


def files_in(workdir, folder):
    d = Path(workdir) / folder
    return {p.name: p.stat().st_mtime_ns for p in d.iterdir() if p.is_file()} if d.is_dir() else {}


def delivered_files(task, workdir, folder, before=None):
    """What the agent delivered: files in the landing folder named for this task, or new or changed since `before`."""
    now = files_in(workdir, folder)
    return sorted(str(Path(folder) / n) for n, t in now.items() if n.startswith(f"nightshift-{task['id'][:8]}-")
                  or (before is not None and before.get(n) != t))


def live(executor, workdir, inbox, spent, delivered=None):
    """The runner's one executor function over a lib/executors adapter. Spend goes to `spent`, not the old ledger.
    An answer naming no file that exists is not a success: the agent delivered nothing (live trial, 5 December)."""

    def execute(task, plan_only, timeout):
        if plan_only:  # the live adapter has no read-only mode yet: never run unapproved work for real
            return "unknown", "plan-only runs are not wired to the live agent yet"
        os.environ["DATACORE_NO_SPEND"] = "1"
        here = inbox or os.path.join(os.path.relpath(task["space"], workdir), "0-inbox")
        folder = landing(task, workdir, here)
        before = files_in(workdir, folder)
        res = executor.run(prompt_for(task, folder, plan_only), timeout_s=timeout, cwd=workdir, item=task["id"])
        spent({"task": task["id"], "cost_cents": res.cost_cents, "model": res.model,
               **({"space": task["space"]} if task.get("space") else {})})
        if res.error and "limit" in res.error.lower():
            return "limit", res.error
        if res.error and res.error != "[spend-emit-failed]":
            return "unknown", res.error
        if not (res.text or "").strip():
            return "unknown", "the agent returned nothing"
        if not (delivered(res.text) if delivered else delivered_files(task, workdir, folder, before)):
            return "unknown", f"nothing delivered in {folder}/: " + res.text[-1500:]
        return "finished", res.text
    return execute
