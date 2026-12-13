#!/usr/bin/env python3
"""Winston catches delegation gaps: delegated work that should have happened and did not.

Why (owner, 2026-11-03): a delegated task whose agent never runs leaves no
failure and no record. If Data's machine is down, nothing is attempted, so
nothing fails. And only the dispatcher read a task's start time. Nothing asked
"should this have happened by now?", and nothing made Winston read results.

Across every space on the task ledger (DIP-0034; its marker says `taskledger`), an open task (TODO, NEXT,
WAITING) is a gap when it is:

  not_picked_up  assigned to an agent (or to a runner), never attempted, GRACE after its start
                 (`scheduled`, else its creation);
  stuck          held (claimed) and not finished STUCK after the claim;
  gave_up        held for a person after its check failed (WAITING "a person: the check failed ...");
  no_assignee    tagged AI and assigned to nobody, so no runner will ever take it.

A task addressed to a person (principals.yaml kind: human) is the owner's
list, not a gap.

BOUNDARY: it reads; it never claims, releases or writes a ledger line. The judge is not the worker: it reads
the ledger, not the agents' own reports. (The one write is the hourly cycle's sync of a space holding an open
owner request, so a claim made minutes earlier is seen.)

    delegation_watch.py check    [--root ~/Data] [--dry-run] [--json]
    delegation_watch.py briefing [--root ~/Data]          # one line for /today
    delegation_watch.py who      [--root ~/Data] [--json] # who has what, across spaces

`check` sends through this host's alert route (job_verify._send_command, as
agent_presence_check does), one message per cycle for the NEW gaps and one for
gaps that cleared. State: ~/.datacore/state/delegation-watch-alerts.json. It
writes the full list to ~/.datacore/state/delegation-watch.json for the job
checker and the briefing. Exit 0 unless the read failed for a space (1).
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

STATE_DIR = Path.home() / ".datacore" / "state"
DEFAULT_STATE = STATE_DIR / "delegation-watch-alerts.json"
DEFAULT_ARTIFACT = STATE_DIR / "delegation-watch.json"
GRACE_MS = 2 * 3600 * 1000
STUCK_MS = 24 * 3600 * 1000
GAVE_UP_MS = 7 * 24 * 3600 * 1000
GAVE_UP = "gave up after"
LABEL = {"not_picked_up": "not picked up", "stuck": "claimed, not finished",
         "gave_up": "given up after 3 failures", "no_assignee": "addressed to nobody"}



def _hlc_ms(text) -> int | None:
    try:
        return int(str(text).split(".", 1)[0])
    except (TypeError, ValueError):
        return None


def _event_ms(item, verb: str) -> int | None:
    """When the LAST applied `verb` (item.create, item.claim) happened, from the item's history."""
    for line in reversed(getattr(item, "history", None) or []):
        if f" {verb}: applied" in line:
            return _hlc_ms(line.split(" ", 1)[0])
    return None


def _start_ms(item) -> int | None:
    """When the work could start: its `scheduled` date, else when it was created."""
    return _iso_ms((item.payload or {}).get("scheduled")) or _event_ms(item, "item.create")


def _default_kind_of(name):
    from actor_identity import principal_of
    try:
        return (principal_of(str(name))[1] or {}).get("kind")
    except Exception:  # noqa: BLE001 -- an unknown name is not an agent
        return None


def _hours(ms: int) -> str:
    h = ms / 3_600_000
    return f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} days"


class LedgerTasks(dict):
    """A space's task ledger: task id -> task, plus when each holder claimed it and who confirmed it DONE."""

    def __init__(self, space):
        import taskledger
        events = taskledger.load(space)[0]
        super().__init__(taskledger.fold(events)[0])
        self.claimed, self.confirmed = {}, {}
        for e in sorted(events, key=taskledger.order):
            if e["type"] == "claim":
                self.claimed[e["task"]] = e["at"]
            elif e["type"] == "set" and (e.get("data") or {}).get("state") == "DONE":
                self.confirmed[e["task"]] = (e["writer"], e["at"])


class _RequestView:
    """One task-ledger task in the request reports' terms: status, owner (who worked it), history lines."""

    def __init__(self, t, claimed_at, confirmed=None):
        self.id, self.title = t["id"], t.get("title")
        gave_up = t["state"] == "WAITING" and str(t.get("waiting_for") or "").startswith("a person: the check failed")
        self.status = ("dismissed" if gave_up or t["state"] == "CANCELLED" else "verified" if t["state"] == "DONE"
                       else "completed" if t["state"] == "REVIEW" else "claimed" if t.get("holder") else "created")
        self.closed_reason = (f"{GAVE_UP} {t['waiting_for'].split('failed ', 1)[-1]}" if gave_up
                              else "cancelled" if t["state"] == "CANCELLED" else None)
        self.payload = {k: v for k, v in t.items() if k not in ("id", "title", "state", "holder")}
        import taskledger
        self.owner = taskledger.actor(t.get("worker"))  # who worked it (its actor, any machine)
        lines = []
        for verb, at in (("item.create", t.get("created")), ("item.claim", claimed_at)):
            ms = _iso_ms(at)
            if ms is not None:
                lines.append(f"{ms}.0000 {verb}: applied")
        if confirmed and t["state"] == "DONE":  # who confirmed it, in the line _checker reads
            lines.append(f"{_iso_ms(confirmed[1]) or 0}.0000 {taskledger.actor(confirmed[0])} item.verify: applied")
        self.history = lines


