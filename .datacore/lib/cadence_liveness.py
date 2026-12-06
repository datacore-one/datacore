#!/usr/bin/env python3
"""Write an artifact saying how many venture cadences are overdue.

WHY THIS IS ONLY A WRAPPER. `ventures/lib/cadence_engine.py` has computed
overdue cadences since it was written — `find_overdue_cadences()` does the
whole job. The detection was never missing. What was missing is the thing
this file adds: an artifact at a fixed path that a DIP-0035 job contract can
read, so that *nobody deciding to look* is no longer required.

That gap had a measured cost. On 2026-08-31, 49 cadences carried a recorded
last-run and 19 were stale past a week, 6 past ninety days. Among them:

    cto.daily.pr-review        136 days   (last run 2026-04-17)
    firm.weekly.portfolio-review 36 days

The first is the cadence whose entire job is catching unreviewed PRs — the
failure it was meant to catch went unnoticed because the catcher itself
stopped and nothing watched the catcher. The second is The Firm's own
portfolio review, whose log file carries a comment naming a next run that
never happened.

This is the closure mechanism in miniature (see
8-firm/1-tracks/ops/closure-diagnosis-2026-08-31.md): infrastructure must
leave an artifact and is checked; agent work asserts its own completion and
is not. A cadence is agent work, so it stopped silently for four months.

Usage:
    python3 cadence_liveness.py [--root DIR] [--grace-days N]
Artifact:
    ~/.datacore/state/cadence-liveness.log   (last line: "N cadence(s) overdue")
"""
from __future__ import annotations

import argparse
import re
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

LIB = Path(__file__).resolve().parent
VENTURES_LIB = LIB.parent / "modules" / "ventures" / "lib"
if str(VENTURES_LIB) not in sys.path:
    sys.path.insert(0, str(VENTURES_LIB))

OUT = Path.home() / ".datacore" / "state" / "cadence-liveness.log"

#: Days past due before a cadence counts as overdue for ALERTING purposes.
#: cadence_engine flags a daily cadence the day after it runs, which is
#: correct for "what should I do today" and far too twitchy for a contract
#: that pages someone. The grace is what separates "due" from "broken".
DEFAULT_GRACE = 3

#: SCHEDULER-SILENCE WINDOW (CAD-7). When checking whether an owner's
#: scheduler has stopped producing ANY cadence.run events at all, use a
#: consistent window regardless of cadence frequency.  A scheduler that
#: stopped 5 days ago is just as down for weekly cadences as for daily
#: ones, but `limit` (= frequency + grace) grows with the cadence — 1.25d
#: for daily, 8.75d for weekly — so the same silent scheduler would mark
#: daily cadences amber and weekly cadences red.  This fixed 26h window
#: makes the answer the same for every cadence of the same owner.
SCHEDULER_SILENCE = timedelta(hours=26)


def sunset_reviews(root: Path, today: date | None = None) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """Stage 7: every recurring commitment has a review date and sunsets by
    default. A venture may declare `cadence_reviews: {<cadence>: YYYY-MM-DD}`;
    this reports cadences past their review date (defend or drop) and cadences
    with no review date at all (the product's rule, unmet). Reported, not
    enforced: dropping a cadence is the owner's act."""
    import yaml
    today = today or date.today()
    past, undated = [], []
    for vy in sorted(root.glob("[0-9]*-*/venture.yaml")):
        try:
            v = yaml.safe_load(vy.read_text()) or {}
        except Exception:  # noqa: BLE001
            continue
        if str(v.get("status") or "").lower() == "archived":
            continue
        reviews = v.get("cadence_reviews") or {}
        names = set()
        for role in (v.get("roles") or {}).values():
            for lst in ((role or {}).get("cadences") or {}).values():
                for c in (lst or []):
                    names.add(str(c))
        for c in sorted(names):
            due = reviews.get(c)
            if not due:
                undated.append((vy.parent.name, c))
                continue
            try:
                d = date.fromisoformat(str(due))
            except ValueError:
                undated.append((vy.parent.name, c)); continue
            if d <= today:
                past.append((vy.parent.name, c, d.isoformat()))
    return past, undated


