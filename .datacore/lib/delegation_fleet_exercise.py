#!/usr/bin/env python3
"""Live fleet delegation exercise over the v3 task ledger (AGT-13).

Seeds self-verifying line-count tasks for each allowed (sender -> receiver) pair
defined in the installation's `delegation_exercise` roster section, enforces the
approvals policy, supports independent approval (chief of staff for peer pairs,
owner for pairs involving the chief of staff), and verifies completed rounds from
the append-only ledger and run logs.

    delegation_fleet_exercise.py seed    --space ~/Data/8-firm --day today
    delegation_fleet_exercise.py approve --space ~/Data/8-firm --as <actor> --day today
    delegation_fleet_exercise.py status  --space ~/Data/8-firm --day today
    delegation_fleet_exercise.py seeded  --space ~/Data/8-firm --from <actor> --day today
    delegation_fleet_exercise.py sweep   --space ~/Data/8-firm --day today
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

MARK = "delegation-fleet-exercise"
TERMINAL = {"REVIEW", "DONE", "CANCELLED"}


def _exercise() -> tuple[dict[str, list[str]], tuple[str, str] | None]:
    """Load (ring, forbidden_edge) from `delegation_exercise` in principals.yaml."""
    import roster
    cfg = roster.section("delegation_exercise") or {}
    ring = {str(k): [str(x) for x in (v or [])] for k, v in (cfg.get("ring") or {}).items()}
    edge = cfg.get("forbidden")
    return ring, (tuple(map(str, edge)) if isinstance(edge, list) and len(edge) == 2 else None)


RING, FORBIDDEN = _exercise()


def _principal(name: str | None) -> str:
    import actor_identity
    import taskledger as L
    raw = L.actor(str(name or ""))
    if not raw:
        return ""
    return actor_identity.principal_of(raw)[0] or raw


def _default_writer(actor: str) -> str:
    host = socket.gethostname().split(".")[0] or "local"
    return f"{actor}@{host}"


def _key(frm: str, to: str, day: str) -> str:
    return f"{MARK}-{day}-{frm}-to-{to}"


def _paths(frm: str, to: str, day: str) -> tuple[str, str]:
    base = f"4-archive/delegation-drill/{day}"
    return f"{base}/input-{frm}-to-{to}.txt", f"{base}/out-{frm}-to-{to}.txt"


def _line_count(frm: str, to: str, day: str) -> int:
    digest = hashlib.sha256(f"{day}:{frm}:{to}".encode()).digest()
    return 15 + (digest[0] % 25)


def _task_spec(frm: str, to: str, day: str) -> tuple[str, str, str, str]:
    src, out = _paths(frm, to, day)
    title = f"Count the lines of {src} and write only that integer into {out}"
    check = (
        f'test -f {out} && test "$(wc -l < {src} | tr -d " ")" '
        f'= "$(tr -d "[:space:]" < {out})"'
    )
    return src, out, title, check


def _write_and_commit_input(space: Path, frm: str, to: str, day: str) -> None:
    """Write and commit the pair's drill input file so checks run against git HEAD."""
    src, _ = _paths(frm, to, day)
    path = space / src
    path.parent.mkdir(parents=True, exist_ok=True)
    n = _line_count(frm, to, day)
    body = "".join(f"{frm}->{to} line {i}\n" for i in range(1, n + 1))
    if not path.is_file() or path.read_text(encoding="utf-8") != body:
        path.write_text(body, encoding="utf-8")
    staged = subprocess.run(
        ["git", "-C", str(space), "status", "--porcelain", "--", src],
        capture_output=True, text=True, timeout=30,
    )
    if staged.stdout.strip():
        subprocess.run(["git", "-C", str(space), "add", "--", src], capture_output=True, timeout=30, check=True)
        subprocess.run(
            ["git", "-C", str(space), "commit", "-q", "-m", f"drill({day}): input {frm}->{to}", "--", src],
            capture_output=True, timeout=60, check=True,
        )


def _delegation_allowed(frm: str, to: str) -> tuple[bool, str]:
    import approvals_policy
    policy = approvals_policy.load_policy()
    limits = (policy.principals or {}).get(frm)
    if limits is None:
        return True, ""
    allowed = limits.get("may_delegate_to")
    if allowed is not None and to not in allowed:
        return False, f"{frm} is not allowed to delegate to {to} under approvals_policy"
    return True, ""


def _drill_tasks(space: Path, day: str) -> dict[str, dict]:
    import taskledger as L
    tasks, _ = L.state_of(space)
    prefix = f"{MARK}-{day}-"
    return {
        tid: t for tid, t in tasks.items()
        if t.get("drill") == MARK and (str(t.get("key") or "").startswith(prefix) or tid.startswith(prefix))
    }


def _verified_round(task: dict, runs: list[dict], receiver: str) -> bool:
    if task.get("state") not in {"REVIEW", "DONE"}:
        return False
    if _principal(task.get("worker")) != receiver:
        return False
    tid, check = task.get("id"), task.get("check")
    if not check:
        return False
    for r in runs:
        if r.get("type") != "run" or _principal(r.get("writer")) != receiver:
            continue
        for entry in (r.get("data") or {}).get("tasks") or []:
            if (entry.get("task") == tid and entry.get("outcome") == "review"
                    and entry.get("check") == check and (entry.get("artifact_commit") or entry.get("commit"))):
                return True
    return False


