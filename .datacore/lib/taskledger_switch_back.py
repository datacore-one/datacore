"""Switch a space back from the task ledger to the old one (phase E), carrying every change made while switched.

The exact inverse of taskledger_migrate's mapping: each task whose fields in the task ledger differ from the old
ledger's view of it (taskledger_migrate.fields) becomes old events -- a create for a task the old ledger never
had, an update of only the changed fields, a reopen or a close where the state crossed between open and closed.
Then the marker goes back to `1` and every task is compared again.

    taskledger_switch_back.py SPACE [--apply] [--actor NAME]

Dry run by default: the plan is printed and nothing is written. Exit 0 only when, after --apply, every task is
identical in both ledgers. The task ledger's files stay where they are (history); nothing is deleted.
"""
import argparse
import json
import sys
from pathlib import Path

import taskledger as L
import taskledger_migrate as M

# Every field is carried back (review S3), except bookkeeping that each ledger keeps for itself.
IGNORED = {"id", "holder", "worker", "created", "created_by", "closed", "author"}
ORG = ("priority", "body", "properties")                                # the old item's org drawer


def old_items(space):
    """The old ledger's items exactly as the migration read them: its authoritative reader (admission, policy,
    corrections) over a copy of the event files, outside the switched space so the fence does not apply."""
    import tempfile
    from ledger.hub import authoritative_state
    with tempfile.TemporaryDirectory() as tmp:
        M.copy_old(Path(space), Path(tmp))
        return authoritative_state(Path(tmp)).items


def _view(fields_):
    return {k: v for k, v in fields_.items() if k not in IGNORED and v not in (None, "", [], {})}


def _old_view(item):
    from ledger.fold import org_task_state
    return _view(M.fields(item, org_task_state))


def _payload(tid, item, changed):
    """An old create (item None) or update payload carrying `changed` the way the old item holds it."""
    out = {"id": tid}
    org = dict(((item.payload or {}).get("org") or {}) if item else {})
    for k, v in changed.items():
        if k not in ORG:  # every other field lives at the top of the old item's payload
            out[k] = v
        else:
            if k == "properties":
                kept = {p: x for p, x in (org.get("properties") or {}).items() if p in M.PRINTED_FROM_FIELDS}
                org["properties"] = {**kept, **(v or {})}
            else:
                org[k] = v
                if k == "body" and item is not None and "body" in (item.payload or {}):
                    out["body"] = v
    if any(k in ORG for k in changed):
        out["org"] = org
    return out


def plan(space):
    """[(event type, payload)] that brings the old ledger to the task ledger's state, task by task."""
    old, new = old_items(space), L.state_of(space)[0]
    events = []
    for tid, t in sorted(new.items()):
        want = _view(t)
        close = {"id": tid, "kind": "done" if t["state"] == "DONE" else "dropped",
                 "reason": "closed in the task ledger while the space was switched"}
        item = old.get(tid)
        if item is None:
            first = dict(want, state=("TODO" if t["state"] in L.FINAL else t["state"]))
            events.append(("item.create", _payload(tid, None, first)))
            if t["state"] in L.FINAL:
                events.append(("item.dismiss", close))
            continue
        have = _old_view(item)
        if have == want:
            continue
        old_final, new_final = have.get("state") in L.FINAL, t["state"] in L.FINAL
        if old_final and not new_final:
            events.append(("item.reopen", {"id": tid}))
        changed = {k: want.get(k) for k in set(have) | set(want) if have.get(k) != want.get(k) and k != "state"}
        if not new_final and (have.get("state") != t["state"] or old_final):
            changed["state"] = t["state"]
        if changed:
            events.append(("item.update", _payload(tid, item, changed)))
        if new_final and not old_final:
            events.append(("item.dismiss", close))
    return events


def differences(space):
    old, new = old_items(space), L.state_of(space)[0]
    out = []
    for tid, t in sorted(new.items()):
        if tid not in old:
            out.append({"task": tid, "field": "*", "old": None, "new": "present"})
            continue
        have, want = _old_view(old[tid]), _view(t)
        out += [{"task": tid, "field": k, "old": have.get(k), "new": want.get(k)}
                for k in sorted(set(have) | set(want)) if have.get(k) != want.get(k)]
    return out


def apply(space, actor, **eventlog_kw):
    """Turn the switch off, write the plan with the old writer, and compare again."""
    from ledger.log import EventLog
    space = Path(space)
    events = plan(space)
    (space / L.MARKER).write_text("1\n")  # the old writer refuses task events while the marker says taskledger
    try:
        log = EventLog(space, actor, **eventlog_kw)
        for kind, payload in events:
            log.append(kind, payload)
    except BaseException:
        (space / L.MARKER).write_text("taskledger\n")  # a half switch-back leaves the task ledger in charge (S3)
        raise
    return {"written": len(events), "differences": differences(space)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="taskledger_switch_back", description=__doc__.split("\n")[0])
    ap.add_argument("space", type=Path)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--actor", help="the old ledger writer (default: this host's declared actor)")
    a = ap.parse_args(argv)
    if not L.switched(a.space):
        print(f"{a.space} is not switched to the task ledger", file=sys.stderr)
        return 1
    if not a.apply:
        print(json.dumps([{"type": k, "payload": p} for k, p in plan(a.space)], indent=1, ensure_ascii=False))
        return 0
    from actor_identity import this_actor
    result = apply(a.space, a.actor or this_actor(strict=True))
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0 if not result["differences"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