#: Principals whose cadences already have an executor in this fleet: those
#: whose principals.yaml entry declares `executors:` (here, the agent the
#: venture heartbeat runs as). Read from the install's own registry, so no
#: agent of ours is named in this file (INS-3). Every other owner's cadences are
#: `pending-rollout` until its host registers them (DIP-0050 P2b). Judging them
#: `late` before anything could run them is the "red by construction" this
#: file refused on 2026-09-05 -- now they are listed, not hidden.
#:
#: This decides only what a MISSING registration means (red for an executing
#: principal, grey otherwise). Every principal is judged from the same signed
#: records; none from cadence-log.yaml (CAD-3, CAD-4).
def _executing() -> set[str]:
    if str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))
    import roster
    return {name for name, p in roster.entries().items() if p.get("executors")}


EXECUTING = _executing()


def _members(space: Path) -> set[str] | None:
    """Actors that may write to this space (DIP-0046 §11), or None if undeclared."""
    import yaml
    try:
        doc = yaml.safe_load((space / ".datacore" / "members.yaml").read_text()) or {}
    except (OSError, ValueError):
        return None
    from cadence_engine import OWNER_ALIASES
    return {OWNER_ALIASES.get(str(m).lower(), str(m).lower()) for m in doc.get("members") or []}


def _sig_ok(e) -> bool:
    """A real signature by the actor's registered key -- not merely a non-empty field.

    On 2026-09-25 an agent hand-wrote two cadence.run "ok" records in 6-meridian
    with `sig` set to a copy of the event's own hash. Presence was all this judge
    checked; only the missing artifact sha kept them from counting.
    """
    from ledger.events import body_dict, canonical_bytes
    from ledger.keys import verify as verify_sig
    try:
        body = body_dict(e.seq, e.hlc, e.actor, e.type, e.payload, e.prev, hub=getattr(e, "hub", "") or "",
                         domain=getattr(e, "domain", "") or "")
        return bool(e.sig) and verify_sig(e.actor, canonical_bytes(body), e.sig)
    except Exception:  # noqa: BLE001 -- an unverifiable record is not a signed one
        return False


def _attests(space: Path, actor: str, metric: str) -> list[tuple[datetime, dict]]:
    """(time, payload) of an actor's signed metric.attest events of one metric, oldest first."""
    from ledger.events import from_line
    p = space / ".datacore" / "events" / f"{actor}.jsonl"
    out = []
    import taskledger
    if taskledger.switched(space):  # phase E: the frozen signed history below, plus the actor's log entries
        for entry in taskledger.log_entries(space):
            data = entry.get("data") or {}
            if (entry.get("type") == "metric.attest" and data.get("metric") == metric
                    and taskledger.actor(entry["writer"]) == actor):
                out.append((datetime.fromisoformat(entry["at"]).astimezone(timezone.utc), data))
    if not p.exists():
        return sorted(out, key=lambda r: r[0])
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = from_line(line.strip())
        except Exception:  # noqa: BLE001 -- a torn line is not a record
            continue
        if e.type == "metric.attest" and (e.payload or {}).get("metric") == metric and _sig_ok(e):
            out.append((datetime.fromtimestamp(float(str(e.hlc).split(".")[0]) / 1000, timezone.utc), e.payload))
    return sorted(out, key=lambda r: r[0])


def space_named(root: Path, name: str) -> Path | None:
    """The folder of a space named without its host-specific number ('personal' ->
    0-personal), or None unless exactly one folder answers to the name."""
    import re
    hits = [p for p in Path(root).iterdir() if p.is_dir() and not p.is_symlink()
            and (p.name == name or re.sub(r"^\d+-", "", p.name) == name)]
    return hits[0] if len(hits) == 1 else None


def _artifact_in_git(space: Path, rel: str, sha: str) -> bool:
    """The artifact a run recorded exists in git with exactly that content."""
    import hashlib
    import subprocess
    f = space / rel
    if f.is_file() and hashlib.sha256(f.read_bytes()).hexdigest() == sha:
        tracked = subprocess.run(["git", "-C", str(space), "ls-files", "--error-unmatch", rel],
                                 capture_output=True).returncode == 0
        dirty = subprocess.run(["git", "-C", str(space), "diff", "--quiet", "HEAD", "--", rel],
                               capture_output=True).returncode != 0
        if tracked and not dirty:
            return True
    commits = subprocess.run(["git", "-C", str(space), "log", "-n", "30", "--format=%H", "--", rel],
                             capture_output=True, text=True).stdout.split()
    for c in commits:
        blob = subprocess.run(["git", "-C", str(space), "show", f"{c}:{rel}"], capture_output=True).stdout
        if hashlib.sha256(blob).hexdigest() == sha:
            return True
    return False


