"""Delegation over the task ledger: one read-only scan, and two writes through the ledger's door.

Why (owner, 3 November 2026): a delegated task whose agent never runs leaves no failure and no record.
The bar for the owner's own requests (5 November): within 15 minutes he hears who has it; within 24 hours
something other than the doer has checked the result; he is told the result, or why not, without asking.

Reads every switched space's task ledger and log from the published copy (after a fetch; it never syncs,
commits or pushes). Writes only through taskledger.Ledger: the canary's own task, and waking a due
deferred task. The judge is not the worker: it reads the ledger, never an agent's own report.

    delegation.py check    [--root ~/Data] [--state-dir DIR] [--no-fetch] [--dry-run]
    delegation.py who      [--root ~/Data] [--no-fetch]
    delegation.py outcomes [--root ~/Data] [--state-dir DIR] [--no-fetch] [--dry-run]
    delegation.py canary   [--space DIR] [--assignee AGENT] [--writer ACTOR@MACHINE] [--state-dir DIR]
    delegation.py review   [--root ~/Data] [--writer ACTOR@MACHINE]      # nightly: wake, then approve

A space runs on this code when its marker `.datacore/delegation-phase` says `delegation` (fat-loss step 11); until
then the old watcher, canary and review keep it. A stop note on this host (`stop`, written by the daily comparison
on an unexplained difference) hands the space back to the old code here.
"""
import argparse
import datetime
import html
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

import taskledger as L

H = 3600
GRACE, REQUEST_PICKUP_GRACE, STUCK, CANARY_BUDGET, APPROVE_AT = 2 * H, 15 * 60, 24 * H, 20 * H, 6.0
FILED = ("title", "assignee", "check", "asked_by", "body", "scheduled", "deadline", "tags", "priority")
# what a filed delegation may carry: never approval, keys, state, properties or run bookkeeping (review, 13 December)
OPEN = ("TODO", "NEXT", "WAITING")
GAVE_UP, APPROVAL, HELD_SPACE = "a person: the check failed", "approval:", "held for a person"
STATE_DIR = Path(os.environ.get("DATACORE_STATE", str(Path.home() / ".datacore" / "state")))
MARKER = ".datacore/delegation-phase"
LABEL = {"not_picked_up": "not picked up", "stuck": "claimed, not finished", "held": "held for a person",
         "gave_up": "given up after three failed checks", "no_assignee": "agent work addressed to nobody",
         "space_held": "space held for a person", "human_only": "human-only work assigned to an agent",
         "unreadable": "a task the scan cannot read"}


def stopped(space):
    """Why the daily comparison handed this space back to the old code on this host, or ""."""
    try:
        return (STATE_DIR / "delegation-stopped" / Path(space).name).read_text().strip()
    except OSError:
        return ""


def stop(space, why):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    (STATE_DIR / "delegation-stopped").mkdir(parents=True, exist_ok=True, mode=0o700)
    (STATE_DIR / "delegation-stopped" / Path(space).name).write_text(f"{iso(time.time())} {why}\n")


def on(space):
    """True when this space runs on this code: on the task ledger, its marker says so, and no stop note here."""
    try:
        marked = (Path(space) / MARKER).read_text().strip() == "delegation"
    except OSError:
        marked = False
    return marked and L.switched(space) and not stopped(space)


def spaces(root):
    return [p for p in sorted(Path(root).glob("[0-9]*-*")) if p.is_dir() and on(p)]


def human_only(t):
    """Never given to an agent, even when a person assigns it (MEM-05; owner, 6 December 2026, decided 3). One rule,
    shared with the runner."""
    from delegation_requirements import human_only_reason
    return bool(human_only_reason(text(t.get("title")), text(t.get("body"))))


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat(timespec="seconds")


def secs(value):
    """An ISO time or date as epoch seconds, or None."""
    s = str(value or "")
    try:
        t = datetime.datetime.fromisoformat(s if "T" in s else s[:10] + "T00:00:00+00:00")
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)).timestamp()


def tags(t):
    v = t.get("tags") or []
    return [x for x in v.replace(",", ":").split(":") if x] if isinstance(v, str) else \
        [str(x) for x in v] if isinstance(v, list) else []


def prop(t, name):
    props = t.get("properties")
    return t.get(name.lower()) or (props.get(name.upper()) if isinstance(props, dict) else None)


def text(v):
    return v if isinstance(v, str) else "" if v is None else str(v)


def hours(s):
    return f"{s / H:.0f} h" if s < 48 * H else f"{s / 86400:.0f} days"


def name(actor):
    a = L.actor(str(actor or "")) or "nobody"
    return a[:1].upper() + a[1:]


def by(word, actor):
    """" by Tris", or "" when the ledger does not record who (tasks the ledger migration closed)."""
    return f" {word} {name(actor)}" if actor else ""


def doer(t):
    return t.get("assignee") or t.get("runner")