def _iso_ms(value) -> int | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value)[:25] if "T" in str(value) else str(value)[:10] + "T00:00:00+00:00")
    except ValueError:
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp() * 1000)


def _gaps_in_tasks(space: str, tasks: "LedgerTasks", *, now_ms, kind_of, grace_ms, stuck_ms) -> list[dict]:
    out = []
    for iid in sorted(tasks):
        t = tasks[iid]
        if t["state"] not in ("TODO", "NEXT", "WAITING"):
            continue
        assignee = t.get("assignee") or t.get("runner")
        tags = t.get("tags") or []
        if assignee and kind_of(assignee) == "human":
            continue                      # the owner's own list
        base = {"space": space, "id": iid, "title": t.get("title"), "assignee": assignee}
        if t["state"] == "WAITING" and str(t.get("waiting_for") or "").startswith("a person: the check failed"):
            out.append({**base, "kind": "gave_up", "since_ms": None, "detail": str(t["waiting_for"])[:300]})
        elif t.get("holder"):
            claimed = _iso_ms(tasks.claimed.get(iid))
            if claimed is not None and now_ms - claimed > stuck_ms:
                out.append({**base, "kind": "stuck", "since_ms": claimed,
                            "detail": f"claimed {_hours(now_ms - claimed)} ago, not finished"})
        elif not assignee:
            if "AI" in (tags if isinstance(tags, list) else str(tags).split(":")):
                out.append({**base, "kind": "no_assignee", "since_ms": _iso_ms(t.get("created")),
                            "detail": "no assignee: no dispatcher will take it"})
        elif t["state"] != "WAITING" and not t.get("attempt"):
            start = _iso_ms(t.get("scheduled")) or _iso_ms(t.get("created"))
            if start is not None and now_ms - start > grace_ms:
                out.append({**base, "kind": "not_picked_up", "since_ms": start,
                            "detail": f"due {_hours(now_ms - start)} ago, never picked up"})
    return out


def gaps_in(space: str, state: "LedgerTasks", *, now_ms: int, kind_of: Callable = _default_kind_of,
            grace_ms: int = GRACE_MS, stuck_ms: int = STUCK_MS) -> list[dict]:
    """The gaps of one space's task ledger."""
    return _gaps_in_tasks(space, state, now_ms=now_ms, kind_of=kind_of, grace_ms=grace_ms, stuck_ms=stuck_ms)


# ── outcome measures: does delegation work (audit 2026-11-15) ────────────────
DAY_MS = 24 * 3600 * 1000
DEFAULT_OUTCOME = STATE_DIR / "delegation-outcome.txt"


def outcomes(folded: dict, *, now_ms: int, days: int = 7, kind_of: Callable = _default_kind_of) -> dict:
    """Of the work delegated to agents that could start between `days` days ago
    and one day ago: how much was finished, closed by a person, given up, or is
    still open. A day's grace, because work delegated an hour ago is not late.

    `share` is (finished + closed) / total, or None when nothing was delegated:
    no work is not a score of 100%.
    """
    counts = {"finished": 0, "closed": 0, "gave_up": 0, "open": 0}
    not_done = []
    for space, state in sorted(folded.items()):
        for iid in sorted(state):
            it = _RequestView(state[iid], state.claimed.get(iid), state.confirmed.get(iid))
            p = it.payload or {}
            assignee, runner = p.get("assignee"), p.get("runner")
            if not (assignee or runner):  # unassigned work is the owner's backlog, not a delegation
                continue
            if assignee and kind_of(assignee) == "human" and not runner:
                continue                  # the owner's own list
            start = _start_ms(it)
            if start is None or not (now_ms - days * DAY_MS <= start <= now_ms - DAY_MS):
                continue
            if it.status in ("completed", "verified"):
                kind = "finished"
            elif it.status == "dismissed" and str(it.closed_reason or "").startswith(GAVE_UP):
                kind = "gave_up"
            elif it.status == "dismissed":
                kind = "closed"
            else:
                kind = "open"
            counts[kind] += 1
            if kind in ("gave_up", "open"):
                not_done.append({"space": space, "id": iid, "title": it.title,
                                 "assignee": assignee or runner, "kind": kind})
    total = sum(counts.values())
    return {**counts, "total": total, "days": days, "not_done": not_done,
            "share": (counts["finished"] + counts["closed"]) / total if total else None}


