#!/usr/bin/env python3
"""How the Mac (a visitor: its presence is not promised) joins the network (DIP-0046 §14-15, DIP-0051).

A tick every five minutes while the lid is open. A join is due on a full wake, after a join that did not converge
(at most every ten minutes) and every four waking hours. A join measures what is only here, runs the hourly cycle
(the one network step), measures again, runs this machine's join and arrival duties, and writes join.json only when
it converged: that file's age in awake time is the visitor's one alarm. The job checker runs at every attempt.

    visitor_join.py --tick      what launchd calls
    visitor_join.py --now       join regardless of whether one is due
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

ROOT = Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
STATE = Path(os.environ.get("DATACORE_STATE", str(Path.home() / ".datacore" / "state")))
RECORD = STATE / "join.json"          # written only by a converged join: its age is the alarm
DUTIES = STATE / "join-duties.json"   # each duty's last outcome, apart from the record
ATTEMPT = STATE / "join-attempt.json"
LOG = STATE / "join.log"
MANIFEST = LIB / "jobs" / "manifest.yaml"
REFRESH_AWAKE_H = 4.0
MIN_SPACING_S = 600
DUTY_TIMEOUT_S = 3900
RETRY_S = {"join": 900, "arrival": 7200}
#: A space the cycle names as failed: `sync 10-x: FAILED (...)`, `converge 3-y: FAILED: ...`, `9-z  FAILED: ...`.
FAILED_LINE = re.compile(r"^(?:\w+ +)?(\d+-[\w.-]+?):? +FAILED\b", re.M)


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    os.replace(tmp, path)


def _count(space: Path, revs: str) -> int | None:
    r = subprocess.run(["git", "-C", str(space), "rev-list", "--count", revs], capture_output=True, text=True)
    return int(r.stdout) if r.returncode == 0 and r.stdout.strip().isdigit() else None


def _syncable(space: Path) -> bool:
    """False for a space the sync leaves alone too: no remote, or no commit yet ("single host: nothing to do")."""
    return all(subprocess.run(["git", "-C", str(space), *a], capture_output=True).returncode == 0
               for a in (("remote", "get-url", "origin"), ("rev-parse", "--verify", "-q", "HEAD")))


def measure(**_ignored) -> dict:
    """What is only here and what the last fetch brought, from git alone (no network). ahead: uncommitted files plus
    commits on the main branch its remote-tracking branch lacks; behind: the reverse; gap: those unpushed commits."""
    from gitsync import by_hand, default_branch, status
    ahead = behind = gap = 0
    blocked: list[str] = []
    errors: list[str] = []
    for space in sorted(ROOT.glob("[0-9]*-*")):
        if space.is_symlink() or not (space / ".git").exists() or by_hand(space) or not _syncable(space):
            continue
        branch = default_branch(space)
        mine, theirs = _count(space, f"origin/{branch}..{branch}"), _count(space, f"{branch}..origin/{branch}")
        if mine is None or theirs is None:
            errors.append(f"{space.name}: cannot compare {branch} with origin/{branch}")
            continue
        ahead, behind, gap = ahead + mine + len(status(space)), behind + theirs, gap + mine
        if mine:
            blocked.append(f"{space.name}: {mine} commit{'s' * (mine > 1)} on {branch} not on its remote")
    return {"ahead": ahead, "behind": behind, "gap": gap, "blocked": blocked[:6], "errors": errors[:6]}


def converge() -> tuple[int, str]:
    """The hourly cycle, under its own lock. Returns its exit code and its whole output."""
    try:
        p = subprocess.run(["bash", str(LIB / "ledger_phase1_cycle.sh")], capture_output=True, text=True,
                           timeout=1500, env={**os.environ, "DATACORE_ROOT": str(ROOT)})
    except (OSError, subprocess.SubprocessError) as exc:
        return 2, f"{type(exc).__name__}: {exc}"
    return p.returncode, p.stdout + "\n" + p.stderr


def failed_spaces(output: str) -> list[str]:
    return list(dict.fromkeys(FAILED_LINE.findall(output)))


def _jobs(machine: str | None, manifest: Path | None) -> list[dict]:
    from jobs.manifest import effective_doc
    if machine is None:
        from actor_identity import this_actor
        machine = this_actor()
    return [j for j in (effective_doc(manifest or MANIFEST) or {}).get("jobs") or [] if j.get("machine") == machine]


def duties(triggers: set[str], *, machine: str | None = None, manifest: Path | None = None) -> list[str]:
    """This machine's jobs fired by `triggers`, `join` ones before `arrival` ones."""
    order = {"join": 0, "arrival": 1}
    mine = [j for j in _jobs(machine, manifest) if j.get("trigger") in triggers]
    return [j["name"] for j in sorted(mine, key=lambda j: order.get(j["trigger"], 9))]