# ── reading: the published copy, never synced ────────────────────────────────

class SpaceState:
    def __init__(self, name_, events, log):
        self.name, self.events = name_, sorted(events, key=L.order)
        self.tasks = L.fold(self.events)[0]
        self.claimed = {e["task"]: e.get("at") for e in self.events if e["type"] == "claim"}
        self.runs = sorted((e for e in log if e["type"] == "run" and isinstance(e.get("data"), dict)),
                           key=lambda e: str(e.get("at") or ""))


def _files(space, rev, folder):
    """{path: text} of a folder's .jsonl files at `rev` (None: the working tree)."""
    if rev is None:
        return {str(p.relative_to(space)): p.read_text() for p in sorted((space / folder).rglob("*.jsonl"))}
    p = L.git(space, "ls-tree", "-r", "--name-only", rev, folder + "/", check=False)
    return {n: L.at_rev(space, rev, n) or "" for n in p.stdout.split() if n.endswith(".jsonl")} \
        if p.returncode == 0 else {}


def _newest(local, published):
    """Per file the longer copy (files only grow); a published copy that does not extend the local one loses."""
    out = dict(published)
    for n, text in local.items():
        pub = out.get(n, "")
        out[n] = pub if len(pub) > len(text) and pub.startswith(L.complete(text)) else text
    return out


def read_space(space, fetch=True):
    space, rev = Path(space), None
    if fetch and L.is_work_tree(space) and L.git(space, "remote", check=False).stdout.strip():
        L.git(space, "fetch", "-q", "origin", check=False)  # moves only origin/main; nothing local changes
        rev = "origin/main" if L.has(space, "origin/main") else None
    events, log = [], []
    for folder, need, into in (("ledger", L.LEDGER_FIELDS, events), ("log", L.LOG_FIELDS, log)):
        local = _files(space, None, folder)
        for n, text in sorted((_newest(local, _files(space, rev, folder)) if rev else local).items()):
            into += L.parse(text, Path(n).stem if folder == "ledger" else Path(n).parent.name, need)[0]
    return SpaceState(space.name, events, log)


def read_all(root, fetch=True, reader=None):
    """{space name: SpaceState, or the exception its read raised} for every space on the task ledger."""
    out = {}
    for p in spaces(root):
        try:
            out[p.name] = (reader or (lambda q: read_space(q, fetch)))(p)
        except Exception as exc:  # noqa: BLE001 -- named, never skipped silently
            out[p.name] = exc
    return out


def _split(states):
    ok = {n: s for n, s in states.items() if not isinstance(s, Exception)}
    return ok, {n: f"{type(s).__name__}: {s}"[:200] for n, s in states.items() if isinstance(s, Exception)}


# ── the one check ─────────────────────────────────────────────────────────────

def _why(st, tid):
    """The runner's latest recorded reason for this task (held, failed), or ""."""
    for e in reversed(st.runs):
        rows = e["data"].get("tasks")
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("task") == tid and r.get("why"):
                return str(r["why"])
    return ""


def findings(st, now, is_person):
    """The space's findings; a task the scan cannot read is itself a finding, never the end of the scan."""
    out = []
    for tid, t in sorted(st.tasks.items()):
        try:
            out += _finding(st, tid, t, now, is_person)
        except Exception as exc:  # noqa: BLE001 -- ignored and reported, once, beside the data
            out.append({"space": st.name, "id": str(tid), "title": text(t.get("title")), "assignee": text(doer(t)),
                        "kind": "unreadable", "detail": f"{type(exc).__name__}: {exc}"[:300]})
    return out + _space_held(st)


def _active_finding(st, tid, t, now):
    waiting = str(t.get("waiting_for") or "")
    if waiting.startswith(GAVE_UP):
        return True, ("gave_up", waiting[:300])
    if t.get("holder"):
        claimed = secs(st.claimed.get(tid))
        hit = ("stuck", f"claimed {hours(now - claimed)} ago, not finished") if claimed is not None and now - claimed > STUCK else None
        return True, hit
    if t.get("attempt"):
        return True, ("held", f"held for a person: {_why(st, tid) or 'outcome unknown'}"[:300])
    return False, None


def _unpicked_finding(t, who, now):
    start = secs(t.get("scheduled")) or secs(t.get("created"))
    if t["state"] == "WAITING" or start is None or now - start <= GRACE:
        return None  # waiting for a person, or not yet due
    if not who:
        return ("no_assignee", "no assignee: no runner will take it") if "AI" in tags(t) else None
    return "not_picked_up", f"due {hours(now - start)} ago, never picked up"


def _finding(st, tid, t, now, is_person):
    who = doer(t)
    if t["state"] not in OPEN or (who and is_person(who)):
        return []  # closed, in review, or the owner's own list
    base = {"space": st.name, "id": tid, "title": text(t.get("title")), "assignee": who}
    if who and human_only(t):
        return [{**base, "kind": "human_only", "detail": "cap table, equity and co-founder work never goes to an agent"}]
    handled, match = _active_finding(st, tid, t, now)
    match = match if handled else _unpicked_finding(t, who, now)
    return [{**base, "kind": match[0], "detail": match[1]}] if match else []