def task_lists(root, *, check: Callable | None = None, spaces=None) -> dict:
    """Does each space's task list match the ledger? {ok, differs, unchecked}.

    `check` is `org_readonly.trial_check`: its last line is the verdict. A space
    whose check could not run is `unchecked` with the reason -- never ok.
    """
    if check is None:
        from org_readonly import trial_check as check
    if spaces is None:
        spaces = ledger_spaces(root)
    out = {"ok": [], "differs": {}, "unchecked": {}}
    for space in spaces:
        lines: list[str] = []
        try:
            rc = check(space, lines.append)
        except Exception as exc:  # noqa: BLE001 -- named, never counted as matching
            out["unchecked"][space.name] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if rc == 0:
            out["ok"].append(space.name)
        else:
            out["differs"][space.name] = lines[-1] if lines else "the check failed and said nothing"
    return out


def outcome_lines(m: dict, lists: dict) -> list[str]:
    """Two plain lines: the day's answer to "does delegation work"."""
    if m["total"]:
        done = m["finished"] + m["closed"]
        a = (f"delegations {m['days']}d: {done} of {m['total']} finished or closed by a person "
             f"({round(100 * m['share'])}%); {m['gave_up']} given up, {m['open']} still open")
    else:
        a = f"delegations {m['days']}d: no delegated work had a day to run"
    n = len(lists["ok"]) + len(lists["differs"]) + len(lists["unchecked"])
    b = f"task lists: {len(lists['ok'])} of {n} match the ledger"
    if lists["differs"]:
        def short(name, line):
            tail = line.split(" task(s), ", 1)[1] if " task(s), " in line else line
            return f"{name} ({tail})"
        b += "; differs: " + ", ".join(short(k, v) for k, v in sorted(lists["differs"].items()))
    if lists["unchecked"]:
        b += "; could not check: " + ", ".join(sorted(lists["unchecked"]))
    return [a, b]


def ledger_spaces(root, switched=True) -> list[Path]:
    """Every space under `root` on the task ledger (its marker says `taskledger`). With switched=False, only those
    not switched to delegation.py (its own marker, fat-loss step 11): this module's scheduled commands leave a
    switched space to the new code. The default stays every space for the Hermes plugin copy deployed by hand."""
    import taskledger
    from delegation import on
    return [p for p in sorted(Path(root).glob("[0-9]*-*"))
            if p.is_dir() and taskledger.switched(p) and (switched or not on(p))]


def states(root, switched=True) -> tuple[dict, dict]:
    """({space name: its tasks}, {space name: why its read failed}) for every task-ledger space."""
    out, errors = {}, {}
    for space in ledger_spaces(root, switched):
        try:
            out[space.name] = LedgerTasks(space)
        except Exception as exc:  # noqa: BLE001 -- named, never skipped silently
            errors[space.name] = f"{type(exc).__name__}: {exc}"
    return out, errors


