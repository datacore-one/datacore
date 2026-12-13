#!/usr/bin/env python3
"""Write gate for the old event ledger, which is frozen history (LED-3, DIP-0034).

WHY. Every space runs on the task ledger since 6 December 2026
(`<space>/.datacore/ledger-phase` says `taskledger`; tasks live in
`<space>/ledger/`, telemetry in `<space>/log/`). The old per-writer logs in
`<space>/.datacore/events/` and `<space>/.datacore/telemetry/` are frozen: no
tool writes them any more, and the owner's rule is that their data is never
edited or deleted. So any change to them is a mistake or an older core still
writing there, and it is refused before it is committed or pushed.

WHAT IT CHECKS, for every staged (`--staged`) or pushed (`--ranges A..B ...`)
change to `.datacore/events/*.jsonl` or `.datacore/telemetry/*.jsonl`:
  * an existing line changed or removed, or a log deleted: refused (history);
  * a line added: refused (the old ledger is frozen; write with taskledger.py).

One exception: removing a log no remote has ever held. On 2026-11-07 a test
fixture's log leaked into a real space locally; it was never shared history,
and refusing its removal deadlocked 115 commits.

The task ledger guards its own files (taskledger.check_change, taskledger.check).

Exit 0 = clean, 1 = refused (each problem named on stderr), 2 = cannot run.
Stdlib only, Python 3.9+: pre-commit may run under a system python3.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

PATHSPECS = (".datacore/events/*.jsonl", ".datacore/telemetry/*.jsonl")
FROZEN_DIRS = ("/.datacore/events/", "/.datacore/telemetry/")
#: The word every refusal of changed or removed history carries (ledger_transport
#: filters incoming changes on it: an append from an older core is not a rewrite).
REWRITE = "append-only"
ZERO = "0" * 40


def check_change(path: str, old: bytes, new: bytes | None) -> list[str]:
    """Every problem with replacing `old` by `new` for one frozen log file."""
    if new is None:
        return [f"{path}: log deleted (frozen history is {REWRITE} and never deleted)"] if old else []
    if not new.startswith(old):
        old_lines, new_lines = old.split(b"\n"), new.split(b"\n")
        n = next((i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b),
                 min(len(old_lines), len(new_lines)))
        return [f"{path} line {n + 1}: existing history changed or removed (frozen history is {REWRITE})"]
    if new != old:
        return [f"{path}: lines added to the old ledger, which is frozen (every space runs on the "
                "task ledger: write tasks with taskledger.py)"]
    return []


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)


def _blob(repo: Path, spec: str) -> bytes | None:
    r = _git(repo, "show", spec)
    return r.stdout if r.returncode == 0 else None


def _changed(repo: Path, *diff_args: str) -> list[str]:
    r = _git(repo, "diff", "--no-renames", "--name-only", "-z", *diff_args, "--", *PATHSPECS)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode(errors="replace").strip())
    return [p for p in r.stdout.decode().split("\0")
            if p.endswith(".jsonl") and any(d in f"/{p}" for d in FROZEN_DIRS)]


def never_published(repo: Path, path: str) -> bool:
    """True only when remote-tracking refs exist and none has ever held `path`.

    No remote refs at all means it cannot be told, so it counts as published.
    """
    if not _git(repo, "for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes").stdout.strip():
        return False
    r = _git(repo, "log", "--remotes", "-1", "--format=%H", "--", path)
    return r.returncode == 0 and not r.stdout.strip()


def staged(repo: Path) -> list[str]:
    has_head = _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode == 0
    errors = []
    for p in _changed(repo, "--cached"):
        old = (_blob(repo, f"HEAD:{p}") or b"") if has_head else b""
        new = _blob(repo, f":{p}")
        if new is None and old and never_published(repo, p):
            print(f"ledger-write-gate: {p} removed; no remote has ever held it", file=sys.stderr)
            continue
        errors += check_change(p, old, new)
    return errors


def ranges(repo: Path, specs: list[str]) -> list[str]:
    errors = []
    for spec in specs:
        if ".." not in spec:
            # The pre-push hook degrades to a bare tip when it cannot find a
            # base; say so rather than pretend it was checked.
            print(f"ledger-write-gate: no base for {spec[:12]}; its old-ledger files were not checked "
                  "(fetch and retry)", file=sys.stderr)
            continue
        base, tip = spec.split("..", 1)
        if not base or base == ZERO:
            print(f"ledger-write-gate: no base for {spec}; not checked", file=sys.stderr)
            continue
        for p in _changed(repo, base, tip):
            errors += check_change(p, _blob(repo, f"{base}:{p}") or b"", _blob(repo, f"{tip}:{p}"))
    return errors


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="check the index against HEAD (pre-commit)")
    mode.add_argument("--ranges", nargs="*", help="check base..tip ranges (pre-push)")
    args = ap.parse_args(argv)
    repo = Path(args.repo)
    try:
        errors = staged(repo) if args.staged else ranges(repo, args.ranges or [])
    except (OSError, RuntimeError) as exc:
        print(f"ledger-write-gate: cannot run: {exc}", file=sys.stderr)
        return 2
    if not errors:
        return 0
    print("ledger-write-gate: REFUSED -- the old event ledger is frozen history:", file=sys.stderr)
    for e in errors:
        print(f"  {e}", file=sys.stderr)
    print("Tasks are written with taskledger.py; the old logs are never edited.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