def _space_held(st):
    out = []
    last = {e["writer"]: e for e in st.runs}  # each runner's latest run record in this space
    held = [e for _, e in sorted(last.items()) if (e.get("data") or {}).get("sat_out")
            and str(e["data"].get("why_sat_out") or "").startswith(HELD_SPACE)]
    if held:  # one finding per space: the runners on one host share its marker
        out.append({"space": st.name, "id": "space", "kind": "space_held", "title": f"{st.name} held for a person",
                    "assignee": ", ".join(L.actor(e["writer"]) for e in held),
                    "detail": str(held[-1]["data"]["why_sat_out"])[:300]})
    return out


def per_space(states, fn, errors):
    """fn(name, state) for every readable space; one that fails is named in `errors`, the others still run."""
    out = []
    for n, st in _split(states)[0].items():
        try:
            out += fn(n, st)
        except Exception as exc:  # noqa: BLE001 -- named, never the end of the run
            errors[n] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def scan(states, *, now, is_person):
    """(findings across every readable space, {space: why its read or scan failed})."""
    errors = _split(states)[1]
    return per_space(states, lambda n, st: findings(st, now, is_person), errors), errors


# ── telling: each finding once, and once more when it clears ─────────────────

def _load(path):
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


def _tell_new(new, now, told, send, limit, result):
    if not new:
        return
    counts = {}
    for k in new:
        counts[now[k]["kind"]] = counts.get(now[k]["kind"], 0) + 1
    summary = ", ".join(f"{n} {LABEL[k]}" for k, n in sorted(counts.items()))
    lines = [f"⚠️ Delegation gaps: {len(new)} new ({summary})."]
    lines += [f"- {text(now[k]['title'])[:80]} [{now[k]['space']}, {text(now[k]['assignee']) or 'nobody'}]: "
              f"{text(now[k]['detail'])[:160]}" for k in new[:limit]]
    lines += [f"…and {len(new) - limit} more"] if len(new) > limit else []
    if send("\n".join(lines)[:3400], "alerts"):
        result["told"] = new
        told.update({k: text(now[k]["title"]) for k in new})
    else:
        result["unsent"] += new


def _tell_cleared(gone, told, send, result):
    if not gone:
        return
    names = "; ".join(str(told[k])[:60] for k in gone[:10]) + ("…" if len(gone) > 10 else "")
    if send(f"✅ Delegation gaps cleared: {len(gone)} ({names}).", "alerts"):
        result["cleared"] = gone
        for k in gone:
            del told[k]
    else:
        result["unsent"] += gone


def tell(found, *, state_path, send, read=None, limit=12):
    """One alert for the new findings and one for those that cleared. Only a space read on this run can clear:
    one not switched, handed back or unreadable says nothing about its gaps. {told, cleared, unsent}."""
    told = _load(state_path).get("open") or {}
    now = {f"{f['space']}/{f['id']}/{f['kind']}": f for f in found}
    new = [k for k in now if k not in told]
    gone = [k for k in told if k not in now and (read is None or k.split("/", 1)[0] in read)]
    r = {"told": [], "cleared": [], "unsent": []}
    _tell_new(new, now, told, send, limit, r)
    _tell_cleared(gone, told, send, r)
    _save(state_path, {**_load(state_path), "open": told})
    return r


# ── the owner's requests (tasks carrying asked_by) ───────────────────────────

def _confirmer(st, tid):
    return next((e["writer"] for e in reversed(st.events) if e["task"] == tid and e["type"] == "set"
                 and (e.get("data") or {}).get("state") == "DONE"), None)


def _terminal_request_stage(st, tid, t, worker, where):
    state = t["state"]
    if state == "DONE":
        confirmer = _confirmer(st, tid)
        comma = "," if t.get("worker") and confirmer else ""
        return "done", f"✅ Done{worker}{comma}{by('confirmed by', confirmer)}{where}"
    if state == "CANCELLED":
        return "cancelled", "❌ Not done: cancelled"
    if state == "REVIEW":
        msg = f"✅ Done{worker}, checked by its check" if t.get("check") else f"☑️ Done{worker}, not yet checked by someone else"
        return "review", msg + where
    return None


def _open_request_stage(st, tid, t, waiting, created, now):
    if waiting.startswith(GAVE_UP):
        return "gave_up", f"❌ Not done: {waiting[:200]}"
    if waiting.startswith(APPROVAL):
        return "approval", "⏸ Not started: waiting for your approval (the agent made a plan)"
    if t.get("attempt") and not t.get("holder"):
        return "held", f"⚠️ Held for a person: {_why(st, tid) or 'outcome unknown'}"
    if not t.get("worker") and created is not None and now - created > REQUEST_PICKUP_GRACE:
        return "late_pickup", f"⏳ Not picked up {hours(now - created)} after you asked"
    return None