def scan(root, *, now_ms: int | None = None, kind_of: Callable = _default_kind_of,
         **limits) -> tuple[list[dict], dict]:
    """(gaps across every task-ledger space, {space: why its read failed})."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    folded, errors = states(root)
    found = []
    for name, state in folded.items():
        found += gaps_in(name, state, now_ms=now, kind_of=kind_of, **limits)
    return found, errors


# ── Who has what (Winston path step 3, owner goal 2026-11-05) ─────────────────
# Winston's read tool: every open task across spaces, by assignee and status.
# Same read as the gap check above; it reads and never writes.

OPEN = ("created", "claimed")


def who_has_what(folded: dict, *, now_ms: int) -> list[dict]:
    rows = []
    for space in sorted(folded):
        for iid, t in sorted(folded[space].items()):
            if t["state"] not in ("TODO", "NEXT", "WAITING"):
                continue
            since = _iso_ms(folded[space].claimed.get(iid)) if t.get("holder") else (
                _iso_ms(t.get("scheduled")) or _iso_ms(t.get("created")))
            rows.append({"assignee": t.get("assignee") or t.get("runner") or "(nobody)",
                         "status": "claimed" if t.get("holder") else "created", "space": space, "id": iid,
                         "title": t.get("title"), "since_ms": since,
                         "age": ("?" if since is None else _hours(now_ms - since) if since <= now_ms
                                 else f"due in {_hours(since - now_ms)}")})
    return rows


# ── An agent that paused itself (issue #296, owner 2026-11-06) ────────────────
# A login, credit or usage-limit failure stops an agent's run (taskrun: the run
# record's `stopped: usage limit`, the task held with the reason); its tasks stay
# queued. On 2026-11-06 Tris paused at 17:21 (OpenRouter 402), Winston filed the
# owner's request for her at 21:11 and said "Tris has it", and nobody told the
# owner. The failure is in the space's log: the agent's latest run record held a
# task for an access or usage failure, with no run of its after it that went on.
# Reads only.

def _pause_why(error: str) -> str | None:
    import claim_backoff
    if claim_backoff.is_usage_limit(error):
        return "the model usage limit was reached"
    if any(m in error.lower() for m in claim_backoff.CREDIT_MARKERS):
        return "out of model credit"
    if claim_backoff.is_access_failure(error):
        return "its model login failed"
    return None


def pauses_from(entries) -> dict:
    """{actor: {since_ms, retry_ms, why}} for each agent whose latest run record held a task for an access or usage
    failure (taskrun's `run` entries in a space's log). A later run record of the agent without one ends it."""
    import claim_backoff
    import taskledger
    probe_ms = int(claim_backoff.PROBE_AFTER.total_seconds() * 1000)
    runs: dict[tuple, dict] = {}  # one run writes one record per space: they are judged together
    for e in entries:
        data, at = e.get("data") or {}, _iso_ms(e.get("at"))
        if e.get("type") != "run" or at is None:
            continue
        actor = taskledger.actor(e["writer"])
        r = runs.setdefault((actor, data.get("run") or e["at"]), {"actor": actor, "at": at, "tasks": [], "limit": False})
        r["at"] = max(r["at"], at)
        r["tasks"] += data.get("tasks") or []
        r["limit"] |= data.get("stopped") == "usage limit"
    out: dict[str, dict | None] = {}
    for r in sorted(runs.values(), key=lambda r: r["at"]):
        if not r["tasks"] and not r["limit"]:
            continue                      # nothing was attempted: says nothing about the model
        held = [str(t.get("why") or "") for t in r["tasks"] if t.get("outcome") == "held"]
        why = next((w for w in map(_pause_why, held) if w), None)
        if why is None and r["limit"]:
            why = "the model usage limit was reached"
        if why is None:
            out[r["actor"]] = None        # the run went on, or failed for an ordinary reason: the model ran
            continue
        cur = out.get(r["actor"])
        out[r["actor"]] = {"since_ms": cur["since_ms"] if cur else r["at"], "retry_ms": r["at"] + probe_ms, "why": why}
    return {a: p for a, p in out.items() if p}


def pauses(root, **_kw) -> dict:
    """pauses_from over every task-ledger space's log; a space that cannot be read is skipped."""
    import taskledger
    entries = []
    for space in ledger_spaces(root):
        try:
            entries += [e for e in taskledger.log_entries(space) if e.get("type") == "run"]
        except Exception:  # noqa: BLE001 -- the gap check names unreadable spaces
            continue
    return pauses_from(entries)


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pause_text(actor: str, p: dict) -> str:
    return (f"⏸ {_person(actor)} cannot take work: {p['why']} (since {_clock(p['since_ms'])}). "
            f"Their tasks stay queued; {_person(actor)} retries by itself about {_clock(p['retry_ms'])}, "
            f"or sooner once the cause is fixed and the pause is cleared on their host.")


def who_text(rows: list[dict], errors: dict, per_person: int = 8, pauses: dict | None = None) -> str:
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["assignee"], []).append(r)
    lines = [pause_text(a, p) for a, p in sorted((pauses or {}).items())]
    for who in sorted(by, key=lambda w: (-len(by[w]), w)):
        mine = sorted(by[who], key=lambda r: (r["status"] != "claimed", -(r["since_ms"] or 0)))
        claimed = sum(r["status"] == "claimed" for r in mine)
        lines.append(f"{who}: {len(mine)} open ({claimed} claimed, {len(mine) - claimed} waiting)")
        for r in mine[:per_person]:
            state = "working" if r["status"] == "claimed" else "waiting"
            age = r["age"] if r["age"].startswith("due in") else f"{state} {r['age']}"
            lines.append(f"  - {age}: {r['title'][:90]} [{r['space']} {r['id']}]")
        if len(mine) > per_person:
            lines.append(f"  … and {len(mine) - per_person} more")
    if not rows:
        lines.append("Nobody has open delegated work.")
    for space, why in sorted(errors.items()):
        lines.append(f"{space} could not be read ({why[:120]}): its work is not in this list.")
    return "\n".join(lines)


# ── Filing only where the agent listens (Winston path step 4, owner goal 2026-11-05) ──
# The smaller of the two fixes: rather than every agent watching every space,
# Winston files a delegation only in a space the assignee's dispatcher reads.
# Each agent's listening repositories are declared in principals.yaml
# (`listens_in`, by repository name: the pods name their folders differently).