def cmd_seed(args) -> int:
    import actor_identity
    import taskledger as L

    space = args.space.resolve()
    actor = args.as_ or actor_identity.this_actor()
    writer = args.writer or _default_writer(actor)
    targets = RING.get(actor)
    if not targets:
        print(f"{actor} delegates to nobody in this exercise; nothing to seed")
        return 0

    led = L.Ledger(space, writer)
    made = []
    for to in targets:
        ok, why = _delegation_allowed(actor, to)
        if not ok:
            print(f"REFUSED {actor} -> {to}: {why}")
            return 1
        _write_and_commit_input(space, actor, to, args.day)
        src, out, title, check = _task_spec(actor, to, args.day)
        key = _key(actor, to, args.day)
        _tid, added = led.ensure(
            title,
            key=key,
            state="NEXT",
            assignee=to,
            check=check,
            drill=MARK,
            tags=["AI"],
            properties={
                "SURFACE": f"4-archive/delegation-drill/{args.day}/",
                "DONE_WHEN": f"{out} contains only the line count of {src}",
            },
        )
        made.append(f"{actor} -> {to}" + ("" if added else " (exists)"))

    if args.assert_refusals and FORBIDDEN and actor == FORBIDDEN[0]:
        frm, to = FORBIDDEN
        ok, why = _delegation_allowed(frm, to)
        if ok:
            print(f"FAIL {frm} was allowed to delegate to {to}")
            return 1
        print(f"ok   {frm} may not delegate to {to}: {why}")

    print(f"seeded {len(made)}: {', '.join(made)}")
    return 0


def cmd_approve(args) -> int:
    """Record independent approval on seeded drill tasks for `--day`."""
    import actor_identity
    import roster
    import taskledger as L

    space = args.space.resolve()
    actor = args.as_ or actor_identity.this_actor()
    writer = args.writer or _default_writer(actor)
    cos = roster.by_role("chief of staff")
    is_human = (actor_identity.principal_of(actor)[1] or {}).get("kind") == "human"
    if not is_human and actor != cos:
        print(f"REFUSED {actor}: only a human approver or chief of staff may approve drill tasks")
        return 1

    led = L.Ledger(space, writer)
    approved = []
    for tid, t in sorted(_drill_tasks(space, args.day).items()):
        if t.get("state") in TERMINAL:
            continue
        sender, receiver = _principal(t.get("created_by")), _principal(t.get("assignee"))
        involves_cos = bool(cos and (sender == cos or receiver == cos))
        if is_human:
            if not args.all and not involves_cos:
                continue
            led.set(tid, assignee=t["assignee"])
            approved.append(f"{sender}->{receiver}")
        elif not involves_cos:
            led.set(tid, approved_by=f"{cos} (delegation drill {args.day})")
            approved.append(f"{sender}->{receiver}")
    print(f"approved {len(approved)} as {actor}: {', '.join(approved) or 'none'}")
    return 0


def cmd_seeded(args) -> int:
    space = args.space.resolve()
    targets = RING.get(args.from_) or []
    if not targets:
        print(f"{args.from_} has no round in this exercise")
        return 1
    have = {t.get("key") for t in _drill_tasks(space, args.day).values()}
    want = [_key(args.from_, to, args.day) for to in targets]
    missing = [k for k in want if k not in have]
    print(f"{args.from_}: {len(want) - len(missing)}/{len(want)} seeded" + (f"; missing {missing}" if missing else ""))
    return 0 if not missing else 1


def cmd_status(args) -> int:
    import taskledger as L

    space = args.space.resolve()
    items = _drill_tasks(space, args.day)
    if not items:
        print("nothing seeded for this day")
        return 1
    runs = list(L.log_entries(space))
    rows = []
    for tid, t in sorted(items.items(), key=lambda kv: str(kv[1].get("key") or kv[0])):
        pair_key = str(t.get("key") or tid)
        receiver = _principal(t.get("assignee"))
        verified = _verified_round(t, runs, receiver)
        rows.append({"id": tid, "key": pair_key, "state": t.get("state"),
                     "assignee": receiver, "worker": _principal(t.get("worker")) or "-", "verified": verified})
    width = max(len(r["key"]) for r in rows)
    for r in rows:
        flag = "ok  " if r["verified"] else "... "
        print(f"  {flag} {r['key']:<{width}}  {str(r['state']):<10} worker={r['worker']}")
    done = sum(1 for r in rows if r["verified"])
    print(f"\n{done}/{len(rows)} verified")
    if args.json:
        print(json.dumps(rows, indent=2))
    return 0 if done == len(rows) else 1


def cmd_sweep(args) -> int:
    import actor_identity
    import taskledger as L

    space = args.space.resolve()
    actor = args.as_ or actor_identity.this_actor()
    writer = args.writer or _default_writer(actor)
    led = L.Ledger(space, writer)
    closed = 0
    for tid, t in _drill_tasks(space, args.day).items():
        if t.get("state") in TERMINAL:
            continue
        led.set(tid, state="CANCELLED")
        closed += 1
    print(f"closed {closed} open exercise item(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["seed", "approve", "status", "seeded", "sweep"])
    ap.add_argument("--space", required=True, type=Path)
    ap.add_argument("--as", dest="as_", help="act as this principal (default: this host's actor)")
    ap.add_argument("--writer", help="explicit actor@machine ledger writer (default: <actor>@<host>)")
    ap.add_argument("--day", required=True, help="YYYY-MM-DD tag, or 'today' for UTC date")
    ap.add_argument("--assert-refusals", action="store_true", help="verify policy refuses FORBIDDEN edge")
    ap.add_argument("--from", dest="from_", help="seeded: whose round to check")
    ap.add_argument("--all", action="store_true", help="approve: human approves all open drill tasks")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.day == "today":
        a.day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return {
        "seed": cmd_seed,
        "approve": cmd_approve,
        "status": cmd_status,
        "seeded": cmd_seeded,
        "sweep": cmd_sweep,
    }[a.command](a)


if __name__ == "__main__":
    raise SystemExit(main())