def _extra_request_stages(st, tid, t, waiting, created, now):
    out, failures = [], int(t.get("failures") or 0)
    if failures and not waiting.startswith(GAVE_UP):
        out.append((f"failed{failures}", f"↩️ Not done yet: attempt {failures} failed: {_why(st, tid) or 'no reason recorded'}"))
    checked = t["state"] in ("DONE", "CANCELLED") or (t["state"] == "REVIEW" and t.get("check"))
    if not checked and created is not None and now - created > 24 * H:
        out.append(("late_check", "⚠️ 24 h and not checked by anyone other than the doer"))
    return out


def request_stages(st, tid, t, now):
    """(stage, line) a request has reached by `now`. Each stage is told once."""
    import delegation_guards
    created, waiting, worker = secs(t.get("created")), str(t.get("waiting_for") or ""), by("by", t.get("worker"))
    where = delegation_guards.format_location_suffix(st, tid, t, prop)
    out = [("has", f"🗂️ {name(doer(t))} has it")]
    primary = _terminal_request_stage(st, tid, t, worker, where) or _open_request_stage(st, tid, t, waiting, created, now)
    if primary:
        out.append(primary)
    out.extend(_extra_request_stages(st, tid, t, waiting, created, now))
    return out


def _fit_lines(due, head_len, max_len=3400):
    fits, size = [], head_len
    for d in due:  # what does not fit is told on the next run, never recorded as told now
        if size + 1 + len(d[2]) > max_len:
            break
        fits.append(d)
        size += 1 + len(d[2])
    return fits


def report_requests(states, *, now, state_path, send, assistant="your assistant"):
    """Tell the owner each new stage of each request, in his own chat. {reported, unsent}."""
    seen = _load(state_path).get("told") or {}

    def stages(name, st):
        out = []
        for tid, t in sorted(st.tasks.items()):
            if t.get("asked_by"):
                k = f"{name}/{tid}"
                try:
                    out += [(k, stage, f"{line}: {text(t.get('title'))[:100]} [{name} {str(tid)[:12]}]")
                            for stage, line in request_stages(st, tid, t, now) if stage not in seen.get(k, [])]
                except Exception:  # noqa: BLE001 -- the scan names the task; the other requests are still told
                    continue
        return out

    due, head = per_space(states, stages, {}), f"Your requests to {assistant}:"
    fits = _fit_lines(due, len(head))
    if not fits or not send(head + "\n" + "\n".join(line for _, _, line in fits), "owner"):
        return {"reported": [], "unsent": sorted({k for k, _, _ in due})}
    for k, stage, _ in fits:
        seen.setdefault(k, []).append(stage)
    _save(state_path, {**_load(state_path), "told": seen})
    return {"reported": sorted({k for k, _, _ in fits}), "unsent": sorted({k for k, _, _ in due[len(fits):]})}


# ── who has what, and the weekly outcome (the owner's ongoing test) ──────────

def _who_row(name, st, tid, t, now, is_person):
    assignee = doer(t)
    if t["state"] not in OPEN or not assignee or is_person(assignee):
        return None
    claimed = bool(t.get("holder"))
    since = secs(st.claimed.get(tid)) if claimed else (secs(t.get("scheduled")) or secs(t.get("created")))
    age = "?" if since is None else hours(now - since) if since <= now else f"due in {hours(since - now)}"
    return {"assignee": text(assignee), "status": "claimed" if claimed else "waiting",
            "space": name, "id": str(tid), "title": text(t.get("title")), "since": since, "age": age}


def who(states, *, now, is_person):
    def rows(name, st):
        out = []
        for tid, t in sorted(st.tasks.items()):
            try:
                row = _who_row(name, st, tid, t, now, is_person)
                if row is not None:
                    out.append(row)
            except Exception:  # noqa: BLE001 -- the scan names the task as unreadable
                continue
        return out
    return per_space(states, rows, {})


def _who_section(assignee, items, per):
    mine = sorted(items, key=lambda r: (r["status"] != "claimed", -(r["since"] or 0)))
    claimed = sum(r["status"] == "claimed" for r in mine)
    lines = [f"{assignee}: {len(mine)} open ({claimed} claimed, {len(mine) - claimed} waiting)"]
    lines += [f"  - {r['age'] if r['age'].startswith('due in') else r['status'] + ' ' + r['age']}: "
              f"{r['title'][:90]} [{r['space']} {r['id'][:12]}]" for r in mine[:per]]
    lines += [f"  … and {len(mine) - per} more"] if len(mine) > per else []
    return lines


