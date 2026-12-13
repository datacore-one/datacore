"""delegation.py beside the old watcher: the one-time migration of what was told, and the daily comparison.

Fat-loss steps 9 and 10 (13 December 2026). Goes with the old code in the deletion change (step 13).

    delegation_compare.py migrate [--old-dir ~/.datacore/state] [--new FILE]   # once, at the switch
    delegation_compare.py daily   [--root ~/Data] [--out-dir DIR] [--no-stop]  # every day after the switch

`daily` runs the old watcher's own readers and delegation.py on the same spaces and compares every finding, every
who-has-what row, the weekly outcome and each owner request's outcome. A difference in REGISTRY is explained (it
names where); any other is unexplained: the result says so, the space gets a stop note on this host (the old code
takes it back, owner 13 December: "a difference means the part's marker is removed"), the alert route is told, and
the exit code is 1. Each run's result is saved as a dated file.
"""
import argparse
import collections
import json
import sys
import time
from pathlib import Path

import delegation as D
import taskledger as L

#: Explained difference classes, each with where its explanation is recorded.
REGISTRY = {
    "waiting_is_the_owners_list": "old names a WAITING task 'addressed to nobody'; a task waiting for a person is "
                                  "the owner's list (step-5 report, 6 December: bug in the old code)",
    "within_the_grace": "old names AI work with no assignee at once; the rebuild waits the 2-hour grace (SPEC)",
    "new_kind": "a kind the old code cannot see: a held task or space, human-only work, a task the scan cannot "
                "read (READERS edge cases; CONFORMANCE; decided 3; review of 13 December)",
    "who_lists_agent_work_only": "old who-has-what lists nobody's and people's tasks (step-5 report: bug in the old "
                                 "code)",
}
OLD_ALERTS, OLD_REQUESTS = "delegation-watch-alerts.json", "delegation-requests-reported.json"
#: What an old request stage means in the rebuild's stages: what the owner was already told.
STAGES = {"verified": ["has", "done", "review"], "completed": ["has", "review"],
          "dismissed": ["has", "cancelled", "gave_up"], "has": ["has"], "paused": ["held"],
          "late_pickup": ["late_pickup"], "late_check": ["late_check"]}


def is_person(actor):
    return D._roster_is_person(actor)


def kind_of(actor):
    import delegation_watch as dw
    return dw._default_kind_of(actor)


# ── step 9: the migration ─────────────────────────────────────────────────────

def migrated(old_dir):
    alerts, requests = D._load(Path(old_dir) / OLD_ALERTS), D._load(Path(old_dir) / OLD_REQUESTS)
    told = {}
    for k, stages in sorted((requests.get("told") or {}).items()):
        told[k] = list(dict.fromkeys(n for s in stages for n in STAGES.get(s, [s])))
    return {"open": {f"{k}/{v.get('kind')}": v.get("title") or "" for k, v in sorted((alerts.get("open") or {}).items())},
            "told": told}


def migration_problems(old_dir, new_path):
    """Every old item that did not arrive as it should; [] when the migration is identical item by item."""
    want, have = migrated(old_dir), D._load(new_path)
    out = [f"told finding {k}: expected {v!r}, found {have.get('open', {}).get(k)!r}"
           for k, v in want["open"].items() if have.get("open", {}).get(k) != v]
    return out + [f"request {k}: stages {v} expected, found {have.get('told', {}).get(k)}"
                  for k, v in want["told"].items() if not set(v) <= set(have.get("told", {}).get(k) or [])]


def migrate(old_dir, new_path):
    new_path, want = Path(new_path), migrated(old_dir)
    have = D._load(new_path)
    if have and have != want:
        print(f"refused: {new_path} already holds the new code's own memory; nothing written")
        return 1
    D._save(new_path, want)
    problems = migration_problems(old_dir, new_path)
    print(f"migrated {len(want['open'])} told findings and {len(want['told'])} requests; "
          f"{len(problems)} problems" + "".join(f"\n- {p}" for p in problems))
    return 1 if problems else 0


# ── step 10: the comparison ───────────────────────────────────────────────────

def _class_findings(diff, side, st):
    space, tid, kind = diff
    t = st.tasks.get(tid) or {}
    if side == "old" and kind == "no_assignee" and t.get("state") == "WAITING":
        return "waiting_is_the_owners_list"
    if side == "old" and kind == "no_assignee" and (D.secs(t.get("created")) or 0) > _now - D.GRACE:
        return "within_the_grace"
    if side == "new" and kind in ("held", "space_held", "human_only", "unreadable"):
        return "new_kind"
    if side == "old" and kind == "not_picked_up" and t.get("attempt"):
        return "new_kind"  # the rebuild names it `held`
    return None


