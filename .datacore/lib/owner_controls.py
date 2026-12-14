#!/usr/bin/env python3
"""Carry the owner's pause to every agent pod (owner, 14 December 2026: "fix it first").

The owner's snooze (~/.datacore/cos/policies.yaml, the chief of staff's) and the app's per-agent pause
(~/.datacore/cos/agent-control.json, the app daemon's) are written on the machine where those run. Agent pods
do not share that home. This copies both files, byte for byte, into a space every pod already has and every
run already syncs (the firm space): <space>/.datacore/controls/. taskrun reads the copies with the same reader
as the local files (taskrun.pause_reason), after the sync. Nothing new carries them: the space's own git.

No agent-control.json where it is written means nobody is paused: published as "{}", so a pod can tell "no
pause" from "no copy". No policies.yaml: the copy is removed (absent means no snooze, as on any machine).

    owner_controls.py publish --space DIR [--from ~/.datacore/cos]
"""
from __future__ import annotations

import argparse
import datetime
import subprocess
import sys
from pathlib import Path

CONTROLS = Path(".datacore") / "controls"
NAMES = ("agent-control.json", "policies.yaml")
SOURCE = Path.home() / ".datacore" / "cos"


def _git(space, *args):
    return subprocess.run(["git", "-C", str(space), *args], capture_output=True, text=True, timeout=120)


def publish(space, source=SOURCE):
    """Copy the owner's controls into `space` and push them. Returns "published" or "unchanged"; raises when the
    space is not a git checkout or the push fails (the job's log says FAIL, the job check goes red)."""
    space, source = Path(space), Path(source)
    if not (space / ".git").exists():
        raise RuntimeError(f"{space} is not a git checkout")
    dest = space / CONTROLS
    dest.mkdir(parents=True, exist_ok=True)
    changed = []
    for name in NAMES:
        src, out = source / name, dest / name
        want = src.read_bytes() if src.exists() else (b"{}" if name == "agent-control.json" else None)
        have = out.read_bytes() if out.exists() else None
        if want == have:
            continue
        if want is None:
            out.unlink()
        else:
            tmp = out.with_name(f".{name}.tmp")
            tmp.write_bytes(want)
            tmp.replace(out)
        changed.append(str(CONTROLS / name))
    if not changed:
        return "unchanged"
    _git(space, "add", "-A", "--", *changed)
    done = _git(space, "commit", "-q", "-m", "owner controls: the owner's pause and snooze, carried to the agents",
                "--", *changed)
    if done.returncode != 0:
        raise RuntimeError(f"commit refused: {(done.stderr or done.stdout).strip()[-300:]}")
    branch = _git(space, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    for args in (("pull", "-q", "--no-rebase", "--no-edit", "origin", branch), ("push", "-q", "origin", f"HEAD:{branch}")):
        step = _git(space, *args)
        if step.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {(step.stderr or step.stdout).strip()[-300:]}")
    return "published"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="owner_controls", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--space", required=True)
    p.add_argument("--from", dest="source", default=str(SOURCE))
    a = ap.parse_args(argv)
    at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    try:
        print(f"OK owner-controls {at}: {publish(a.space, a.source)}")
        return 0
    except Exception as err:  # one line for the job check, whatever failed
        print(f"FAIL owner-controls {at}: {type(err).__name__}: {err}"[:500])
        return 1


if __name__ == "__main__":
    sys.exit(main())
