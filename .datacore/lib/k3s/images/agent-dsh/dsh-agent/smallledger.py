#!/usr/bin/env python3
"""A stand-in for the small ledger of DIP-0034 (text of 2026-12-01).

Written from the DIP alone for standalone test runs, because the reference
implementation (ledger-poc/pocledger.py) was not on this machine. Replace it
with the reference when that lands. One detail the DIP leaves open is assumed
here: `prev` is the sha256 of the previous line's bytes without its newline.

Not covered, on purpose: git transport and the merge recovery rule (section 6),
the commit-time check (section 7 runs here on read only), printed org lists
(section 4). The test runs on one machine with one shared folder.

    smallledger.py --ledger DIR --as actor@machine add --title "..." [--set k=v ...]
    smallledger.py --ledger DIR --as actor@machine set TASK --set k=v ... [--reopen]
    smallledger.py --ledger DIR --as actor@machine claim TASK
    smallledger.py --ledger DIR --as actor@machine release TASK
    smallledger.py --ledger DIR list [--open] [--assignee X] [--tag T]
    smallledger.py --ledger DIR show TASK        its state and its journey
    smallledger.py --ledger DIR check            problems in the files, and ignored events
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FINAL = {"DONE", "CANCELLED"}
TYPES = {"create", "set", "claim", "release"}
FIELDS = ("id", "writer", "n", "prev", "lc", "at", "type", "task", "data")


def line_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def actor_of(writer: str) -> str:
    return writer.split("@", 1)[0]


def read_file(path: Path) -> tuple[list[dict], list[dict], list[str]]:
    """(events, problems, raw lines used). A file is used up to its first bad line.
    An unterminated last line (a crash mid-write) is ignored without complaint."""
    text = path.read_text(encoding="utf-8")
    raw = text.split("\n")
    raw.pop()  # after the last newline: "" for a clean file, a fragment after a crash
    events, used, problems = [], [], []
    prev = ""
    for i, line in enumerate(raw, 1):
        def bad(why: str) -> None:
            problems.append({"file": path.name, "line": i, "why": why})
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            bad("not well formed")
            break
        if not isinstance(e, dict) or any(k not in e for k in FIELDS):
            bad("not well formed: a field is missing")
            break
        if e["writer"] != path.name[: -len(".jsonl")]:
            bad(f"writer {e['writer']!r} does not match the file name")
            break
        if e["n"] != i:
            bad(f"n is {e['n']}, expected {i}")
            break
        if e["prev"] != prev:
            bad("prev does not match the line before it")
            break
        events.append(e)
        used.append(line)
        prev = line_hash(line)
    return events, problems, used


def _files(ledger: Path) -> list[Path]:
    return sorted(ledger.glob("*.jsonl")) if ledger.is_dir() else []


def check(ledger: Path) -> list[dict]:
    problems = []
    for f in _files(ledger):
        problems.extend(read_file(f)[1])
    return problems


def append(ledger: Path, writer: str, type_: str, task: str, data: dict) -> dict:
    """Append one event to the writer's own file. The only way anything is written."""
    if "@" not in writer or "/" in writer:
        raise ValueError(f"writer must be actor@machine, got {writer!r}")
    ledger.mkdir(parents=True, exist_ok=True)
    own = ledger / f"{writer}.jsonl"
    with open(ledger / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        own_events, own_problems, used = read_file(own) if own.exists() else ([], [], [])
        if own_problems:
            raise ValueError(f"{own.name} has a bad line {own_problems[0]['line']}; repair it before writing")
        if own.exists():
            clean = "".join(line + "\n" for line in used)
            if own.read_text(encoding="utf-8") != clean:  # drop the fragment of a crashed write
                own.write_text(clean, encoding="utf-8")
        highest = 0
        for f in _files(ledger):
            for e in read_file(f)[0]:
                highest = max(highest, int(e["lc"]))
        event = {"id": str(uuid.uuid4()), "writer": writer, "n": len(own_events) + 1,
                 "prev": line_hash(used[-1]) if used else "", "lc": highest + 1,
                 "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "type": type_, "task": task, "data": data}
        with open(own, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return event


def add(ledger: Path, writer: str, data: dict) -> str:
    task = str(uuid.uuid4())
    append(ledger, writer, "create", task, data)
    return task


def set_(ledger: Path, writer: str, task: str, data: dict) -> dict:
    return append(ledger, writer, "set", task, data)


def claim(ledger: Path, writer: str, task: str) -> dict:
    return append(ledger, writer, "claim", task, {})


def release(ledger: Path, writer: str, task: str) -> dict:
    return append(ledger, writer, "release", task, {})


@dataclass
class State:
    tasks: dict = field(default_factory=dict)
    reported: list = field(default_factory=list)   # events that were ignored, and why
    events: list = field(default_factory=list)     # every event, in replay order


def replay(ledger: Path) -> State:
    """State is a pure function of the files: sort by (lc, writer, n) and fold."""
    st = State()
    for f in _files(ledger):
        st.events.extend(read_file(f)[0])
    st.events.sort(key=lambda e: (e["lc"], e["writer"], e["n"]))
    for e in st.events:
        who, t = actor_of(e["writer"]), st.tasks.get(e["task"])

        def ignore(why: str) -> None:
            st.reported.append({"event": e["id"], "writer": e["writer"], "n": e["n"],
                                "type": e["type"], "task": e["task"], "why": why})

        if e["type"] not in TYPES:
            ignore(f"unknown type {e['type']!r}")
        elif e["type"] == "create":
            if t is not None:
                ignore("the task already exists")
            else:
                st.tasks[e["task"]] = {"task": e["task"], "state": "TODO", **e["data"],
                                       "holder": None, "worker": None, "created_by": who}
        elif t is None:
            ignore("unknown task")
        elif e["type"] == "set":
            data = dict(e["data"])
            reopen = bool(data.pop("reopen", False))
            if t["state"] in FINAL and not reopen:
                ignore("the task is closed")
            elif data.get("state") == "DONE" and who == t["worker"]:
                ignore("the worker does not approve its own work")
            else:
                t.update(data)
                if t["state"] in FINAL:
                    t["holder"] = None
        elif e["type"] == "claim":
            if t["state"] in FINAL:
                ignore("the task is closed")
            elif t["holder"] is not None:
                ignore(f"already held by {t['holder']}")
            else:
                t["holder"] = t["worker"] = who
        elif e["type"] == "release":
            if t["holder"] != who:
                ignore("not the holder")
            else:
                t["holder"] = None
    return st


def history(ledger: Path, task: str) -> list[dict]:
    return [e for e in replay(ledger).events if e["task"] == task]


def find(ledger: Path, prefix: str) -> str:
    """A task id from its full id or an unambiguous beginning of it."""
    ids = [t for t in replay(ledger).tasks if t.startswith(prefix)]
    if len(ids) != 1:
        raise ValueError(f"{len(ids)} tasks match {prefix!r}")
    return ids[0]


def _pairs(items: list[str]) -> dict:
    data = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"--set needs key=value, got {item!r}")
        data[key] = [v for v in value.split(",") if v] if key == "tags" else value
    return data


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="The small ledger (stand-in for DIP-0034).")
    p.add_argument("--ledger", default=os.environ.get("LEDGER_DIR"))
    p.add_argument("--as", dest="writer", default=os.environ.get("LEDGER_WRITER"))
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("add"); s.add_argument("--title", required=True); s.add_argument("--set", action="append")
    s = sub.add_parser("set"); s.add_argument("task"); s.add_argument("--set", action="append")
    s.add_argument("--reopen", action="store_true")
    s = sub.add_parser("claim"); s.add_argument("task")
    s = sub.add_parser("release"); s.add_argument("task")
    s = sub.add_parser("list"); s.add_argument("--open", action="store_true")
    s.add_argument("--assignee"); s.add_argument("--tag")
    s = sub.add_parser("show"); s.add_argument("task")
    sub.add_parser("check")
    a = p.parse_args(argv)
    try:
        if not a.ledger:
            raise ValueError("no ledger folder: pass --ledger or set LEDGER_DIR")
        ledger = Path(a.ledger)
        if a.cmd in ("add", "set", "claim", "release") and not a.writer:
            raise ValueError("no writer: pass --as actor@machine or set LEDGER_WRITER")
        if a.cmd == "add":
            out = {"task": add(ledger, a.writer, {"title": a.title, **_pairs(a.set)})}
        elif a.cmd == "set":
            data = _pairs(a.set)
            if a.reopen:
                data["reopen"] = True
            task = find(ledger, a.task)
            e = set_(ledger, a.writer, task, data)
            ignored = [r["why"] for r in replay(ledger).reported if r["event"] == e["id"]]
            out = {"task": task, "ignored": ignored[0]} if ignored else {"task": task, "applied": data}
        elif a.cmd in ("claim", "release"):
            task = find(ledger, a.task)
            e = (claim if a.cmd == "claim" else release)(ledger, a.writer, task)
            ignored = [r["why"] for r in replay(ledger).reported if r["event"] == e["id"]]
            out = {"task": task, "ignored": ignored[0]} if ignored else {"task": task, a.cmd: "ok"}
        elif a.cmd == "list":
            out = [t for t in replay(ledger).tasks.values()
                   if (not a.open or t["state"] not in FINAL)
                   and (not a.assignee or t.get("assignee") == a.assignee)
                   and (not a.tag or a.tag in (t.get("tags") or []))]
        elif a.cmd == "show":
            task = find(ledger, a.task)
            out = {"state": replay(ledger).tasks[task],
                   "journey": [{"lc": e["lc"], "at": e["at"], "who": actor_of(e["writer"]),
                                "type": e["type"], "data": e["data"]} for e in history(ledger, task)]}
        else:  # check
            out = {"problems": check(ledger), "ignored": replay(ledger).reported}
    except (ValueError, OSError) as e:
        print(f"smallledger: {e}", file=sys.stderr)
        return 2
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