def checkers(*, machine: str | None = None, manifest: Path | None = None) -> list[str]:
    """This machine's job checker(s): run at every attempt, converged or not (OPS-16)."""
    return [
        j["name"] for j in _jobs(machine, manifest)
        if j.get("trigger") == "join" and ("job_verify" in j.get("cmd", "") or "jobcheck" in j.get("cmd", ""))
    ]


def gates(*, machine: str | None = None, manifest: Path | None = None) -> dict[str, tuple[str, str | None]]:
    """Gated arrival duties: {name: (every, after)}; each runs at the first presence inside its window."""
    return {j["name"]: (j.get("every") or "day", j.get("after")) for j in _jobs(machine, manifest)
            if j.get("trigger") == "arrival" and (j.get("every") or j.get("after"))}


def _clock() -> float:
    return time.time()


def _window(name: str, gated: dict, now: float) -> float | None:
    from jobs.manifest import gate_window
    return gate_window(now, *gated[name]) if name in gated else 0.0


def _gate_due(name: str, gate: tuple[str, str | None], last: dict, now: float) -> bool:
    start = _window(name, {name: gate}, now)
    return start is not None and float((last.get(name) or {}).get("at") or 0) < start


def run_duty(name: str) -> dict:
    """One duty through the envelope (jobs/run.py). Never raises."""
    started = time.time()
    try:
        p = subprocess.run([sys.executable, str(LIB / "jobs" / "run.py"), "--manifest", str(MANIFEST), name],
                           capture_output=True, text=True, timeout=DUTY_TIMEOUT_S,
                           env={**os.environ, "DATACORE_ROOT": str(ROOT)}, cwd=str(ROOT))
        rc, tail = p.returncode, ((p.stdout + p.stderr).strip().splitlines() or [""])[-1]
    except (OSError, subprocess.SubprocessError) as exc:
        rc, tail = 2, f"{type(exc).__name__}: {exc}"
    return {"rc": rc, "at": started, "seconds": round(time.time() - started, 1), "last": tail[:160]}


def _run(names, mark=None) -> dict:
    out = {n: {**run_duty(n), **(mark or {}).get(n, {})} for n in names}
    _write_atomic(DUTIES, {**_load(DUTIES), **out})
    return out


def run_duties(*, arrival: bool) -> dict:
    """This join's duties, except the checker: it has already run in this join (run_checkers)."""
    now, gated, last, on_join, done = _clock(), gates(), _load(DUTIES), set(duties({"join"})), set(checkers())
    return _run([n for n in duties({"join", "arrival"}) if n not in done
                 and (_gate_due(n, gated[n], last, now) if n in gated else arrival or n in on_join)])


def run_checkers() -> dict:
    from jobs import awake
    return {} if awake.in_dark_wake() else _run(checkers())


def _between_joins(todo, mark=None) -> dict:
    """Run duties between joins: never with the lid shut, before any converged join, or beside a running join."""
    from jobs import awake
    if not todo or not _load(RECORD).get("joined_at") or awake.in_dark_wake():
        return {}
    with _exclusive() as mine:
        return _run(todo, mark) if mine else {}


def run_due_gated() -> dict:
    now, last, gated = _clock(), _load(DUTIES), gates()
    return _between_joins([n for n, g in gated.items() if _gate_due(n, g, last, now)])


def retry_failed(*, now: float | None = None) -> dict:
    """Re-run a failed duty after its spacing, inside the window it failed in; an arrival duty once (OPS-18)."""
    now = time.time() if now is None else now
    trigger = {**{n: "join" for n in duties({"join"})}, **{n: "arrival" for n in duties({"arrival"})}}
    last, gated = _load(DUTIES), gates()
    todo = []
    for n, t in trigger.items():
        d = last.get(n)
        if not isinstance(d, dict) or d.get("rc") == 0 or now - float(d.get("at") or 0) < RETRY_S[t]:
            continue
        start = _window(n, gated, now)
        if start is None or float(d.get("at") or 0) < start or (t == "arrival" and d.get("retried_at")):
            continue
        todo.append(n)
    return _between_joins(todo, {n: {"retried_at": now} for n in todo if trigger[n] == "arrival"})


def is_arrival(prev: dict, *, log: str | None = None) -> bool:
    """A join begins a session when none is on record or the machine fully woke since the last converged join."""
    from jobs import awake
    last = float(prev.get("joined_at") or 0)
    if not last or not prev.get("arrived_at"):
        return True
    wake = awake.last_full_wake(log=log)
    return bool(wake and wake > last)


