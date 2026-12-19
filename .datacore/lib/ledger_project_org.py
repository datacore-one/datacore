#!/usr/bin/env python3
"""Print org/next_actions.org from the task ledger, for switched spaces only.

A space runs on the task ledger (DIP-0034) when `.datacore/ledger-phase` in that
space reads `taskledger` (`taskledger.switched`). Its list is printed from the
ledger's state, read-only, with the space's authored header kept. Any other space
is left untouched: this tool never prints over an authored file.

    ledger_project_org.py --space NAME | --all [--root DIR] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB))
from org_transaction import serialized  # noqa: E402

MARKER = Path(".datacore") / "ledger-phase"
ORG = Path("org") / "next_actions.org"
#: The space's authored `#+TITLE/#+TAGS/...` lines, printed above the list.
HEADER_COPY = Path(".datacore") / "ledger-org-header"


def _header(space: Path) -> str:
    header_file = Path(space) / HEADER_COPY
    return header_file.read_text().rstrip("\n") if header_file.exists() else ""


def _last_print(space: Path):
    """This machine's copy of the list it last printed, inside the repository's git folder (never committed)."""
    import subprocess
    r = subprocess.run(["git", "-C", str(space), "rev-parse", "--git-path", "taskledger-last-print"],
                       capture_output=True, text=True)
    return (Path(space) / r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def _take_hand_edits(space: Path, edited: str, printed: str) -> None:
    """A hand edit to a switched list (6 December: the inbox job routed captures that way) goes into the task ledger
    through the one door before the next print erases it. Diffed against this machine's own last print, so another
    writer's newer change is never reverted; a hand-added heading without an id gets one."""
    import uuid
    import org_readonly
    import org_view_reconcile
    edited = org_view_reconcile.strip_duplicate_ids(space, edited)
    ws, path = org_readonly._ws_from_text(edited)
    missing = [n for n in ws.all_nodes() if n.todo and not n.get_property("ID")]
    for n in missing:
        ws.set_property(n, "ID", uuid.uuid4().hex)
    if missing:
        ws.save(path)
        edited = path.read_text()
    org_readonly._commit_taskledger(space, edited, org_readonly.writer_here(), False, base=printed)


def taskledger_text(space: Path) -> str:
    """A switched space's list, printed by the task ledger with the space's authored header."""
    import taskledger
    return taskledger.printed(space, header=_header(space))


def list_revision(space: Path) -> str:
    """Is the printed next_actions.org the ledger's own print? Its revision if so, else ValueError. One check for
    every reader that must not act on a stale list (the decision board, the chief of staff's gate). The print is
    compared at now and at the file's last change, since the one-day retention of closed tasks rolls."""
    import datetime as _dt
    import hashlib
    import time
    import taskledger
    space = Path(space)
    if phase(space) != 2:
        raise ValueError("the space does not run on the task ledger; its list is not printed from a ledger")
    path = space / ORG
    stamps = (time.time(), path.stat().st_mtime)
    on_disk = path.read_text()
    header = _header(space)
    state = taskledger.state_of(space)[0]
    prints = [taskledger.render(state, header=header, now=_dt.datetime.fromtimestamp(at, _dt.timezone.utc).isoformat())
              for at in stamps]
    if on_disk not in prints:
        raise ValueError("the printed list and the task ledger differ; print it before acting on it")
    return hashlib.sha256(taskledger_text(space).encode()).hexdigest()


def phase(space: Path) -> int:
    """2 when the space runs on the task ledger (taskledger.switched: the one place the switch is read), 0 when
    its lists are authored (no marker, or `0`). Any other marker is refused: the old ledger's phase `1` is gone."""
    import taskledger
    if taskledger.switched(space):
        return 2
    try:
        value = (Path(space) / MARKER).read_text().strip()
    except FileNotFoundError:
        return 0
    if value != "0":
        raise ValueError("invalid ledger phase marker; source-of-truth mode is unverified")
    return 0


@serialized
def project_space(space: Path) -> str:
    if phase(space) != 2:
        return "phase 0, authored — not generated"
    target = Path(space) / ORG
    target.parent.mkdir(parents=True, exist_ok=True)
    last = _last_print(space)
    if last and last.exists() and target.exists() and target.read_text() != last.read_text():
        edited, printed = target.read_text(), last.read_text()
        last.write_text(edited)  # the door reprints the list itself; this keeps that reprint from re-entering
        _take_hand_edits(space, edited, printed)
    text = taskledger_text(space)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, target)  # one step: a reader never sees half a list
    if last:
        last.write_text(text)
    return "printed by taskledger (switched to the task ledger)"


def _project_one(space: Path, root: Path, as_json: bool) -> tuple[dict, bool]:
    relative = space.relative_to(root).as_posix()
    try:
        line = project_space(space)
    except Exception as exc:  # noqa: BLE001 -- isolate per-space projection failures (SYN-7)
        if not as_json:
            print(f"  {relative:14} FAILED: {exc}", file=sys.stderr)
        return {"space": relative, "status": "error", "error": type(exc).__name__}, False
    status = "generated" if line.startswith("generated ") else "authored"
    if not as_json:
        print(f"  {relative:14} {line}")
    return {"space": relative, "status": status}, True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data")))
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--space")
    g.add_argument("--all", action="store_true")
    ap.add_argument("--json", action="store_true", help="emit a complete versioned result for automation")
    a = ap.parse_args(argv)
    from spaces import discover_spaces
    root = a.root.resolve(strict=True)
    if a.space:
        relative = Path(a.space)
        selected = root / relative
        if (relative.is_absolute() or '..' in relative.parts or selected.is_symlink()
                or selected.resolve() != selected or not selected.is_dir()):
            ap.error('space must be an existing directory within the selected root')
        spaces = [selected]
    else:
        # The same selection the nightshift runner checks this report against (its `expected` set).
        spaces = [space.path for space in discover_spaces(root, reject_aliases=True, reject_invalid=True)
                  if (space.path / '.datacore/events').is_dir()]
    results = []
    failed = False
    for s in spaces:
        entry, ok = _project_one(s, root, a.json)
        results.append(entry)
        if not ok:
            failed = True
    if a.json:
        # No task titles or source content in automation output.
        print(json.dumps({'version': 1, 'spaces': results}))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