_RESET = re.compile(r"resets\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),?\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(UTC\)", re.I)


def _quota_reset(payload: dict, at: datetime) -> datetime | None:
    """When a recorded usage limit resets, from its own words ("resets Oct 28, 2pm (UTC)"
    or "resets 2pm (UTC)"), in UTC; None when the record does not say."""
    m = _RESET.search(str(payload.get("reason") or ""))
    if not m:
        return None
    mon, day, hh, mm, ap = m.groups()
    hour = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
    if mon:
        try:
            d = datetime.strptime(f"{mon} {int(day)} {at.year}", "%b %d %Y").replace(
                hour=hour, minute=int(mm or 0), tzinfo=timezone.utc)
        except ValueError:
            return None
        return d.replace(year=at.year + 1) if d < at - timedelta(days=180) else d
    d = at.replace(hour=hour, minute=int(mm or 0), second=0, microsecond=0)
    return d if d > at else d + timedelta(days=1)


def scheduled_state(space: Path, venture: str, owner: str, role: str, freq: str, name: str,
                    today: date, *, executing: bool = False) -> tuple | None:
    """A cadence its owner's own scheduler runs (DIP-0050 P2): None while unregistered.

    ("red", days, why) | ("amber", 0, why) | ("green", 0, why). Judged only from the
    owner's SIGNED records: a registration naming the slug, and run records whose
    artifact is in git at the recorded sha256. The agent's word counts for nothing.

    `executing`: the owner's scheduler already runs in this fleet (EXECUTING), so
    a missing registration is not "pending rollout" -- it is a duty nobody runs,
    judged red until a signed run with its artifact says otherwise.
    """
    from cadence_engine import FREQUENCY_WINDOWS
    from cadence_schedule import slug as _slug
    regs = _attests(space, owner, "cadence.registration")
    if not regs and not executing:
        return None
    sl = _slug(venture, role, name)
    window = FREQUENCY_WINDOWS.get(freq, timedelta(days=1))
    if regs:
        registered_at, latest = regs[-1]
        if sl not in (latest.get("slugs") or {}):
            first = next((t for t, p in regs if p.get("slugs")), registered_at)
            if (datetime.now(timezone.utc) - first) < timedelta(hours=2):
                return ("amber", 0, f"not-registered yet: {owner} (within 2h)")
            return ("red", -1, f"not-registered: {owner}'s scheduler does not hold {sl}")
        since_reg = next((t for t, p in regs if sl in (p.get("slugs") or {})), registered_at)
    else:
        since_reg = None
    limit = window + window / 4
    now = datetime.now(timezone.utc)
    ends = [(t, p) for t, p in _attests(space, owner, "cadence.run")
            if p.get("slug") == sl and p.get("phase") == "end"]
    def where(p):  # a duty whose output lives in another space names it (Winston's briefing)
        return space_named(space.parent, p["artifact_space"]) if p.get("artifact_space") else space
    good = [t for t, p in ends if p.get("result") == "ok" and p.get("artifact") and where(p)
            and _artifact_in_git(where(p), p["artifact"], p.get("sha256", ""))]
    last_ok = max(good) if good else None
    anchor = last_ok or since_reg
    if anchor is None:
        return ("red", window.days, f"late: {owner} (never ran; no signed run with its artifact)")
    if now - anchor <= limit:
        return ("green", 0, f"ok: {owner}")
    last = ends[-1][1] if ends else {}
    days = (now - anchor - window).days
    # STOP DECAY (CAD-7): blocked, failed, and quota stops are the agent TRYING
    # and being stopped — the cadence is active, not forgotten. Amber while the
    # stop is fresh (the last run was within limit); red only when the agent has
    # stopped trying (no run within limit). A long streak of stops says "stuck",
    # not "overdue", and the log body shows the streak; the count should not.
    #
    # Quota with a named reset time (owner, 2026-10-28) is "waiting on quota",
    # not a failure — it will auto-resolve. Before the reset it waits; after it,
    # the duty has one window to really run.
    STOP_RESULTS = ("blocked", "quota", "failed")
    streak = None
    for t, p in reversed(ends):
        if p.get("result") not in STOP_RESULTS:
            break
        streak = t
    reset = _quota_reset(last, ends[-1][0]) if last.get("result") == "quota" and ends else None
    if reset is not None:
        if now < reset:
            return ("amber", 0, f"waiting on quota until {reset:%Y-%m-%d %H:%MZ} (usage limit, not a failure)")
        if now - reset <= limit:
            return ("amber", 0, f"usage limit reset at {reset:%Y-%m-%d %H:%MZ}; waiting for its next run")
        # SCHEDULER-SILENT after quota reset (CAD-7 extension): when the
        # owner's scheduler has stopped producing ANY cadence.run events,
        # the cadence is not individually overdue — the scheduler is down.
        # The "failed"/"blocked" and "ok" paths below have this check; the
        # quota-reset path was missing it, so a cadence whose quota reset
        # while the scheduler was down counted as overdue instead of amber.
        all_runs = _attests(space, owner, "cadence.run")
        if not any((now - t) <= SCHEDULER_SILENCE for t, p in all_runs):
            last_any = max(t for t, p in all_runs) if all_runs else ends[-1][0]
            return ("amber", 0,
                    f"quota reset at {reset:%Y-%m-%d %H:%MZ} but no runs at all since "
                    f"{last_any.date().isoformat()}: scheduler appears down ({owner})")
        # Days overdue measured from the RESET, not the anchor (which may be
        # ancient if the cadence was quota-blocked for weeks).  The error
        # message says "no real run since the reset" — the count should too.
        reset_days = max(0, (now - reset - window).days)
        return ("red", reset_days, f"late: no real run since the usage limit reset at {reset:%Y-%m-%d %H:%MZ}: {owner}")
    if last.get("result") in STOP_RESULTS and ends:
        if (now - ends[-1][0]) <= limit:
            # The cadence ran recently and was stopped. It is active, just stuck —
            # amber, regardless of how long the streak is. The log shows the streak.
            return ("amber", 0, f"{last['result']}: {last.get('reason', '')[:80]}")
        # The last recorded stop is old — nothing was recorded recently. But
        # before calling it red, check whether the owner's scheduler is down
        # (CAD-7 extension).  A scheduler outage that silences every cadence
        # of one owner is one cause, not one per cadence; the count should
        # not climb.  The "ok" path below catches the case where the last run
        # was green; this catches the case where the last run was a stop.
        all_runs = _attests(space, owner, "cadence.run")
        if not any((now - t) <= SCHEDULER_SILENCE for t, p in all_runs):
            return ("amber", 0,
                    f"{last['result']} but no runs at all since {ends[-1][0].date().isoformat()}: "
                    f"scheduler appears down ({owner})")
        # The agent has produced recent runs but this cadence is stale: red.
        # Days overdue is measured from the LAST RUN (when the agent stopped
        # trying), not from anchor (last_ok or since_reg).  A forever-blocked
        # cadence whose since_reg is months old would otherwise carry a large
        # day-count that sails past the grace filter, counting it as overdue
        # even though the agent ran yesterday and was merely blocked.  CAD-7.
        stop_days = max(0, (now - ends[-1][0] - window).days)
        return ("red", stop_days, f"late: no run recorded since {ends[-1][0].date().isoformat()} "
                                  f"(last recorded: {last['result']}): {owner}")
    if last.get("result") == "tripped":
        return ("red", days, f"tripped: {owner}")
    # SCHEDULER-SILENT (CAD-7 extension): when the last run was ok but
    # the owner has produced ZERO cadence.run events (any slug, any phase)
    # within the limit window, the scheduler itself is down — not an
    # individual cadence overdue.  Every cadence going red because the
    # scheduler stopped is noise; one "amber" per cadence with the date
    # of the silence is signal.  The log body shows the status; the count
    # should not climb for a scheduler outage.
    if last.get("result") == "ok" and ends:
        all_runs = _attests(space, owner, "cadence.run")
        recent_any = any((now - t) <= SCHEDULER_SILENCE for t, p in all_runs)
        if not recent_any:
            return ("amber", 0,
                    f"ok but no runs at all since {ends[-1][0].date().isoformat()}: "
                    f"scheduler appears down ({owner})")
    return ("red", days, f"late: {owner} ({'never ran' if not ends else 'last ' + str(last.get('result'))})")


