"""Move one space from the old ledger to the task ledger (DIP-0034, switch-over phase C).

Reads a COPY of the space's old event files (never the live ones), folds it with the old
ledger's own reader, and writes one `create` per task into a NEW folder, keeping the old ids
(org :ID: properties, tracker links and reports refer to them). It then folds the result
with the task ledger and compares every task field by field.

    taskledger_migrate.py SPACE --out DIR [--writer migration@HOST]

Nothing is written into SPACE. DIR/ledger must not exist yet. Exit 0 only when every task
is identical; the differences are printed otherwise.

Not carried over, by design: the old ledger's bookkeeping (outline, overlay, genesis and
the like) and current claims -- a holder claims again in the new ledger. Who worked on a
task waiting for review is kept, so that worker still cannot approve it.
"""
import argparse
import datetime
import json
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import taskledger as L

BOOKKEEPING = {"id", "org", "genesis", "level", "outline", "overlay", "filetags", "effective_tags",
               "space", "section"}
PRINTED_FROM_FIELDS = {"ID", "CREATED", "CLOSED"}
WORKING = {"claimed", "completed", "submitted"}
COMPARED = ("title", "state", "parent", "tags", "scheduled", "deadline", "assignee", "priority", "body")


def iso(stamp):
    """An old ledger clock stamp ("<ms>.<counter>.<actor>") as an ISO time."""
    ms = int(str(stamp).split(".", 1)[0])
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat()


def fields(item, task_state):
    p = item.payload or {}
    org = p.get("org") or {}
    data = L.dates({k: v for k, v in p.items() if k not in BOOKKEEPING and v is not None})
    data["title"] = item.title
    data["state"] = task_state(item)
    if p.get("section") and item.status in ("verified", "dismissed"):
        data["state"] = "CANCELLED"  # a closed area heading stays closed
    if org.get("priority"):
        data["priority"] = org["priority"]
    if org.get("body") and not data.get("body"):
        data["body"] = org["body"]
    props = {k: v for k, v in (org.get("properties") or {}).items() if k not in PRINTED_FROM_FIELDS}
    if props:
        data["properties"] = props
    if data["state"] in L.FINAL:  # closed by a close event, or else by the last change (state set to DONE)
        last = item.closed_at or (item.history[-1].split(" ", 1)[0] if item.history else None)
        if last:
            data["closed"] = iso(last)
    born = (item.history[0].split(" ") if item.history else [])
    if len(born) > 2 and born[2] == "item.create:":
        data["author"] = born[1]  # who created it; the migration writes the create
    if item.status in WORKING and item.owner:
        data["worker"] = f"{item.owner}@legacy"
    return data


def creates(items, task_state, writer):
    """One create event per old item, in the old fold's order, as ledger lines."""
    rows, prev = [], ""
    for n, item in enumerate(items, 1):
        born = item.history[0].split(" ", 1)[0] if item.history else None
        event = {"id": f"migrated-{item.id}", "writer": writer, "n": n, "prev": prev, "lc": n,
                 "at": iso(born) if born else "", "type": "create", "task": item.id,
                 "data": fields(item, task_state)}
        rows.append(event)
        prev = L.sha(L.dump(event))
    return rows


def view(fields_):
    return {k: fields_.get(k) for k in COMPARED}


def differences(items, new_state, task_state):
    out = []
    for item in items:
        new = new_state.get(item.id)
        if new is None:
            out.append({"task": item.id, "field": "*", "old": "present", "new": None})
            continue
        a, b = view(fields(item, task_state)), view(new)
        out += [{"task": item.id, "field": k, "old": a[k], "new": b[k]} for k in COMPARED if a[k] != b[k]]
    return out


def copy_old(space, into):
    """The old reader needs the event files (links followed) and the space's ledger config."""
    shutil.copytree(space / ".datacore" / "events", into / ".datacore" / "events", symlinks=False)
    for cfg in (space / ".datacore").glob("*.json"):
        shutil.copy2(cfg, into / ".datacore" / cfg.name)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("space")
    ap.add_argument("--out", required=True)
    ap.add_argument("--writer", default=f"migration@{socket.gethostname().split('.')[0]}")
    a = ap.parse_args(argv)
    space, out = Path(a.space).resolve(), Path(a.out).resolve()
    if (out / L.DIR).exists():
        print(f"{out / L.DIR} already exists; refusing to overwrite", file=sys.stderr)
        return 1
    from ledger.fold import org_task_state
    from ledger.hub import authoritative_state
    with tempfile.TemporaryDirectory() as tmp:
        copy_old(space, Path(tmp))
        old = authoritative_state(Path(tmp))
    items = list(old.items.values())
    rows = creates(items, org_task_state, a.writer)
    (out / L.DIR).mkdir(parents=True)
    (out / L.DIR / f"{a.writer}.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    new, problems = L.state_of(out)
    diff = differences(items, new, org_task_state)
    report = {"space": space.name, "tasks": len(items), "identical": len(items) - len({d["task"] for d in diff}),
              "problems": problems, "differences": diff}
    print(json.dumps(report, indent=1, default=str))
    return 0 if not diff and not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
