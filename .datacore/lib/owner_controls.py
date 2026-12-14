#!/usr/bin/env python3
"""Carry the owner's pause to every agent pod (owner, 14 December 2026: "fix it first").

The owner's snooze (~/.datacore/cos/policies.yaml, the chief of staff's) and the app's per-agent pause
(~/.datacore/cos/agent-control.json, the app daemon's) are written on the machine where those run. Agent pods
do not share that home. This publishes the pause from both into a space every pod already has and every run
already syncs (the firm space): <space>/.datacore/controls/. taskrun reads the committed copies with the same
reader as the local files (taskrun.pause_reason), after the sync. Nothing new carries them: the space's own git.

Only the pause is published: `enabled` and `snoozed_until`, and each slug's `paused` flag; nothing else in those
files leaves the machine. No agent-control.json means nobody is paused: published as "{}", so a pod can tell "no
pause" from "no copy". A source that cannot be read is published as a control that cannot be read, so every pod
refuses as the source machine does.

The remote is the truth: what is wanted is compared with the remote's copy, so a publish that could not push is
pushed by the next run. The space's sync lock is held throughout, and a pull that does not merge is aborted.

    owner_controls.py publish --space DIR [--from ~/.datacore/cos]
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path

CONTROLS = Path(".datacore") / "controls"
NAMES = ("agent-control.json", "policies.yaml")
SOURCE = Path.home() / ".datacore" / "cos"
BRANCH = "main"
UNREADABLE = b'"the owner\'s control on the publishing machine cannot be read"\n'  # read as invalid: refuses


def wanted(source):
    """{name: bytes or None} for the two copies: only the pause, or an unreadable marker."""
    from execution_controls import read_policy
    source = Path(source)
    out = {}
    try:
        raw = json.loads((source / NAMES[0]).read_text(encoding="utf-8")) if (source / NAMES[0]).exists() else {}
        if not isinstance(raw, dict):
            raise ValueError("not a mapping")
        out[NAMES[0]] = (json.dumps({slug: {"paused": e.get("paused", False)} for slug, e in sorted(raw.items())
                                     if isinstance(e, dict)}, indent=1, sort_keys=True) + "\n").encode()
        if any(not isinstance(e, dict) or type(e.get("paused", False)) is not bool for e in raw.values()):
            out[NAMES[0]] = UNREADABLE
    except (OSError, ValueError, UnicodeError):
        out[NAMES[0]] = UNREADABLE
    if (source / NAMES[1]).exists():
        try:
            policy = read_policy(source / NAMES[1])
            keep = {k: policy[k] for k in ("enabled", "snoozed_until") if k in policy}
            out[NAMES[1]] = "".join(f"{k}: {json.dumps(v)}\n" for k, v in keep.items()).encode() or b"{}\n"
        except Exception:
            out[NAMES[1]] = UNREADABLE
    else:
        out[NAMES[1]] = None
    return out


def _git(space, *args, check=True):
    p = subprocess.run(["git", "-C", str(space), *args], capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[-300:]}")
    return p


def _publish(space, want):
    if _git(space, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != BRANCH:
        raise RuntimeError(f"{space} is not on {BRANCH}: the pods read {BRANCH}, so nothing would reach them")
    _git(space, "fetch", "-q", "origin", BRANCH)
    remote = {n: _git(space, "show", f"origin/{BRANCH}:{CONTROLS / n}", check=False) for n in NAMES}
    remote = {n: (p.stdout.encode() if p.returncode == 0 else None) for n, p in remote.items()}
    if remote == want:
        return "unchanged"
    dest = space / CONTROLS
    dest.mkdir(parents=True, exist_ok=True)
    paths = [str(CONTROLS / n) for n in NAMES]  # exactly these two, never anything else put in the folder
    for n in NAMES:
        out = dest / n
        if want[n] is None:
            out.unlink(missing_ok=True)
        elif not out.exists() or out.read_bytes() != want[n]:
            tmp = out.with_name(f".{n}.tmp")
            tmp.write_bytes(want[n])
            tmp.replace(out)
    for n, path in zip(NAMES, paths):
        if want[n] is None:
            _git(space, "rm", "-q", "--cached", "--ignore-unmatch", "--", path)
        else:
            _git(space, "add", "--", path)
    paths = [path for path in paths if _git(space, "ls-files", "--error-unmatch", "--", path, check=False).returncode == 0
             or _git(space, "cat-file", "-e", f"HEAD:{path}", check=False).returncode == 0]
    if _git(space, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode:
        _git(space, "commit", "-q", "-m", "owner controls: the owner's pause and snooze, carried to the agents",
             "--", *paths)
    pull = _git(space, "pull", "-q", "--no-rebase", "--no-edit", "origin", BRANCH, check=False)
    if pull.returncode != 0:
        if (Path(_git(space, "rev-parse", "--absolute-git-dir").stdout.strip()) / "MERGE_HEAD").exists():
            _git(space, "merge", "--abort", check=False)  # never leave the shared tree mid-merge
        raise RuntimeError(f"git pull failed: {(pull.stderr or pull.stdout).strip()[-300:]}")
    _git(space, "push", "-q", "origin", f"HEAD:{BRANCH}")
    return "published"


def publish(space, source=SOURCE):
    """Publish the owner's pause into `space` and push it. Returns "published" or "unchanged"; raises when it
    cannot (the job's log says FAIL and the job check goes red)."""
    space = Path(space)
    if not (space / ".git").exists():
        raise RuntimeError(f"{space} is not a git checkout")
    import taskledger
    with taskledger._repo_lock(space):  # the space's one sync lock: no syncer runs git here meanwhile
        return _publish(space, wanted(source))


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
