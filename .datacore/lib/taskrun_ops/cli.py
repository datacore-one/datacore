"""Command-line interface and executor wiring for taskrun (DIP-0011)."""
import argparse
import json
import os
import sys
from pathlib import Path

from taskrun_ops import facade as _tr
from taskrun_ops.morning import MORNING_HUNG


def standin(task, plan_only, timeout):
    """The executor stand-in, for tests and a dry look."""
    return "finished", f"stand-in ran {task['title']!r} (plan only: {plan_only})"


def agent_executor(name, writer):
    """The real agent (lib/executors), through taskrun_agent. Its spend goes to the task's space log.
    Another agent's executor works under the agent's own name and in the task's space, so the executor's own guard
    runs a task only for the actor holding its claim (executors/base.py)."""
    import taskrun_agent
    from executors import get_executor
    tr = _tr()
    return taskrun_agent.live(get_executor(name), str(taskrun_agent.ROOT), None,
                              spent=lambda s: tr.L.Log(s.pop("space"), writer).write("spend", s),
                              actor=None if name == "claude-code" else tr.L.actor(writer))


def claude_code(writer):
    return _tr().agent_executor("claude-code", writer)


#: The overnight agent's executors: only these (and only for the overnight agent's writer) take on unassigned work
#: and the old runner's tasks.
OVERNIGHT = ("standin", "claude-code")
#: Each starts the agent as a child of this process, so NIGHTSHIFT_RUN (the commit guard) and the executor's policy
#: settings reach every command it runs -- except the routes in GUARD_IN_GATEWAY, whose tools run in the gateway's
#: own server process, which this run's environment never reaches (independent review, 13 December). Such a route
#: carries the guard only in the gateway's own configuration (owner, 14 December: Data stays on his gateway and
#: subscription; fleet chart agents.<name>.gateway.env sets NIGHTSHIFT_RUN=1).
GUARD_IN_GATEWAY = ("openclaw-gateway",)
EXECUTORS = {"standin": lambda writer: _tr().standin,
             **{name: (lambda writer, name=name: _tr().agent_executor(name, writer))
                for name in ("claude-code", "hermes", "openclaw", *GUARD_IN_GATEWAY)}}
#: A stop that needs a person or a reset: the run fails, so the caller's status line and the job check say so.
FAILED_STOPS = ("usage limit", "login failure", "waiting after a usage limit", "the pause control cannot be read",
                "the owner's controls are not here", MORNING_HUNG)


def is_overnight_writer(writer):
    """The overnight agent: the old runner's own name, or another name of the same agent in the roster."""
    tr = _tr()
    agent = tr.L.actor(writer)
    return agent == tr.OLD_RUNNER or tr.same_agent(agent, tr.OLD_RUNNER)


def switched_in(root):
    """The spaces on the task ledger under `root` (their marker says `taskledger`), in name order."""
    tr = _tr()
    return [p for p in sorted(Path(root).glob("[0-9]*-*")) if p.is_dir() and tr.L.switched(p)]


def _build_parser():
    tr = _tr()
    ap = argparse.ArgumentParser(prog="taskrun", description=(tr.__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--writer", default=os.environ.get("DATACORE_LEDGER_WRITER"), required=False)
    r.add_argument("--space", action="append", default=[])
    r.add_argument("--all-in", action="append", default=[], help="every space on the task ledger in this folder")
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--offline", action="store_true", help="do not sync (tests, a dry look)")
    r.add_argument("--executor", choices=sorted(tr.EXECUTORS), required=True)
    r.add_argument("--today")
    r.add_argument("--require-controls", action="store_true",
                   help="an agent pod: refuse unless the owner's controls are carried into a space of the run")
    r.add_argument("--people", help="comma-separated actors counted as people (default: the identity roster)")
    return ap


def _resolve_spaces(args):
    tr = _tr()
    missing = [s for s in args.space + args.all_in if not Path(s).is_dir()]
    if missing:
        return [], f"refused: no such space: {', '.join(missing)}"
    if args.limit < 1:
        return [], "refused: --limit must be at least 1"
    spaces = args.space + [str(p) for root in args.all_in for p in tr.switched_in(root)]
    if not spaces:
        return [], "refused: no space given or on the task ledger"
    return spaces, ""


def _run_exit_code(rec):
    stopped = rec["stopped"] or ""
    if stopped.startswith("another run"):
        return 2
    return 3 if stopped.startswith(_tr().FAILED_STOPS) else 0


def main(argv=None):
    tr = _tr()
    args = _build_parser().parse_args(argv)
    if not args.writer:
        print("a writer is required: --writer actor@machine or $DATACORE_LEDGER_WRITER", file=sys.stderr)
        return 1
    spaces, err = _resolve_spaces(args)
    if err:
        print(err, file=sys.stderr)
        return 1
    people = set(args.people.split(",")).__contains__ if args.people else None
    rec = tr.run(
        spaces, args.writer, tr.EXECUTORS[args.executor](args.writer),
        limit=args.limit, today=args.today, people=people,
        sync=(lambda space: True) if args.offline else None, online=not args.offline,
        overnight=args.executor in tr.OVERNIGHT and tr.is_overnight_writer(args.writer),
        require_controls=args.require_controls,
    )
    print(json.dumps(rec, indent=1))
    return _run_exit_code(rec)