def who_text(rows, errors, held=(), per=8):
    grouped = {}
    for r in rows:
        grouped.setdefault(r["assignee"], []).append(r)
    lines = [f"⏸ {text(f['title'])}: {text(f['detail'])}" for f in held]
    for w in sorted(grouped, key=lambda w: (-len(grouped[w]), w)):
        lines.extend(_who_section(w, grouped[w], per))
    if not rows:
        lines.append("Nobody has open delegated work.")
    lines += [f"{s} could not be read ({w[:120]}): its work is not in this list." for s, w in sorted(errors.items())]
    return "\n".join(lines)


def _outcome_bucket(t):
    if t["state"] in ("REVIEW", "DONE"):
        return "finished"
    return "closed" if t["state"] == "CANCELLED" else "gave_up" if str(t.get("waiting_for") or "").startswith(GAVE_UP) else "open"


def outcomes(states, *, now, is_person, days=7):
    """Of the agents' work that could start between `days` days ago and one day ago: how much was finished,
    closed by a person, given up, or is still open. No work is not a score of 100%."""
    c = {"finished": 0, "closed": 0, "gave_up": 0, "open": 0}
    lo, hi = now - days * 86400, now - 86400

    def count(name, st):
        for t in st.tasks.values():
            try:
                start = secs(t.get("scheduled")) or secs(t.get("created"))
                assignee = doer(t)
                if not assignee or is_person(assignee) or start is None or not lo <= start <= hi:
                    continue
                c[_outcome_bucket(t)] += 1
            except Exception:  # noqa: BLE001 -- the scan names the task as unreadable
                continue
        return []
    per_space(states, count, {})
    total = sum(c.values())
    return {**c, "total": total, "days": days, "share": (c["finished"] + c["closed"]) / total if total else None}


def outcome_line(m):
    if not m["total"]:
        return f"delegations {m['days']}d: no delegated work had a day to run"
    return (f"delegations {m['days']}d: {m['finished'] + m['closed']} of {m['total']} finished or closed by a person "
            f"({round(100 * m['share'])}%); {m['gave_up']} given up, {m['open']} still open")


# ── the canary: one fixed task a day, end to end (its own task runs without approval, owner 6 December) ──

#: The only fields the canary's own task carries; a copy with anything more is not the canary (review, 13 December).
CANARY_FIELDS = {"title", "body", "check", "canary", "state", "tags", "assignee"}


def canary_task(day):
    """The agent works from the data root and writes into the space's output folder (0-inbox); the check runs in
    the space. So the title names the file, not a path."""
    out, n = f"0-inbox/delegation-canary-{day}.txt", 10 + int(day.replace("-", "")) % 17
    return {"title": f"delegation canary {day}: write only the number of lines in this task's body into the file "
                     f"delegation-canary-{day}.txt in your output folder",
            "body": "\n".join(f"line {i}" for i in range(1, n + 1)), "output": out,
            "check": f'test "$(tr -d "[:space:]" < {out})" = "{n}"'}


def is_canary(t):
    """The canary's own fixed task: the marker, exactly its title, body and check, and no other field (a create's
    data, or a folded task with the ledger's own bookkeeping). Nothing else."""
    m = re.fullmatch(r"delegation canary (\d{4}-\d{2}-\d{2}): .*", str(t.get("title") or ""))
    extra = set(t) - CANARY_FIELDS - {"output"} - (L.FIXED | {"repeat"} if "id" in t else set())
    return (t.get("canary") is True and bool(m) and not {k for k in extra if t.get(k) not in (None, "", [], {})}
            and all(t.get(k) == v for k, v in canary_task(m.group(1)).items() if k != "output"))


def canary(space, *, writer, assignee, now, verdict_path, budget=CANARY_BUDGET):
    """Judge the previous canary (confirm it DONE when another writer finished it), then seed today's."""
    if not on(space):
        print(f"canary: {Path(space).name} is not switched to this code; the old canary runs it")
        return 0
    space, prev, led = Path(space), _load(verdict_path), L.Ledger(Path(space), writer, clock=lambda: iso(now))

    def verdict(v, **fields):
        _save(verdict_path, {"verdict": v, "at": now, "iso": iso(now), **fields})
        print(f"canary: {v}" + (f": {fields['detail']}" if fields.get("detail") else ""))

    if prev.get("verdict") == "dispatched" and prev.get("item"):
        import delegation_guards
        t, age = L.state_of(space)[0].get(prev["item"]), now - float(prev.get("at") or 0)
        state = delegation_guards.confirm_canary_if_ready(space, led, t, writer, is_canary_fn=is_canary)
        if state == "DONE":
            verdict("completed", item=prev["item"], owner=t.get("worker"), detail=f"closed in under {hours(age)}")
        elif age <= budget:
            print(f"canary: the previous one is still {state} after {hours(age)}; nothing new seeded")
            return 0
        else:
            verdict("failed", item=prev["item"], detail=f"still {state} after {hours(age)}; delegation did not close")
            return 1
    t = canary_task(iso(now)[:10])
    tid = led.add(t["title"], state="NEXT", body=t["body"], check=t["check"], tags=["AI"], assignee=assignee,
                  canary=True)
    verdict("dispatched", item=tid, assignee=assignee, detail=f"awaiting {assignee}")
    return 0


