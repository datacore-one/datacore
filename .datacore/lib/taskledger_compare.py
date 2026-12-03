"""Side by side: the old ledger and the task ledger on today's real data (DIP-0034, switch-over phase D).

Read-only. Copies every space's old event files, then for each space:
  1. migrates the old decided state (taskledger_migrate) and compares every task field by field;
  2. prints the one task list and compares it, task by task, with the old printer's list for
     the same moment (ledger.projector.projected_items);
  3. replays every old event through the task ledger's rules (the proof of concept's replay
     translation, <poc>/migrate/replay.py) and compares task states.
Each difference is put in a known, explained class or counted as unexplained.

    taskledger_compare.py --poc DIR [--root ~/Data] [--out FILE.json]

--poc is the ledger proof of concept's folder (or $DATACORE_LEDGER_POC).

Exit 0 when nothing is unexplained. Deleted with the old ledger (phase G).
"""
import argparse
import collections
import datetime
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import taskledger as L
import taskledger_migrate as M
from spaces import LEGACY_GLOB  # spaces numbered 10 and up are found too

POC = None  # set from --poc

# Differences already explained, with where each explanation is recorded.
KNOWN = {
    "old list keeps a task set to DONE through the state field (never closed)":
        "old bug: such a task never leaves the old list; the new list keeps closed tasks one day (decided)",
    "old list shows an empty area heading":
        "the new list shows an area heading only when open work sits under it",
    "replay: the old rules refused events the new rules apply":
        "explained in the 2026-11-29 replay report (events on dismissed items, double claims)",
}


def printed_list(old, space, migrated, now):
    from ledger.fold import org_task_state
    from ledger.projector import projected_items
    old_items = projected_items(old, space=space, as_of=now)
    a = {i.id: i for i in old_items}
    state = L.state_of(migrated)[0]
    text = L.render(state, now=datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat())
    from org_workspace import OrgWorkspace  # read the printed text the way its readers do
    printed = migrated / "printed.org"
    printed.write_text(text)
    ws = OrgWorkspace()
    ws.load(str(printed))
    b = {n.id() for n in ws.all_nodes() if n.id()}
    counts, unexplained = collections.Counter(), []

    def work_under(tid, seen=()):
        kids = [j for j in old_items if (j.payload or {}).get("parent") == tid and j.id not in seen]
        return any(org_task_state(j) not in L.FINAL and (org_task_state(j) or work_under(j.id, seen + (tid,)))
                   for j in kids)
    for tid in set(a) - b:
        item = a[tid]
        live = item.status not in ("verified", "dismissed")
        if org_task_state(item) in L.FINAL and live:
            counts["old list keeps a task set to DONE through the state field (never closed)"] += 1
        elif org_task_state(item) is None and not work_under(tid):
            counts["old list shows an empty area heading"] += 1
        else:
            unexplained.append({"task": tid, "where": "only in the old list", "state": org_task_state(item)})
    for tid in b - set(a):
        unexplained.append({"task": tid, "where": "only in the new list", "state": state[tid]["state"]})
    for tid in b & set(a):
        if org_task_state(a[tid]) != state[tid]["state"]:
            unexplained.append({"task": tid, "where": "state differs",
                                "old": org_task_state(a[tid]), "new": state[tid]["state"]})
    return {"old list": len(a), "new list": len(b)}, counts, unexplained


def replay(space, events):
    sys.path.insert(0, str(POC / "migrate"))
    import replay as R
    R.L = L  # the translation is the proof of concept's; the rules are the live module's
    seen = set()
    events = [e for e in events if not (e.hash in seen or seen.add(e.hash))]
    from ledger.hub import authoritative_state
    old = authoritative_state(space)
    counts, unexplained = collections.Counter(), []
    with tempfile.TemporaryDirectory() as d:
        R.convert(events, Path(d), R.applied_keys(old))
        cmp, detail = R.compare(old, L.state_of(d)[0])
    for row in detail:
        if str(row.get("why", "")).startswith("old rule refused events"):
            counts["replay: the old rules refused events the new rules apply"] += 1
        else:
            unexplained.append({"task": row["task"], "where": "replay", **{k: row.get(k) for k in ("field", "old", "new", "why")}})
    return {"replay tasks": cmp["tasks"], "replay identical": cmp["tasks identical"]}, counts, unexplained


def space_run(src, tmp, now):
    from ledger.fold import org_task_state
    from ledger.hub import authoritative_state
    from ledger.log import read_task_events
    copy = tmp / src.name
    (copy / ".datacore").mkdir(parents=True)
    M.copy_old(src, copy)
    old = authoritative_state(copy)
    items = list(old.items.values())
    migrated = tmp / f"{src.name}.new"
    (migrated / L.DIR).mkdir(parents=True)
    rows = M.creates(items, org_task_state, "migration@compare")
    (migrated / L.DIR / "migration@compare.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    fields = M.differences(items, L.state_of(migrated)[0], org_task_state)
    res = {"tasks": len(items), "fields differing": len(fields)}
    unexplained = [{"where": "migration", **d} for d in fields]
    counts = collections.Counter()
    for part in (printed_list(old, src.name, migrated, now), replay(copy, read_task_events(copy))):
        r, c, u = part
        res.update(r)
        counts.update(c)
        unexplained += u
    res["explained"] = dict(counts)
    res["unexplained"] = unexplained
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path.home() / "Data"))
    ap.add_argument("--out")
    ap.add_argument("--poc", default=os.environ.get("DATACORE_LEDGER_POC"),
                    help="the ledger proof of concept's folder (holds migrate/replay.py)")
    a = ap.parse_args(argv)
    global POC
    if not a.poc or not (Path(a.poc) / "migrate" / "replay.py").exists():
        print("--poc must name the proof of concept's folder (with migrate/replay.py)", file=sys.stderr)
        return 2
    POC = Path(a.poc)
    now = time.time()
    result = {"run": datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(timespec="seconds"),
              "known differences": KNOWN, "spaces": {}}
    with tempfile.TemporaryDirectory() as tmp:
        for src in sorted(Path(a.root).glob(LEGACY_GLOB)):
            if (src / ".datacore" / "events").is_dir():
                res = space_run(src, Path(tmp), now)
                result["spaces"][src.name] = res
                print(f"{src.name}: {res['tasks']} tasks, list {res['new list']}/{res['old list']}, "
                      f"replay {res['replay identical']}/{res['replay tasks']}, "
                      f"explained {sum(res['explained'].values())}, unexplained {len(res['unexplained'])}", flush=True)
    total = sum(len(s["unexplained"]) for s in result["spaces"].values())
    result["unexplained total"] = total
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(result, indent=1, default=str) + "\n")
    print(f"unexplained differences: {total}")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