#: A pause older than this is repeated as a reminder in every daily report.
PAUSE_REMIND_DAYS = 7


def _pause_note(root: Path, owner: str, sl: str, st) -> str:
    """'paused since <date> (would be: <state>)', and a reminder past a week."""
    would = "pending-rollout" if st is None else f"{st[0]}: {st[2]}"
    try:
        from cadence_schedule import pause_span
        span = pause_span(root, owner, sl)
    except Exception:  # noqa: BLE001 -- an undatable pause is still a pause
        span = None
    if not span:
        return f"paused (date unknown) (would be: {would})"
    days = (datetime.now(timezone.utc) - span[0]).days
    note = f"paused since {span[0].date().isoformat()} (would be: {would})"
    if days > PAUSE_REMIND_DAYS:
        note += f"; reminder: paused {days} days -- resume it or drop it"
    return note


def collect(root: Path, grace: int, today: date | None = None) -> list:
    """Red rows only: what the contract counts (see collect_states)."""
    return collect_states(root, grace, today)[0]


def collect_states(root: Path, grace: int, today: date | None = None) -> tuple[list, list]:
    """(red rows, grey rows) for every assigned cadence (DIP-0050 P1).

    Rows are (days, venture, role, frequency, cadence); an error row has days -1.
    Red: late (past due beyond grace), not-held (the owner is not a member of
    the space), and any venture whose ownership or history cannot be read.
    Grey, listed but never counted: reminder (a human owns it) and
    pending-rollout (an owner with no executor in this fleet yet).
    Keyed by `venture.yaml: name`, never by a machine's folder number.
    """
    import yaml
    from cadence_engine import HUMAN_OWNER, all_assignments
    from cadence_schedule import CONTINUOUS

    today = today or date.today()
    rows, grey = [], []
    try:
        from cadence_schedule import control as _control
        paused = {str(x) for x in (_control(root).get("paused") or [])}
    except Exception:  # noqa: BLE001 -- no control file: nothing is paused here to report
        paused = set()
    for space in sorted(root.glob("[0-9]*-*")):
        vy = space / "venture.yaml"
        if not vy.is_file():
            vy = space / ".datacore" / "venture.yaml"
        if not vy.is_file():
            continue
        # AN UNREADABLE VENTURE IS NOT AN ON-TIME ONE. Skipping it silently
        # made one bad YAML line turn a venture with overdue cadences into
        # "0 cadence(s) overdue" -- a green contract that checked nothing
        # (DatacoreSpec/NightshiftGates.lean, Cadence). It counts as a row,
        # like the engine error below; the type name only, never the content.
        try:
            data = yaml.safe_load(vy.read_text()) or {}
            if not isinstance(data, dict):
                raise ValueError("not a mapping")
        except Exception as exc:                # noqa: BLE001
            rows.append((-1, space.name, "?", "?", f"venture.yaml unreadable: {type(exc).__name__}"))
            continue
        # An archived venture is OFF (2026-09-04: forge, megaphone, fds,
        # datafund parked until PLUR runs well). Its cadence catalogue is not
        # a commitment; counting it made 34 "overdue" out of ventures nobody
        # had switched on. The runner and the heartbeat skip it; so does this.
        if str(data.get("stage", "")).lower() == "archived":
            continue
        roles = data.get("roles") or {}
        if not roles:
            continue
        venture = str(data.get("name") or space.name)
        try:
            owners = all_assignments(roles, data.get("defaults"))
        except Exception as exc:                # noqa: BLE001 -- OwnershipError, malformed roles
            rows.append((-1, venture, "?", "?", f"ownership: {exc}"))
            continue
        members = _members(space)
        for (role, freq, name), owner in sorted(owners.items()):
            if owner == HUMAN_OWNER:
                grey.append((0, venture, role, freq, f"{name} [reminder: {owner}]"))
            elif freq in CONTINUOUS:
                # A BOT LOOP, NOT A DUTY. The scheduler plans every_4h/every_15min
                # for nobody (cadence_schedule.CONTINUOUS, CAD-1) and cadence_engine
                # skips them, so "not registered" was red by construction
                # (2026-09-28, three meridian loops). Listed, never counted.
                grey.append((0, venture, role, freq, f"{name} [continuous: {owner}'s own loop, not a scheduled duty]"))
            elif members is not None and owner not in members:
                rows.append((-1, venture, role, freq, f"{name} [not-held: {owner} is not a member of this space]"))
            else:
                # EVERY PRINCIPAL IS JUDGED FROM SIGNED RECORDS (CAD-3, CAD-4).
                # Miles's duties used to be read from cadence-log.yaml, a file the
                # agent writes: one typed line turned a never-run duty green. The
                # log stays output only; what counts is his signed cadence.run end
                # whose artifact is in git -- the same test as everyone's.
                st = scheduled_state(space, venture, owner, role, freq, name, today,
                                     executing=owner in EXECUTING)
                from cadence_schedule import slug as _slug
                sl = _slug(venture, role, name)
                if paused & {"all", owner, sl}:
                    # PAUSE KEEPS A SHADOW (DIP-0050, CAD-10): listed grey with
                    # what it would have been, never counted, and never silent.
                    grey.append((0, venture, role, freq, f"{name} [{_pause_note(root, owner, sl, st)}]"))
                    continue
                if st is None:
                    grey.append((0, venture, role, freq, f"{name} [pending-rollout: {owner}]"))
                elif st[0] == "red":
                    if st[1] >= 0 and st[1] <= grace:
                        grey.append((0, venture, role, freq,
                                     f"{name} [within {grace}d grace: would be: {st[2]}]"))
                    else:
                        rows.append((st[1], venture, role, freq, f"{name} [{st[2]}]"))
                elif st[0] == "amber":
                    grey.append((0, venture, role, freq, f"{name} [{st[2]}]"))
    rows.sort(reverse=True)
    return rows, grey


