#!/usr/bin/env python3
"""Live fleet delegation exercise over the v3 task ledger (AGT-13).

Seeds self-verifying tasks for each allowed (sender -> receiver) pair defined in
the installation's `delegation_exercise` roster section, enforces the approvals
policy (fail-closed), supports independent approval (chief of staff for peer
pairs, owner for pairs involving the chief of staff), and verifies completed
rounds from the append-only ledger and run logs.

    delegation_fleet_exercise.py seed    --space ~/Data/<space> --day today
    delegation_fleet_exercise.py approve --space ~/Data/<space> --as <actor> --day today
    delegation_fleet_exercise.py status  --space ~/Data/<space> --day today
    delegation_fleet_exercise.py seeded  --space ~/Data/<space> --from <actor> --day today
    delegation_fleet_exercise.py sweep   --space ~/Data/<space> --day today
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import shlex
import socket
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

MARK = "delegation-fleet-exercise"
TERMINAL = {"REVIEW", "DONE", "CANCELLED"}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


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


def _validate_day(day: str) -> str:
    if day == "today":
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    if not DAY_RE.fullmatch(day or ""):
        raise ValueError(f"invalid --day {day!r}: expected YYYY-MM-DD or 'today'")
    datetime.date.fromisoformat(day)
    return day


def _validate_name(name: str, label: str = "actor") -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError(f"invalid {label} {name!r}: expected [A-Za-z0-9._-]+")
    return name


def _default_writer(actor: str) -> str:
    host = socket.gethostname().split(".")[0] or "local"
    return f"{actor}@{host}"


def _resolve_actor_writer(as_: str | None, writer: str | None) -> tuple[str, str]:
    import actor_identity
    actor = _validate_name(_principal(as_ or actor_identity.this_actor()), "actor")
    w = writer or _default_writer(actor)
    if _principal(w) != actor:
        raise ValueError(f"writer {w!r} does not match actor {actor!r}")
    return actor, w


def _key(frm: str, to: str, day: str) -> str:
    return f"{MARK}-{day}-{frm}-to-{to}"


def _out_path(frm: str, to: str, day: str) -> str:
    return f"4-archive/delegation-drill/{day}/out-{frm}-to-{to}.txt"


def _token(frm: str, to: str, day: str) -> str:
    return hashlib.sha256(f"{MARK}:{day}:{frm}:{to}".encode()).hexdigest()[:16]


def _task_spec(frm: str, to: str, day: str) -> tuple[str, str, str, str]:
    frm, to = _validate_name(frm, "sender"), _validate_name(to, "receiver")
    out = _out_path(frm, to, day)
    tok = _token(frm, to, day)
    title = f"Write only the verification token {tok} into {out}"
    q_out, q_tok = shlex.quote(out), shlex.quote(tok)
    check = f'test -f {q_out} && test "$(tr -d "[:space:]" < {q_out})" = {q_tok}'
    return out, tok, title, check


def _is_human(principal: str) -> bool:
    import actor_identity
    return (actor_identity.principal_of(principal)[1] or {}).get("kind") == "human"


def _check_principal_limits(sender: str, receiver: str, limits: dict | None) -> tuple[bool, str]:
    if limits is None:
        if _is_human(sender):
            return True, ""
        return False, f"{sender} is not declared in approvals_policy.principals"
    allowed = limits.get("may_delegate_to")
    if allowed is None:
        return False, f"{sender} has no may_delegate_to rule in approvals_policy"
    if receiver not in {_principal(x) for x in allowed}:
        return False, f"{sender} is not allowed to delegate to {receiver} under approvals_policy"
    return True, ""


def _delegation_allowed(frm: str, to: str) -> tuple[bool, str]:
    import approvals_policy

    sender, receiver = _principal(frm), _principal(to)
    if not sender or not receiver:
        return False, "sender and receiver must be non-empty principals"
    if sender == receiver:
        return False, f"self-delegation ({sender} -> {receiver}) is forbidden"
    principals = approvals_policy.load_policy().principals or {}
    if not principals:
        return False, "approvals_policy declares no principals"
    return _check_principal_limits(sender, receiver, principals.get(sender))


def _drill_tasks(space: Path, day: str) -> dict[str, dict]:
    import taskledger as L
    tasks, _ = L.state_of(space)
    prefix = f"{MARK}-{day}-"
    return {
        tid: t for tid, t in tasks.items()
        if t.get("drill") == MARK and (str(t.get("key") or "").startswith(prefix) or tid.startswith(prefix))
    }


def _run_entry_matches(entry: dict, tid: str | None, check: str) -> bool:
    return (
        entry.get("task") == tid
        and entry.get("outcome") == "review"
        and entry.get("check") == check
        and bool(entry.get("artifact_commit") or entry.get("commit"))
    )


def _receiver_entries(runs: list[dict], receiver: str):
    for r in runs:
        if r.get("type") == "run" and _principal(r.get("writer")) == receiver:
            yield from (r.get("data") or {}).get("tasks") or []


def _verified_round(task: dict, runs: list[dict], receiver: str) -> bool:
    tid, check = task.get("id"), task.get("check")
    if task.get("state") not in {"REVIEW", "DONE"} or _principal(task.get("worker")) != receiver or not check:
        return False
    return any(_run_entry_matches(e, tid, check) for e in _receiver_entries(runs, receiver))


def cmd_seed(args) -> int:
    import taskledger as L

    space = args.space.resolve()
    try:
        actor, writer = _resolve_actor_writer(args.as_, args.writer)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 1
    targets = RING.get(actor)
    if not targets:
        print(f"{actor} delegates to nobody in this exercise; nothing to seed")
        return 0

    led = L.Ledger(space, writer)
    made = []
    for raw_to in targets:
        to = _principal(raw_to)
        ok, why = _delegation_allowed(actor, to)
        if not ok:
            print(f"REFUSED {actor} -> {to}: {why}")
            return 1
        out, tok, title, check = _task_spec(actor, to, args.day)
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
                "DONE_WHEN": f"{out} contains only {tok}",
            },
        )
        made.append(f"{actor} -> {to}" + ("" if added else " (exists)"))

    if args.assert_refusals and FORBIDDEN and _principal(FORBIDDEN[0]) == actor:
        frm, to = FORBIDDEN
        ok, why = _delegation_allowed(frm, to)
        if ok:
            print(f"FAIL {frm} was allowed to delegate to {to}")
            return 1
        print(f"ok   {frm} may not delegate to {to}: {why}")

    print(f"seeded {len(made)}: {', '.join(made)}")
    return 0


def _validate_approver(actor: str, writer: str, cos: str | None) -> tuple[bool, str]:
    import taskledger as L
    if _is_human(actor):
        return True, ""
    if actor != cos:
        return False, f"REFUSED {actor}: only a human approver or chief of staff may approve drill tasks"
    if L.actor(writer) != cos:
        return False, f"REFUSED {writer}: chief of staff approval must be written by {cos}@<host>"
    return True, ""


def _approve_task(led, tid: str, t: dict, *, is_human: bool, cos: str | None, all_tasks: bool, day: str) -> str | None:
    if t.get("state") in TERMINAL:
        return None
    sender, receiver = _principal(t.get("created_by")), _principal(t.get("assignee"))
    involves_cos = bool(cos and (sender == cos or receiver == cos))
    if is_human:
        if not all_tasks and not involves_cos:
            return None
        led.set(tid, assignee=t["assignee"])
        return f"{sender}->{receiver}"
    if involves_cos:
        return None
    led.set(tid, approved_by=f"{cos} (delegation drill {day})")
    return f"{sender}->{receiver}"


def cmd_approve(args) -> int:
    """Record independent approval on seeded drill tasks for `--day`."""
    import roster
    import taskledger as L

    space = args.space.resolve()
    try:
        actor, writer = _resolve_actor_writer(args.as_, args.writer)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 1
    cos = roster.by_role("chief of staff")
    ok, msg = _validate_approver(actor, writer, cos)
    if not ok:
        print(msg)
        return 1
    is_human = _is_human(actor)
    led = L.Ledger(space, writer)
    approved = [
        label
        for tid, t in sorted(_drill_tasks(space, args.day).items())
        if (label := _approve_task(led, tid, t, is_human=is_human, cos=cos, all_tasks=args.all, day=args.day))
    ]
    print(f"approved {len(approved)} as {actor}: {', '.join(approved) or 'none'}")
    return 0


def cmd_seeded(args) -> int:
    if not args.from_:
        print("REFUSED: --from is required for 'seeded'")
        return 1
    space = args.space.resolve()
    sender = _principal(args.from_)
    targets = RING.get(sender) or []
    if not targets:
        print(f"{sender} has no round in this exercise")
        return 1
    have = {t.get("key") for t in _drill_tasks(space, args.day).values()}
    want = [_key(sender, _principal(to), args.day) for to in targets]
    missing = [k for k in want if k not in have]
    print(f"{sender}: {len(want) - len(missing)}/{len(want)} seeded" + (f"; missing {missing}" if missing else ""))
    return 0 if not missing else 1


def _expected_keys(day: str) -> list[tuple[str, str]]:
    return [
        (_key(_principal(frm), _principal(to), day), _principal(to))
        for frm, tos in sorted(RING.items())
        for to in tos
    ]


def _status_row(pair_key: str, receiver: str, t: dict | None, runs: list[dict]) -> dict:
    if t is None:
        return {"id": None, "key": pair_key, "state": "UNSEEDED",
                "assignee": receiver, "worker": "-", "verified": False}
    return {"id": t.get("id"), "key": pair_key, "state": t.get("state"),
            "assignee": receiver, "worker": _principal(t.get("worker")) or "-",
            "verified": _verified_round(t, runs, receiver)}


def _collect_status_rows(items: dict[str, dict], day: str, runs: list[dict]) -> list[dict]:
    by_key = {str(t.get("key") or tid): t for tid, t in items.items()}
    expected = _expected_keys(day)
    seen = {k for k, _ in expected}
    rows = [_status_row(k, recv, by_key.get(k), runs) for k, recv in expected]
    for k, t in sorted(by_key.items()):
        if k not in seen:
            rows.append(_status_row(k, _principal(t.get("assignee")), t, runs))
    return rows


def cmd_status(args) -> int:
    import taskledger as L

    space = args.space.resolve()
    items = _drill_tasks(space, args.day)
    rows = _collect_status_rows(items, args.day, list(L.log_entries(space)))
    if not rows:
        print("nothing seeded for this day")
        return 1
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
    import taskledger as L

    space = args.space.resolve()
    try:
        _actor, writer = _resolve_actor_writer(args.as_, args.writer)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 1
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
    try:
        a.day = _validate_day(a.day)
    except ValueError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    return {
        "seed": cmd_seed,
        "approve": cmd_approve,
        "status": cmd_status,
        "seeded": cmd_seeded,
        "sweep": cmd_sweep,
    }[a.command](a)


if __name__ == "__main__":
    raise SystemExit(main())