# ── wake: due deferred tasks back to TODO (the nightly review's live part) ────

def wake(space, *, writer, today, lanes_on=frozenset()):
    led, woken = L.Ledger(Path(space), writer), []
    for tid, t in sorted(L.state_of(space)[0].items()):
        lane, day = prop(t, "PARK_INTENT"), text(t.get("scheduled"))[:10]
        why = None if t["state"] != "DEFERRED" else (
            f"scheduled {day} reached" if day and day <= today
            else f"lane {lane} switched back on" if isinstance(lane, str) and lane in lanes_on else None)
        if why:
            led.set(tid, state="TODO")
            woken.append({"id": tid, "title": t.get("title"), "why": why})
    return woken


def wake_all(root, *, writer, today, lanes_on=frozenset(), errors=None):
    """Due deferred tasks back to TODO in every switched space; one that fails is named, the others still run."""
    n, errors = 0, {} if errors is None else errors
    for p in spaces(root):
        try:
            n += len(wake(p, writer=writer, today=today, lanes_on=lanes_on))
        except Exception as exc:  # noqa: BLE001 -- named in the review's summary line
            errors[p.name] = f"{type(exc).__name__}: {exc}"[:200]
    return n


def _makers(events):
    return {e["task"]: (e.get("data") or {}).get("author") if L.actor(e["writer"]) == "migration" else e["writer"]
            for e in events if e["type"] == "create"}


def _review_eligible(t, maker, reviewer, is_person):
    if t["state"] not in ("TODO", "NEXT") or not maker or maker == reviewer or is_person(maker):
        return False
    if prop(t, "APPROVED_BY") or not prop(t, "SURFACE") or not prop(t, "DONE_WHEN"):
        return False
    return not human_only(t) and isinstance(t.get("title"), str)


def review(space, *, writer, judge, is_person, today):
    """The nightly review's approvals (owner, 6 December, decided 5): complete, goal-aligned work another agent
    made gets the reviewer's APPROVED_BY. Never its own, never a person's (already approved), never human-only."""
    led, done, events = L.Ledger(Path(space), writer), [], L.load(space)[0]
    made, reviewer = _makers(events), L.actor(writer)
    for tid, t in sorted(L.fold(events)[0].items()):
        maker = L.actor(str(made.get(tid) or ""))
        if not _review_eligible(t, maker, reviewer, is_person):
            continue
        try:
            gate, score = judge(t)
        except Exception:  # noqa: BLE001 -- not judged is not approved; it runs as a plan
            continue
        if gate is None and score is not None and score >= APPROVE_AT:
            led.set(tid, approved_by=f"{reviewer} (nightly review {today}, goal score {score:.1f})")
            done.append({"id": tid, "title": t.get("title"), "score": score})
    return done


# ── the filing door: a delegation the chief of staff files ───────────────────

def file(space, data, *, sender, host, agent_writer, is_person, listens, repo_of, people):
    """(task id, None), or (None, why nothing was filed). `sender` comes from the chat gateway, never from the
    model: a request the owner typed himself is filed under his own writer, so it is his approval (decided 1)."""
    import delegation_guards

    mine = bool(sender) and is_person(sender)
    data = {k: v for k, v in data.items() if k in FILED and v not in (None, "")}
    data.pop("asked_by", None)
    if mine:
        data["asked_by"] = sender
    why = (filing_problem(space, data, listens=listens, repo_of=repo_of, people=people)
           or delegation_guards.filing_gate_problem(space, sender, data["assignee"], agent_writer, is_person, people))
    if why:
        return None, why
    if data.get("check"):
        data["check"] = clean_check(data["check"])
    led = L.Ledger(Path(space), f"{sender}@{host}" if mine else agent_writer)
    return led.add(data.pop("title"), state=data.pop("state", "TODO"), **data), None


_COUNTED, _COMPARED = re.compile(r"(grep\s+(-\w*\s+)*-\w*c|wc\s+-l)"), re.compile(r"-(ge|gt|eq)\s+\"?\d")
EXAMPLE = ("For example: test -s <file> && grep -qi '<a term the result must hold>' <file> "
           "&& test $(grep -c '^- ' <file>) -ge 3")


def clean_check(check):
    """A check as a shell reads it: Winston's check of 7 November arrived HTML-escaped and could never pass."""
    return html.unescape(str(check or "")).strip()


def _words(s):
    return set(re.findall(r"[a-z0-9]+", str(s).lower()))