def duty_owner(root: Path, venture: str, role: str, freq: str, name: str) -> str | None:
    """Who owns one duty, named as collect_states names it (a trailing "[state]" is ignored).

    The morning repair hands a red duty to ITS agent (CAD-6); addressing every red
    duty to miles sent Tris's geo-research to the wrong agent.
    """
    import yaml
    from cadence_engine import all_assignments
    name = str(name).split(" [", 1)[0]
    for space in sorted(Path(root).glob("[0-9]*-*")):
        for vy in (space / "venture.yaml", space / ".datacore" / "venture.yaml"):
            if not vy.is_file():
                continue
            try:
                data = yaml.safe_load(vy.read_text()) or {}
                if str(data.get("name") or space.name) != venture:
                    break
                return all_assignments(data.get("roles") or {}, data.get("defaults")).get((role, freq, name))
            except Exception:  # noqa: BLE001 -- an unreadable venture names no owner
                return None
    return None


def _unrunnable(root: Path, spaces: set[str]) -> dict[str, str]:
    """For each space with overdue cadences, WHY nothing is running them.

    Eight cadences in one space going overdue on one day is one cause, and the
    count never said which. 6-meridian's sat overdue from 2026-09-15 and
    alerted daily for a week. The first explanation written here was wrong --
    it said the executing host did not carry the space, from an `ls` that a
    `head -12` had truncated. The space was there all along.

    The heartbeat had been stating the real reason every thirty minutes, in a
    journal nobody reads: "venture skipped: 6-meridian: Invalid venture
    configuration: roles". On 2026-09-15 the loader began rejecting unsupported
    cadence frequencies (ventures 51892ee), and that venture had declared
    `every_15min` and `every_4h` since April. The rejection is per VENTURE, so
    two unsupported keys stopped eight valid daily cadences as well.

    So this asks the loader itself, and reports field paths -- never values,
    which is the loader's own rule for diagnostics.
    """
    out: dict[str, str] = {}
    try:
        lib = Path(__file__).resolve().parent.parent / "modules" / "ventures" / "lib"
        if str(lib) not in sys.path:
            sys.path.insert(0, str(lib))
        import yaml
        from pydantic import ValidationError
        from venture_loader import VentureConfig
    except Exception:  # noqa: BLE001 -- no loader here means no diagnosis, not a crash
        return out
    # `spaces` holds venture names (rows are keyed by name); find each file by
    # the name it declares, not by a machine's folder number.
    for cfg in sorted(root.glob("[0-9]*-*/venture.yaml")):
        try:
            name = str((yaml.safe_load(cfg.read_text()) or {}).get("name") or cfg.parent.name)
        except Exception:  # noqa: BLE001 -- the unreadable case is already its own row
            name = cfg.parent.name
        if name not in spaces:
            continue
        try:
            VentureConfig.model_validate(yaml.safe_load(cfg.read_text()) or {})
        except ValidationError as exc:
            where = sorted({".".join(str(x) for x in e["loc"]) + ": " + e["msg"].replace("Value error, ", "")
                            for e in exc.errors(include_input=False, include_url=False)})
            out[name] = ("venture.yaml is REJECTED by the loader, so the heartbeat skips the "
                         "whole venture and none of its cadences can run — " + "; ".join(where[:4]))
        except Exception as exc:  # noqa: BLE001
            out[name] = f"venture.yaml could not be read ({type(exc).__name__})"
    return out


