#!/usr/bin/env python3
"""Open continuation tasks, for /continue: the ledger first, then inbox files.

Tasks live in each space's task ledger (DIP-0034). org/next_actions.org is only
the ledger's print, and on a host whose hourly cycle has not run it does not
exist, so a search of the org files alone reported "no continuation tasks" on
dayshift while the ledgers held 192 (2026-10-23). The inbox files come second
because a task saved by /continue --save sits there until it is filed.

    continuation_tasks.py [search term] [--json] [--root ~/Data]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

OPEN = {"TODO", "NEXT", "WAITING", "REVIEW"}
TAG = "continuation"


def from_ledger(space: Path) -> list[dict]:
    """Open continuation tasks in a space's task ledger ([] for a space not on it)."""
    import taskledger
    if not taskledger.switched(space):
        return []
    return sorted(({"source": "ledger", "space": space.name, "id": t["id"], "state": t["state"],
                    "title": t.get("title"), "scheduled": t.get("scheduled") or "",
                    "bootstrap": (t.get("properties") or {}).get("BOOTSTRAP", "")}
                   for t in taskledger.state_of(space)[0].values()
                   if TAG in (t.get("tags") or []) and t["state"] in OPEN), key=lambda t: t["scheduled"])


def from_inbox(space: Path, known: set[str]) -> list[dict]:
    from org_workspace import OrgWorkspace, Query
    found = []
    for f in sorted((space / "org").glob("inbox.org")):
        ws = OrgWorkspace()
        ws.load(str(f))
        for n in Query(ws).by_tag(TAG):
            node_id = n.get_property("ID") or ""
            if n.todo not in OPEN or node_id in known:
                continue
            found.append({"source": "inbox", "space": space.name, "id": node_id, "state": n.todo,
                          "title": n.heading, "scheduled": str(n.scheduled or ""),
                          "bootstrap": n.get_property("BOOTSTRAP") or ""})
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("term", nargs="?", default="", help="match in title or BOOTSTRAP")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    spaces = sorted(p for p in Path(a.root).glob("[0-9]*-*") if p.is_dir())
    tasks = []
    for space in spaces:
        tasks += from_ledger(space)
    known = {t["id"] for t in tasks}
    try:
        for space in spaces:
            tasks += from_inbox(space, known)
    except ImportError as exc:
        print(f"inbox files NOT searched ({exc}); run with .datacore/venv/bin/python", file=sys.stderr)
    term = a.term.lower()
    tasks = [t for t in tasks if term in t["title"].lower() or term in t["bootstrap"].lower()]
    if a.json:
        print(json.dumps(tasks, ensure_ascii=False))
    else:
        for t in tasks:
            print(f'{t["source"]:6} {t["space"]:12} {t["state"]:7} {t["scheduled"][:16]:16} {t["title"]}  [{t["id"]}]')
    return 0


if __name__ == "__main__":
    sys.exit(main())