def _patterns(check):
    """The pattern each grep or rg in a check looks for."""
    try:
        toks = list(shlex.shlex(check, posix=True, punctuation_chars=True))
    except ValueError:
        return []
    out = []
    for i, tok in enumerate(toks):
        for j in range(i + 1, len(toks)) if tok in ("grep", "rg", "egrep") else ():
            if toks[j] in ("&&", "||", "|", ";"):
                break
            if not toks[j].startswith("-") or (toks[j] in ("-e", "--regexp") and j + 1 < len(toks)):
                out.append(toks[j] if not toks[j].startswith("-") else toks[j + 1])
                break
    return out


def _trivial(pattern, known):
    """Any note on the topic matches it: every word of some branch is a title word, a name, or a variant."""
    def near(w):
        return w in known or any(min(len(w), len(k)) >= 4 and (k.startswith(w) or w.startswith(k)) for k in known)
    return any(not _words(b) or all(near(w) for w in _words(b)) for b in pattern.split("|"))


def _field_filing_problem(data):
    odd = [k for k in ("title", "assignee", "check", "asked_by", "body") if not isinstance(data.get(k, ""), str)]
    if odd:
        return f"nothing was filed: {', '.join(odd)} must be text"
    gone = [k for k in ("title", "assignee") if not str(data.get(k) or "").strip()]
    if gone:
        return f"nothing was filed: the delegation has no {' or '.join(gone)}, so no agent would pick it up"
    if human_only(data):
        return "nothing was filed: cap table, equity and co-founder work is never given to an agent (decided 6 December)"
    return None


def _listener_problem(space, assignee, listens, repo_of):
    where = listens(assignee)
    repo = repo_of(Path(space)) if where else None
    if where and repo and repo not in where:
        return (f"{assignee} does not listen in {Path(space).name} ({repo}); its runner reads "
                f"{', '.join(where)}. File it there.")
    return None


def _check_problem(data, people):
    check = clean_check(data.get("check"))
    if not check:
        return "an owner's request needs a `check`: a command that passes only when the result says what was asked. " + EXAMPLE
    if "api.github.com" in check or "gh pr " in check:
        return None
    known = _words(data.get("title")) | _words(data["assignee"]) | {str(p).lower() for p in people}
    strong = sum(not _trivial(p, known) for p in _patterns(check))
    strong += len(_COMPARED.findall(check)) if _COUNTED.search(check) else 0
    return None if strong >= 2 else ("the check would pass for any file on the topic, whatever it says. It needs "
                                     "two tests of what the result must contain. " + EXAMPLE)


def filing_problem(space, data, *, listens, repo_of, people):
    """Why a delegation filed in `space` would never be done as asked, or None."""
    why = _field_filing_problem(data) or _listener_problem(space, data["assignee"], listens, repo_of)
    if why or not data.get("asked_by"):
        return why
    return _check_problem(data, people)


# ── the host's roster and send routes (read lazily; tests pass their own) ────

def _roster_is_person(actor):
    try:
        from actor_identity import principal_of
        return (principal_of(L.actor(str(actor)))[1] or {}).get("kind") == "human"
    except Exception:  # noqa: BLE001 -- an unknown name is not a person
        return False


def filing_defaults():
    """The roster's answers for the filing door: where an agent's runner listens, a space's repository, the names."""
    def entry(who):
        try:
            from actor_identity import principal_of
            return principal_of(L.actor(str(who)))[1] or {}
        except Exception:  # noqa: BLE001 -- an unknown name is nobody's
            return {}

    def repo_of(space):
        url = L.git(space, "remote", "get-url", "origin", check=False).stdout.strip()
        n = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return (n[:-4] if n.endswith(".git") else n) or None

    try:
        import roster
        people = {str(n).lower() for n, e in roster.entries().items() if isinstance(e, dict)}
        for e in roster.entries().values():
            if isinstance(e, dict):
                people.update(str(w).lower() for w in (e.get("writes_as") or []))
    except Exception:  # noqa: BLE001 -- an unreadable roster names nobody; the check still runs
        people = set()
    def listens(who):
        info = entry(who)
        return info.get("listens_in") if info.get("kind") == "agent" else None

    return {"listens": listens, "repo_of": repo_of, "people": people | {"nightshift"}}


def _assistant():
    try:
        import roster
        cos = roster.by_role("chief of staff")
        return roster.display(cos) if cos else "your assistant"
    except Exception:  # noqa: BLE001 -- a heading is a courtesy
        return "your assistant"