def _repo_of(space_dir: Path) -> str | None:
    import subprocess
    try:
        url = subprocess.run(["git", "-C", str(space_dir), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    name = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return name[:-4] if name.endswith(".git") else (name or None)


def _entry_of(name):
    from actor_identity import principal_of
    try:
        return principal_of(str(name))[1]
    except Exception:  # noqa: BLE001 -- an unknown name is nobody's
        return None


def listening_problem(space_dir: Path, payload: dict, *, repo_of: Callable = _repo_of,
                      entry_of: Callable = _entry_of) -> str | None:
    """Why a delegation filed in `space_dir` would never be picked up, or None.

    Only a new delegation to an AGENT that declares where it listens is judged.
    The owner's own items, org mirrors, and a space whose repository cannot be
    told are left alone: this refuses only what is known to be unreachable."""
    if not isinstance(payload, dict) or payload.get("org"):
        return None
    who = payload.get("assignee") or payload.get("runner")
    entry = entry_of(who) if who else None
    if not entry or entry.get("kind") != "agent" or not entry.get("listens_in"):
        return None
    repo = repo_of(Path(space_dir))
    if not repo or repo in entry["listens_in"]:
        return None
    return (f"{who} does not listen in {Path(space_dir).name} ({repo}); its dispatcher reads "
            f"{', '.join(entry['listens_in'])}. File it there, with a pointer to where the work lives.")


def _agent_names() -> set[str]:
    """Every person's and agent's name in this install's registry (roster), plus
    the overnight module's writer name. Shipped code names nobody of ours (INS-3)."""
    try:
        import roster
        names = {str(n).lower() for n, p in roster.entries().items()
                 if isinstance(p, dict) and p.get("kind") in ("agent", "human")}
    except Exception:  # noqa: BLE001 -- an unreadable registry names nobody; the check still runs
        names = set()
    return {"nightshift"} | names


_COUNTED = re.compile(r"(grep\s+(-\w*\s+)*-\w*c|wc\s+-l)")
_COMPARED = re.compile(r"-(ge|gt|eq)\s+\"?\d")
_PR_SEARCH = ("api.github.com", "gh pr ")
_CHECK_EXAMPLE = ("For example: test -s <new file> && grep -qi '<a term done_when requires>' <file> "
                  "&& test $(grep -c '^- ' <file>) -ge 3")


def clean_check(check) -> str:
    """A check as a shell will read it. Winston's 2026-11-07 check arrived HTML-escaped
    (`&amp;&amp;`), which no shell runs, so it could never pass."""
    return html.unescape(str(check or "")).strip()


def _covered(word: str, trivial: set[str]) -> bool:
    """A word that is a title word, an agent name, or a variant of one ("down" in
    "downtime", "prevent" in "prevention")."""
    return word in trivial or any(
        min(len(word), len(t)) >= 4 and (t.startswith(word) or word.startswith(t)) for t in trivial)


def _trivial_pattern(pat: str, trivial: set[str]) -> bool:
    """A grep pattern any note on the topic matches. An alternation is only as strong as
    its weakest branch: `(down|offline)` passes on "down" alone."""
    for branch in re.split(r"\|", pat):
        w = _words(branch)
        if not w or all(_covered(x, trivial) for x in w):
            return True
    return False


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(s).lower()))


def _grep_patterns(check: str) -> list[str]:
    """The pattern each grep/rg in a check looks for (its first non-option argument)."""
    try:
        toks = list(shlex.shlex(check, posix=True, punctuation_chars=True))
    except ValueError:
        return []
    out, i = [], 0
    while i < len(toks):
        if toks[i] in ("grep", "rg", "egrep"):
            j = i + 1
            while j < len(toks) and toks[j] not in ("&&", "||", "|", ";"):
                t = toks[j]
                if t in ("-e", "--regexp") and j + 1 < len(toks):
                    out.append(toks[j + 1])
                    break
                if not t.startswith("-"):
                    out.append(t)
                    break
                j += 1
            i = j
        i += 1
    return out


def check_problem(payload: dict) -> str | None:
    """Why the check on an owner's request would pass whatever the result says, or None.

    Issue #298 (2026-11-07): Winston filed `test -s F && grep -qi tris F && grep -qi
    data F` for a note comparing Tris and Data. Any note on the topic passes it.
    Only items asked for by the owner are judged; everything else is left alone."""
    if not isinstance(payload, dict) or not payload.get("asked_by"):
        return None
    check = clean_check(payload.get("check"))
    if not check:
        return ("an owner's request needs a `check`: a shell command, run from the space "
                "folder, that passes only when the result says what done_when asks. "
                + _CHECK_EXAMPLE)
    if any(s in check for s in _PR_SEARCH):
        return None
    trivial = _words(payload.get("title")) | _words(payload.get("assignee")) | _agent_names()
    content, weak = 0, []
    for pat in _grep_patterns(check):
        if not _trivial_pattern(pat, trivial):
            content += 1
        else:
            weak.append(pat)
    if _COUNTED.search(check) and _COMPARED.search(check):
        content += len(_COMPARED.findall(check))
    if content >= 2:
        return None
    said = f" It only looks for {', '.join(repr(p) for p in weak)}, words from the title or agent names." if weak else ""
    return ("the check would pass for any file on the topic, whatever it says." + said
            + " It needs at least two tests of what the result must contain: a grep for a "
            "specific term, heading or finding that done_when requires, or a count compared "
            "with a number (grep -c ... -ge N). " + _CHECK_EXAMPLE)


def _load(path: Path) -> dict:
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _save(path: Path, data) -> None:
    from file_utils import atomic_write_text
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(Path(path), json.dumps(data, indent=2, sort_keys=True) + "\n")


def _key(g) -> str:
    return f"{g['space']}/{g['id']}"