def _prime_key_cache() -> bool:
    """Ensure the key registry cache is valid before signature verification.

    ledger.keys._cached() stores the result of reading principals.yaml even
    when the read fails (returns empty dicts).  A transient read failure
    (fleet sync, disk IO) permanently poisons the cache for the process
    lifetime, making _sig_ok return False for events whose signatures are
    valid — which can flip a cadence from amber to red.

    This primes the cache with a fresh read, retrying on failure, so the
    cache never holds a poisoned empty value when collect_states runs.
    """
    import time as _time
    import ledger.keys as _lk
    for attempt in range(3):
        _lk._FILE_CACHE.clear()
        principals = _lk._principals()
        if principals.get("verify_keys"):
            return True
        if attempt < 2:
            _time.sleep(0.2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.environ.get("DATACORE_ROOT")
                    or str(Path.home() / "Data"))
    ap.add_argument("--grace-days", type=int, default=DEFAULT_GRACE)
    a = ap.parse_args()

    _prime_key_cache()
    root = Path(a.root).expanduser()
    today = date.today()
    rows, grey = collect_states(root, a.grace_days)
    OUT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = [f"=== {today.isoformat()} cadence liveness "
             f"(grace {a.grace_days}d) ==="]
    for days, venture, role, freq, name in rows:
        lines.append(f"  {days:5}d  {venture:<12} {role}.{freq}.{name}")
    # GREY: assigned, visible, not counted (DIP-0050 P1). A cadence nobody runs
    # yet is listed with its owner instead of vanishing, as Tris's did.
    for _d, venture, role, freq, name in grey:
        lines.append(f"  grey   {venture:<12} {role}.{freq}.{name}")
    # WHY, PER SPACE, ONCE. Eight cadences in one space going overdue on the
    # same day is one cause, not eight, and the count alone never said which.
    # 6-meridian's eight sat overdue from 2026-09-15 and alerted daily: the
    # space is simply not cloned on the host that ticks cadences, so nothing
    # could ever have run them and no amount of waiting would change it. An
    # alert that cannot be acted on gets read as noise, and then the next one
    # does too.
    for space_name, why in sorted(_unrunnable(root, {r[1] for r in rows}).items()):
        lines.append(f"  note: {space_name} — {why}")
    # LAST LINE IS THE CONTRACT. Anchored so a report listing overdue
    # cadences can never pass by containing a 0 somewhere in a name.
    _past, _undated = sunset_reviews(root, today)
    for _sp, _c, _d in _past:
        lines.append(f"  past review: {_sp} {_c} (review due {_d})")
    lines.append(f"{len(rows)} cadence(s) overdue; sunset review: {len(_past)} past due, {len(_undated)} without a review date")
    OUT.write_text("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