def _send(text, to):
    """Requests go to the owner's own chat with the chief of staff; gaps to the host's alert route (6 November)."""
    import alert_route
    if to == "alerts":
        return bool(alert_route.send_command(text))
    target = alert_route._default_sender(None)
    if not target.exists():
        return False
    cmd, env = alert_route._telegram_cmd(target, alert=False)
    try:
        return subprocess.run(cmd, input=text, capture_output=True, text=True, env=env, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _load_intent_graph():
    from datacore.runtime import load_optional_module
    mod = load_optional_module("priority_score", owner_module="gtd")
    if mod is None or not hasattr(mod, "IntentGraph"):
        raise ImportError("priority_score.IntentGraph unavailable")
    return mod.IntentGraph

def _run_canary_cmd(ap, a, now):
    space, assignee = a.space, a.assignee
    if space is None:
        from spaces import space_for
        sname = space_for("system", a.root)
        if not sname:
            ap.error("no --space, and install.yaml declares no roles.system")
        space = a.root / sname
    if not assignee:
        import roster
        assignee = roster.by_role("chief of operations")
        if not assignee:
            ap.error("no --assignee, and no principal has the role 'chief of operations' in principals.yaml")
    return canary(space, writer=a.writer or L.writer_here(), assignee=assignee, now=now,
                  verdict_path=a.state_dir / "delegation-canary.json")


def _run_review_cmd(a, now, is_person):
    try:
        graph, errors = _load_intent_graph().load(a.root), {}
        lanes = {k for k, n in graph.nodes.items() if str(n.switch).strip().lower() == "on"}
    except Exception as exc:  # noqa: BLE001 -- dated wakes still run; nothing is approved without the graph
        graph, lanes, errors = None, frozenset(), {"intent graph": f"{type(exc).__name__}: {exc}"[:200]}
    writer, today, approved = a.writer or L.writer_here(), iso(now)[:10], 0
    woken = wake_all(a.root, writer=writer, today=today, lanes_on=lanes, errors=errors)
    for p in spaces(a.root) if graph else ():
        def judge(t, n=p.name):
            return (graph.hard_gate(t.get("title") or "", tuple(tags(t))),
                    graph.score_10(t.get("title") or "", n, tuple(tags(t))))
        try:
            approved += len(review(p, writer=writer, judge=judge, is_person=is_person, today=today))
        except Exception as exc:  # noqa: BLE001 -- named; the other spaces are still reviewed
            errors[p.name] = f"{type(exc).__name__}: {exc}"[:200]
    print(json.dumps({"approved": approved, "errors": errors, "woken": woken}, sort_keys=True))
    return 1 if errors else 0


def _run_outcomes_cmd(a, states, errors, now, is_person):
    back = [p.name for p in sorted(a.root.glob("[0-9]*-*")) if p.is_dir() and stopped(p)]
    line = outcome_line(outcomes(states, now=now, is_person=is_person)) + "".join(
        [f"; could not read: {', '.join(sorted(errors))}" if errors else "",
         f"; handed back to the old code, not counted: {', '.join(back)}" if back else ""])
    if not a.dry_run:
        a.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (a.state_dir / "delegation-outcome.txt").write_text(line + "\n")
    print(line)
    return 1 if errors else 0


def _prepare_check_delivery(a, send):
    state, delivery = a.state_dir / "delegation.json", send or _send
    if not a.dry_run:
        return state, delivery
    tmp = Path(tempfile.mkdtemp()) / "delegation.json"
    tmp.write_text(state.read_text() if state.exists() else "{}")
    def dry_send(msg, to):
        print(f"WOULD SEND ({to}):\n{msg}")
        return True
    return tmp, dry_send


def main(argv=None, send=None, is_person=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("check", "who", "outcomes", "canary", "review"))
    ap.add_argument("--root", type=Path, default=Path.home() / "Data")
    ap.add_argument("--state-dir", type=Path, default=STATE_DIR)
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent or written; record nothing")
    ap.add_argument("--space", type=Path)
    ap.add_argument("--assignee")
    ap.add_argument("--writer")
    a = ap.parse_args(argv)
    is_person, now = is_person or _roster_is_person, time.time()
    if a.cmd == "canary":
        return _run_canary_cmd(ap, a, now)
    if a.cmd == "review":
        return _run_review_cmd(a, now, is_person)
    states = read_all(a.root, fetch=not a.no_fetch)
    found, errors = scan(states, now=now, is_person=is_person)
    if a.cmd == "who":
        print(who_text(who(states, now=now, is_person=is_person), errors,
                       held=[f for f in found if f["kind"] in ("held", "space_held")]))
        return 1 if errors else 0
    if a.cmd == "outcomes":
        return _run_outcomes_cmd(a, states, errors, now, is_person)
    state, delivery = _prepare_check_delivery(a, send)
    return _run_check_cmd(found, states, errors, a.root, state, delivery, now, a.dry_run)


def _run_check_cmd(found, states, errors, root, state, send, now, dry_run):
    import delegation_guards
    delegation_guards.file_unassigned_to_inbox(found, root=root, state_path=state, dry_run=dry_run)
    r = tell(found, state_path=state, send=send, read=set(_split(states)[0]) - set(errors))
    q = report_requests(states, now=now, state_path=state, send=send, assistant=_assistant())
    print(json.dumps({"errors": errors, "gaps": len(found), "told": len(r["told"]), "cleared": len(r["cleared"]),
                      "requests": len(q["reported"]), "unsent": len(r["unsent"]) + len(q["unsent"])}, sort_keys=True))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