def _message(new: list[dict], limit: int = 12) -> str:
    by = {}
    for g in new:
        by.setdefault(g["kind"], []).append(g)
    head = ", ".join(f"{len(v)} {LABEL[k]}" for k, v in sorted(by.items()))
    lines = [f"⚠️ Delegation gaps: {len(new)} new ({head})."]
    for g in new[:limit]:
        lines.append(f"- {g['title'][:80]} [{g['space']}, {g['assignee'] or 'nobody'}]: {g['detail'][:160]}")
    if len(new) > limit:
        lines.append(f"…and {len(new) - limit} more in {DEFAULT_ARTIFACT}")
    return "\n".join(lines)[:3400]


def _send_default(text: str) -> bool:
    import job_verify
    return job_verify._send_command(text)


def _send_owner(text: str) -> bool:
    """A report on the owner's OWN request goes to the owner's 1:1 chat with
    Winston, where they asked -- not the alert route, which posts only to The
    Firm group (2026-11-06: a verified request was recorded as told and never
    seen). Gaps stay alerts. False (retried next run) when it was not delivered."""
    import job_verify
    if not job_verify.WINSTON_SEND.exists():
        return False
    try:
        r = subprocess.run([sys.executable, str(job_verify.WINSTON_SEND)], input=text,
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def alert(found: list[dict], *, state_path=DEFAULT_STATE, send: Callable[[str], bool] | None = None,
          read=None) -> dict:
    """One message for the new gaps, one for those that cleared. Only a space read on this run can clear (a space
    switched to delegation.py is no longer read here, delegation review 13 December). {alerted, cleared, unsent}."""
    send = send or _send_default
    st = _load(state_path)
    open_ = st.get("open") or {}
    now = {_key(g): g for g in found}
    new = [g for k, g in now.items() if k not in open_]
    gone = [k for k in open_ if k not in now and (read is None or k.split("/", 1)[0] in read)]
    alerted, cleared, unsent = [], [], []
    if new:
        if send(_message(new)):
            alerted = [_key(g) for g in new]
            for g in new:
                open_[_key(g)] = {"kind": g["kind"], "title": g["title"]}
        else:
            unsent += [_key(g) for g in new]
    if gone:
        names = "; ".join(open_[k]["title"][:60] for k in gone[:10])
        if send(f"✅ Delegation gaps cleared: {len(gone)} ({names}{'…' if len(gone) > 10 else ''})."):
            cleared = gone
            for k in gone:
                del open_[k]
        else:
            unsent += gone
    _save(state_path, {"open": open_})
    return {"alerted": alerted, "cleared": cleared, "unsent": unsent}


# ── Follow-through on the owner's requests (Winston path step 5, owner goal 2026-11-05) ──
# An owner request is an item Winston filed from the owner's message, marked
# `asked_by` (the person who asked) in its payload. Not `requested_by`: the claim
# gate reserves that for the filing principal. Each one that ends is reported to the owner
# ONCE per outcome, through the same alert route as the gaps: done and checked by
# someone other than the doer (verified), done but not yet checked (completed),
# or not done and why (dismissed: a drop after failures, a provider fault).
# Open requests that stall are already gaps above. Reads only.

DEFAULT_REQUESTS_STATE = STATE_DIR / "delegation-requests-reported.json"
ENDED = {"verified": "✅ Done and checked", "completed": "☑️ Done, not yet checked by someone else",
         "dismissed": "❌ Not done"}

_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.(?:md|txt|json|yaml|yml|py|csv|html))\b")


def _person(actor) -> str:
    """The principal behind a writer, as the owner calls it: nightshift -> Miles."""
    if not actor:
        return "nobody"
    try:
        from actor_identity import principal_of
        name = principal_of(str(actor))[0] or str(actor)
    except Exception:  # noqa: BLE001 -- a name is a courtesy, never a failure
        name = str(actor)
    return name[:1].upper() + name[1:]


def _checker(it):
    for line in reversed(it.history or []):
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "item.verify:" and line.endswith("applied"):
            return parts[1]
    return None


def _result(it) -> str:
    """Where the owner looks: the files the check names, or the task branch."""
    p = it.payload or {}
    files = sorted(set(_PATH.findall(str(p.get("check") or ""))))
    if files:
        return ", ".join(files[:3])
    repo = ((p.get("spec") or {}).get("properties") or {}).get("SURFACE")
    if p.get("runner") and repo and "/" in str(repo):
        return f"branch agent/{it.id} in {repo} (its pull request)"
    return ""


def _ended_head(it) -> str:
    """Owner, 2026-11-06: a finished request says who did it and who checked it."""
    doer = _person(getattr(it, "owner", None))
    if it.status == "verified":
        return f"✅ Done by {doer}, checked by {_person(_checker(it))}"
    if it.status == "completed":
        return f"☑️ Done by {doer}, not yet checked by someone else"
    return ENDED.get(it.status, it.status)


def _requests(folded: dict):
    """The owner's requests (tasks with `asked_by`), in the reports' terms."""
    for space in sorted(folded):
        tasks = folded[space]
        for iid in sorted(tasks):
            if tasks[iid].get("asked_by"):
                yield space, iid, _RequestView(tasks[iid], tasks.claimed.get(iid), tasks.confirmed.get(iid))


