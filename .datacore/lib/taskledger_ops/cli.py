"""Command-line interface for the task ledger (DIP-0034)."""
import argparse
import json
import os
import sys
from pathlib import Path

from taskledger_ops import facade as _tl


def value(text):
    """A field value: JSON when it parses (lists, numbers, true), otherwise the text itself."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def pairs(items):
    out = {}
    for item in items:
        k, sep, v = item.partition("=")
        if not sep or not k:
            raise SystemExit(f"expected key=value, got {item!r}")
        out[k] = _tl().value(v)
    return out


def refused(repo, event):
    """The rule refusals that name this event (the fold reports them as problems)."""
    where = f"{event['writer']} n={event['n']}:"
    return [p for p in _tl().state_of(repo)[1] if p.startswith(where)]


def _cmd_state(repo, task):
    state, problems = _tl().state_of(repo)
    for p in problems:
        print(p, file=sys.stderr)
    if task and task not in state:
        print(f"no task {task}", file=sys.stderr)
        return 1
    print(json.dumps(state[task] if task else state, indent=1, sort_keys=True))
    return 0


def _build_parser():
    ap = argparse.ArgumentParser(prog="taskledger", description="The task ledger (DIP-0034)")
    ap.add_argument("--space", default=".", help="the space folder that holds ledger/")
    ap.add_argument("--writer", default=os.environ.get("DATACORE_LEDGER_WRITER"), help="actor@machine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("title")
    a.add_argument("--state", default="TODO")
    a.add_argument("--field", action="append", default=[])
    s = sub.add_parser("set")
    s.add_argument("task")
    s.add_argument("fields", nargs="+")
    for name in ("claim", "release"):
        sub.add_parser(name).add_argument("task")
    sub.add_parser("check")
    sub.add_parser("cycle", help="the hourly sync of a switched space: each changed writer's own files")
    st = sub.add_parser("state")
    st.add_argument("task", nargs="?")
    pr = sub.add_parser("print")
    pr.add_argument("--out")
    pr.add_argument("--header", default="")
    return ap


def _cmd_check(repo):
    problems = _tl().check(repo)
    print("\n".join(problems) if problems else "ok")
    return 1 if problems else 0


def _cmd_cycle(repo, writer):
    out = _tl().cycle(repo, writer=writer)
    print(json.dumps(out, indent=1))
    for w in out.get("warnings") or []:
        print(f"WARNING: {w}", file=sys.stderr)
    return 1 if out["refused"] or out["problems"] else 0


def _cmd_print(repo, out_path, header):
    text = _tl().printed(repo, header=header)
    if out_path:  # one step: a reader never sees half a list
        tmp = Path(out_path).with_name(f".{Path(out_path).name}.{os.getpid()}.tmp")
        tmp.write_text(text)
        os.replace(tmp, out_path)
    else:
        sys.stdout.write(text)
    return 0


def _cmd_write(repo, args):
    tl = _tl()
    if not args.writer:
        print("a writer is required: --writer actor@machine or $DATACORE_LEDGER_WRITER", file=sys.stderr)
        return 1
    try:
        ledger = tl.Ledger(repo, args.writer)
        if args.cmd == "add":
            print(ledger.add(args.title, state=args.state, **tl.pairs(args.field)))
            return 0
        if args.cmd == "set":
            event = ledger.set(args.task, **tl.pairs(args.fields))
        else:
            event = getattr(ledger, args.cmd)(args.task)
    except ValueError as err:
        print(str(err), file=sys.stderr)
        return 2
    problems = tl.refused(repo, event)
    for p in problems:
        print(p, file=sys.stderr)
    return 2 if problems else 0


def main(argv=None):
    args = _build_parser().parse_args(argv)
    repo = Path(args.space)
    if args.cmd == "check":
        return _cmd_check(repo)
    if args.cmd == "state":
        return _tl()._cmd_state(repo, args.task)
    if args.cmd == "cycle":
        return _cmd_cycle(repo, args.writer)
    if args.cmd == "print":
        return _cmd_print(repo, args.out, args.header)
    return _cmd_write(repo, args)