@contextlib.contextmanager
def _exclusive():
    """The join lock, or False when another join holds it: one join (or duty run between joins) at a time."""
    path = ATTEMPT.with_name("join.lock")  # resolved at call time: tests repoint ATTEMPT
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def join(*, now: float | None = None, log: str | None = None) -> dict:
    with _exclusive() as mine:
        return _join(now=now, log=log) if mine else {"busy": True, "converged": False}


def _join(*, now: float | None = None, log: str | None = None) -> dict:
    now = time.time() if now is None else now
    prev = _load(RECORD)
    arrival = is_arrival(prev, log=log)
    before = measure()
    rc, output = converge()
    after = measure()
    converged = rc == 0 and after["gap"] == 0 and not after["errors"]
    held = [b.split(":")[0] for b in after["blocked"]]  # a clean cycle that left a commit only here (offline, busy)
    waiting = [] if converged else failed_spaces(output) or (held if rc == 0 else [])
    why = {k: v for k, v in (("failed_spaces", waiting), ("blocked", after["blocked"]), ("errors", after["errors"])) if v}
    record = {"joined_at": now, "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "converged": converged,
              "ahead_by": before["ahead"], "behind_by": before["behind"], "blocked": after["blocked"],
              "arrival": arrival, "arrived_at": now if arrival else prev.get("arrived_at", now), **why}
    _write_atomic(ATTEMPT, {"at": now, "ok": converged, **why})
    LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{record['iso']} converged={converged} ahead_by={before['ahead']} behind_by={before['behind']} "
                 f"still_gap={after['gap']} rc={rc}" + (f" blocked={after['blocked'][0]}" if after["blocked"] else "")
                 + (f" waiting={','.join(waiting)}" if waiting else "")
                 + (f" errors={'; '.join(after['errors'])}" if after["errors"] else "") + "\n")
    checked = run_checkers()
    if converged or waiting:  # one failed space waits alone; the others' duties run (SYN-11)
        record["duties"] = {**run_duties(arrival=arrival), **checked}
    if converged:
        _write_atomic(RECORD, record)  # duties first, record last: a duty's artifact is newer than the record
    return record


def due(*, now: float | None = None, log: str | None = None) -> tuple[bool, str]:
    from jobs import awake
    now = time.time() if now is None else now
    if awake.in_dark_wake(log=log):
        return False, "dark wake: the lid is shut, nobody has arrived"
    with _exclusive() as free:
        if not free:
            return False, "a join is already running"
    attempt = _load(ATTEMPT)
    if attempt and now - float(attempt.get("at", 0)) < MIN_SPACING_S:
        return False, "attempted within the last ten minutes"
    last = float(_load(RECORD).get("joined_at") or 0)
    if not last:
        return True, "no join on record"
    wake = awake.last_full_wake(log=log)
    if wake and wake > last:
        return True, "woke since the last join"
    if attempt and not attempt.get("ok"):
        return True, "the last attempt did not converge"
    from actor_identity import this_actor
    if awake.awake_age(last, this_actor(), now=now, log=log) > REFRESH_AWAKE_H * 3600:
        return True, f"last join is over {REFRESH_AWAKE_H:g} waking hours old"
    return False, "joined since waking"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tick", action="store_true")
    ap.add_argument("--now", action="store_true")
    a = ap.parse_args()
    if a.tick:
        ok, why = due()
        if not ok:
            print(f"join: not due — {why}")
            for name, d in retry_failed().items():
                print(f"  retried duty {name}: rc={d['rc']} {d['seconds']}s  {d['last']}")
            for name, d in run_due_gated().items():
                print(f"  duty {name} (its window opened): rc={d['rc']} {d['seconds']}s  {d['last']}")
            return 0
        print(f"join: due — {why}")
    elif not a.now:
        ap.print_help()
        return 0
    rec = join()
    if rec.get("busy"):
        print("join: another join is running — not starting a second")
        return 0
    print(f"join: converged={rec['converged']} ahead_by={rec['ahead_by']} behind_by={rec['behind_by']}"
          + (f"\n  blocked: {rec['blocked'][0]}" if rec["blocked"] else "")
          + (f"\n  waiting: {', '.join(rec['failed_spaces'])}" if rec.get("failed_spaces") else ""))
    for name, d in (rec.get("duties") or {}).items():
        print(f"  duty {name}: rc={d['rc']} {d['seconds']}s  {d['last']}")
    return 0  # not converging is a condition; the record's age is what alarms


if __name__ == "__main__":
    raise SystemExit(main())