def _outcome_line(space, iid, it) -> str:
    p = it.payload or {}
    who = p.get("assignee") or p.get("runner") or "nobody"
    why = f": {str(it.closed_reason)[:200]}" if it.status == "dismissed" and it.closed_reason else ""
    return f"{ENDED[it.status]}: {it.title[:100]} [{who}, {space} {iid}]{why}"


#: The bar (owner, 2026-11-05): within 15 minutes the owner hears who has it;
#: within 24 hours something other than the doer has checked it.
WHO_HAS_IT_MS = 15 * 60 * 1000
CHECKED_BY_MS = 24 * 3600 * 1000


def _stages_due(it, now_ms: int, pauses: dict | None = None) -> list[tuple[str, str]]:
    """(stage, message tail) the request has reached by `now_ms`. Each stage is
    told once. Pattern: a durable workflow with timers, kept as level-triggered
    state (the ledger) plus a record of what was told; a missed timer is the
    next step (tell the owner), never a silent wait."""
    p = it.payload or {}
    who = p.get("assignee") or p.get("runner") or "nobody"
    created = _event_ms(it, "item.create")
    out = []
    if it.status in ENDED:
        out.append((it.status, ENDED[it.status]))
    elif it.status == "claimed":
        out.append(("has", f"🗂️ {who} has it"))
    elif who in (pauses or {}):
        # Issue #296: filed for an agent that cannot start -- said once, at once.
        out.append(("paused", f"⏸ Filed for {_person(who)}, who cannot take it yet. "
                              + pause_text(who, pauses[who])))
    elif created is not None and now_ms - created > WHO_HAS_IT_MS and _event_ms(it, "item.claim") is None:
        # A request back at `created` after a claim was RELEASED, not missed: a held
        # task is "has it" no more, and a failed check is reported as not done.
        out.append(("late_pickup", f"⏳ Not picked up {_hours(now_ms - created)} after you asked "
                                   f"(waiting for {who})"))
    if it.status not in ("verified", "dismissed"):
        # The bar counts from when the owner asked, not from when the doer finished.
        if created is not None and now_ms - created > CHECKED_BY_MS:
            out.append(("late_check", "⚠️ 24 h and not checked by anyone other than the doer"))
    return out


def _assistant() -> str:
    """What the owner calls the chief of staff who files their requests (roster)."""
    try:
        import roster
        cos = roster.by_role("chief of staff")
        return roster.display(cos) if cos else "your assistant"
    except Exception:  # noqa: BLE001 -- a heading is a courtesy, never a failure
        return "your assistant"


def report_requests(folded: dict, *, now_ms: int | None = None, state_path=DEFAULT_REQUESTS_STATE,
                    send: Callable[[str], bool] | None = None, pauses: dict | None = None) -> dict:
    """Tell the owner each stage of each request once, in their own chat. {reported, unsent}."""
    send = send or _send_owner
    now = int(time.time() * 1000) if now_ms is None else now_ms
    st = _load(state_path)
    seen = st.get("told") or {}
    due = []
    for space, iid, it in _requests(folded):
        k = f"{space}/{iid}"
        for stage, head in _stages_due(it, now, pauses):
            if stage not in (seen.get(k) or []):
                due.append((k, stage, head, space, iid, it))
    if not due:
        return {"reported": [], "unsent": []}
    lines = []
    for k, stage, head, space, iid, it in due:
        p = it.payload or {}
        why = f": {str(it.closed_reason)[:200]}" if stage == "dismissed" and it.closed_reason else ""
        if stage in ("verified", "completed"):
            head = _ended_head(it)
            res = _result(it)
            why = f". Result: {res}" if res else ""
            lines.append(f"{head}: {it.title[:100]} [{space} {iid}]{why}")
            continue
        lines.append(f"{head}: {it.title[:100]} [{p.get('assignee') or p.get('runner') or 'nobody'}, "
                     f"{space} {iid}]{why}")
    keys = sorted({d[0] for d in due})
    if not send((f"Your requests to {_assistant()}:\n" + "\n".join(lines))[:3400]):
        return {"reported": [], "unsent": keys}
    for k, stage, *_ in due:
        seen.setdefault(k, []).append(stage)
    _save(state_path, {"told": seen})
    return {"reported": keys, "unsent": []}


def requests_line(folded: dict) -> str:
    open_ = ended = 0
    for _, _, it in _requests(folded):
        if it.status in OPEN:
            open_ += 1
        elif it.status in ENDED:
            ended += 1
    return f"Your requests: {open_} open, {ended} finished (each finished one was reported to you)."


def briefing_line(found: list[dict], errors: dict) -> str:
    if errors:
        return f"Delegation gaps: could not read {', '.join(sorted(errors))}, so the count is incomplete."
    if not found:
        return "Delegation gaps: none: every delegated task is done, in progress within a day, or not yet due."
    by = {}
    for g in found:
        by[g["kind"]] = by.get(g["kind"], 0) + 1
    return "Delegation gaps: " + ", ".join(f"{n} {LABEL[k]}" for k, n in sorted(by.items())) + "."