def _outcome(stages):
    s = set(stages)
    return ("checked" if s & {"verified", "done"} else "not done" if s & {"dismissed", "cancelled", "gave_up"}
            else "unchecked" if s & {"completed", "review"} else "open")


_now = 0.0


def compare(root, *, now):
    """{spaces, explained, unexplained} for the spaces switched to delegation.py, old readers against new."""
    global _now
    import delegation_watch as dw
    _now, now_ms = now, int(now * 1000)
    paths = [p for p in sorted(Path(root).glob("[0-9]*-*")) if p.is_dir() and D.on(p)]
    new = {p.name: D.read_space(p, fetch=False) for p in paths}
    old = {p.name: dw.LedgerTasks(p) for p in paths}
    explained, unexplained = [], []

    def note(part, space, what, cls):
        (explained if cls else unexplained).append({"part": part, "space": space, "what": what, "class": cls})

    o = {(n, f["id"], f["kind"]) for n, s in old.items() for f in dw.gaps_in(n, s, now_ms=now_ms, kind_of=kind_of)}
    w = {(f["space"], f["id"], f["kind"]) for s in new.values() for f in D.findings(s, now, is_person)}
    for side, diff in (("old", o - w), ("new", w - o)):
        for d in sorted(diff):
            note("findings", d[0], f"only {side}: {d[2]} {d[1]}", _class_findings(d, side, new[d[0]]))
    ow = {(r["space"], r["id"]) for r in dw.who_has_what(old, now_ms=now_ms)}
    nw = {(r["space"], r["id"]) for r in D.who(new, now=now, is_person=is_person)}
    for sp, tid in sorted(ow - nw):
        who = D.doer(new[sp].tasks[tid])
        note("who", sp, f"only old: {tid}", "who_lists_agent_work_only" if not who or is_person(who) else None)
    for sp, tid in sorted(nw - ow):
        note("who", sp, f"only new: {tid}", None)
    mo, mn = dw.outcomes(old, now_ms=now_ms, kind_of=kind_of), D.outcomes(new, now=now, is_person=is_person)
    keys = ("finished", "closed", "gave_up", "open", "total")
    if any(mo[k] != mn[k] for k in keys):
        note("outcome", "all", f"old {[mo[k] for k in keys]} new {[mn[k] for k in keys]}", None)
    for sp, tid, it in dw._requests(old):
        a = _outcome(s for s, _ in dw._stages_due(it, now_ms, {}))
        b = _outcome(s for s, _ in D.request_stages(new[sp], tid, new[sp].tasks[tid], now))
        if a != b:
            note("requests", sp, f"{tid}: old {a}, new {b}", None)
    return {"spaces": [p.name for p in paths], "explained": explained, "unexplained": unexplained}


def daily(root, *, now, out_dir, send, stop=True):
    r = compare(root, now=now)
    by = collections.Counter(d["class"] for d in r["explained"])
    line = (f"delegation compare {D.iso(now)}: {len(r['spaces'])} spaces, {len(r['explained'])} explained "
            f"differences, {len(r['unexplained'])} unexplained")
    text = "\n".join([line, f"explained by class: {dict(sorted(by.items()))}"]
                     + [f"UNEXPLAINED {d['part']} {d['space']}: {d['what']}" for d in r["unexplained"]]
                     + [f"explained ({d['class']}) {d['part']} {d['space']}: {d['what']}" for d in r["explained"]])
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / f"{D.iso(now)[:10]}.txt").write_text(text + "\n")
    bad = sorted({d["space"] for d in r["unexplained"]})
    if bad and stop:
        for sp in bad if "all" not in bad else r["spaces"]:
            D.stop(Path(root) / sp, f"unexplained difference in the daily comparison ({D.iso(now)[:10]})")
        send(f"⚠️ Delegation: the daily comparison found {len(r['unexplained'])} unexplained differences; "
             f"{', '.join(bad)} handed back to the old code on this host. See {Path(out_dir)}.")
    print(line + ("" if not bad else f"; stopped: {', '.join(bad)}"))
    return 1 if r["unexplained"] else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("migrate", "daily"))
    ap.add_argument("--root", type=Path, default=Path.home() / "Data")
    ap.add_argument("--old-dir", type=Path, default=D.STATE_DIR)
    ap.add_argument("--new", type=Path, default=D.STATE_DIR / "delegation.json")
    ap.add_argument("--out-dir", type=Path, default=D.STATE_DIR / "delegation-compare")
    ap.add_argument("--no-stop", action="store_true", help="report only; hand nothing back")
    a = ap.parse_args(argv)
    if a.cmd == "migrate":
        return migrate(a.old_dir, a.new)
    import job_verify
    return daily(a.root, now=time.time(), out_dir=a.out_dir, send=lambda t: bool(job_verify._send_command(t)),
                 stop=not a.no_stop)


if __name__ == "__main__":
    sys.exit(main())