def _converge(path) -> bool:
    """The task ledger's hourly cycle step for one space (each writer that changed here syncs its own files)."""
    import taskledger
    try:
        r = taskledger.cycle(Path(path))
        return not (r["refused"] or r["problems"])
    except Exception:  # noqa: BLE001
        return False


def refresh_open_requests(root, folded: dict) -> list[str]:
    """Bring in the latest copy of every space holding an owner request still open.

    The watcher read its own copy, synced on the quarter hour it runs at, so a
    claim made minutes earlier was not seen and "not picked up" went out for
    work in progress (2026-11-08). Returns the spaces refreshed."""
    names = [name for name, st in folded.items()
             if any(t.get("asked_by") and t["state"] not in ("DONE", "CANCELLED") for t in st.values())]
    for name in names:
        _converge(Path(root) / name)
    return names


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("check", "briefing", "who", "outcomes"))
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUTCOME)
    ap.add_argument("--root", type=Path, default=Path.home() / "Data")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--artifact", type=Path, default=DEFAULT_ARTIFACT)
    ap.add_argument("--dry-run", action="store_true", help="print what it would send; no file is written")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "who":
        folded, errors = states(a.root, switched=False)
        rows = who_has_what(folded, now_ms=int(time.time() * 1000))
        paused = pauses(a.root)
        print(json.dumps({"errors": errors, "open": rows, "paused": paused}, sort_keys=True) if a.json
              else who_text(rows, errors, pauses=paused))
        return 1 if errors else 0
    folded, errors = states(a.root, switched=False)
    now_ms = int(time.time() * 1000)
    if a.cmd == "outcomes":
        m = outcomes(folded, now_ms=now_ms, days=a.days)
        lists = task_lists(a.root)
        lines = outcome_lines(m, lists)
        if errors:
            lines.append("could not read: " + ", ".join(f"{k} ({v[:80]})" for k, v in sorted(errors.items())))
        if not a.dry_run:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text("\n".join(lines) + "\n")
        print(json.dumps({"lines": lines, "outcomes": m, "task_lists": lists, "errors": errors}, sort_keys=True)
              if a.json else "\n".join(lines))
        return 1 if errors else 0
    found = [g for name, state in folded.items() for g in gaps_in(name, state, now_ms=now_ms)]
    if a.cmd == "briefing":
        print(briefing_line(found, errors) + " " + requests_line(folded))
        return 1 if errors else 0
    if a.dry_run:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp) / "s.json"
            if a.state.exists():
                st.write_text(a.state.read_text())
            result = alert(found, state_path=st, send=lambda t: print("WOULD SEND:\n" + t) or True)
    else:
        if refresh_open_requests(a.root, folded):
            folded, errors = states(a.root, switched=False)
            found = [g for name, state in folded.items() for g in gaps_in(name, state, now_ms=now_ms)]
        _save(a.artifact, {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           "errors": errors, "gaps": found,
                           "line": briefing_line(found, errors) + " " + requests_line(folded)})
        result = alert(found, state_path=a.state, read=set(folded))
        result.update({f"requests_{k}": v for k, v in report_requests(folded, pauses=pauses(a.root)).items()})
    summary = {"gaps": len(found), "errors": errors, **{k: len(v) for k, v in result.items()}}
    print(json.dumps({**summary, **result, "list": found} if a.json else summary, sort_keys=True))
    new = 0 if a.dry_run else switched_side(a.root)
    return 1 if errors or new else 0


def switched_side(root) -> int:
    """Spaces switched to delegation.py (fat-loss step 11) are checked by it, from this scheduled line, until the
    pod schedule names delegation.py itself; the first run of each day also runs the side-by-side comparison."""
    import delegation
    import delegation_compare
    if not delegation.spaces(root):
        return 0
    if not (delegation.STATE_DIR / "delegation.json").exists() and DEFAULT_STATE.exists():
        # The switch: what the old watcher told is carried over first, or every standing gap and finished request
        # is told again (delegation review, 13 December).
        if delegation_compare.main(["migrate", "--old-dir", str(DEFAULT_STATE.parent)]):
            return 1
    rc = 0
    done = delegation.STATE_DIR / "delegation-compare" / f"{delegation.iso(time.time())[:10]}.ran"
    if not done.exists():  # before the check, so the check's summary stays the log's last line
        try:
            rc = delegation_compare.main(["daily", "--root", str(root)])
        except Exception as exc:  # noqa: BLE001 -- the day's comparison failed; said, and tried again tomorrow
            print(f"delegation compare failed: {type(exc).__name__}: {exc}")
            rc = 1
        done.parent.mkdir(parents=True, exist_ok=True)
        done.write_text("")
    return delegation.main(["check", "--root", str(root)]) or rc


if __name__ == "__main__":
    raise SystemExit(main())
