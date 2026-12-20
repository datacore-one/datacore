"""Org-mode rendering for the task ledger (DIP-0034)."""
import datetime

from taskledger_ops import facade as _tl

SHOWN_AS = {"title", "state", "priority", "tags", "scheduled", "deadline", "body", "parent", "properties",
            "id", "created", "closed", "created_by", "holder", "worker"}


def _parse_iso_utc(iso):
    if not isinstance(iso, str) or not iso.strip():
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)


def _recently_closed(t, now):
    tl = _tl()
    now_dt, closed_dt = tl._parse_iso_utc(now), tl._parse_iso_utc(t.get("closed"))
    if now_dt is None or closed_dt is None:
        return False
    return (now_dt - closed_dt) <= datetime.timedelta(days=1)


def stamp(iso, active=False, time=True):
    try:
        raw = str(iso).replace("Z", "+00:00")
        d = datetime.datetime.fromisoformat(raw) if "T" in raw else datetime.datetime.fromisoformat(raw + "T00:00")
    except ValueError:
        return f"<{iso}>" if active else f"[{iso}]"
    text = d.strftime("%Y-%m-%d %a" + (" %H:%M" if time else ""))
    return f"<{text}>" if active else f"[{text}]"


def _is_shown(task, now):
    tl = _tl()
    return task["state"] not in tl.FINAL or tl._recently_closed(task, now)


def _sort_key(task):
    order = _tl().ORDER
    s = task["state"]
    return (order.index(s) if s in order else len(order), str(task["title"]), task["id"])


def _holds_work(task, below, seen=()):
    """An area heading (no state) is printed only when open work sits under it."""
    if task["state"]:
        return True
    next_seen = seen + (task["id"],)
    for child in below.get(task["id"], []):
        if child["id"] not in seen and _holds_work(child, below, next_seen):
            return True
    return False


def _build_children_map(state, now):
    visible = {i: t for i, t in state.items() if _is_shown(t, now)}
    below = {}
    for t in visible.values():
        below.setdefault(t.get("parent"), []).append(t)
    visible = {i: t for i, t in visible.items() if _holds_work(t, below)}
    kids = {}
    for t in visible.values():
        parent = t.get("parent") if t.get("parent") in visible else None
        kids.setdefault(parent, []).append(t)
    return kids


def _format_prop(k, v):
    lines = str(v).splitlines() or [""]
    if len(lines) == 1:
        return [f"  :{k.upper()}: {lines[0]}"]
    return [f"  :{k.upper()}: |"] + [f"  :   {x}" for x in lines]


def _normalize_tags(raw):
    if not raw:
        return []
    items = raw.strip(":").replace(",", ":").split(":") if isinstance(raw, str) else raw
    return [x for x in items if x]


def _task_heading(t, level):
    tags = _normalize_tags(t.get("tags"))
    state_part = f" {t['state']}" if t["state"] else ""
    prio_part = f" [#{t['priority']}]" if t.get("priority") else ""
    tag_part = f"  :{':'.join(tags)}:" if tags else ""
    return f"{'*' * level}{state_part}{prio_part} {t['title']}{tag_part}"


def _task_planning(t):
    tl = _tl()
    parts = []
    if t.get("scheduled"):
        parts.append(f"SCHEDULED: {tl.stamp(t['scheduled'], True, False)}")
    if t.get("deadline"):
        parts.append(f"DEADLINE: {tl.stamp(t['deadline'], True, False)}")
    if t.get("closed") and t["state"] in tl.FINAL:
        parts.append(f"CLOSED: {tl.stamp(t['closed'])}")
    return "  " + " ".join(parts) if parts else None


def _task_properties(t):
    tl = _tl()
    out = ["  :PROPERTIES:"]
    out += _format_prop("ID", t["id"])
    if t.get("created"):
        out += _format_prop("CREATED", tl.stamp(t["created"]))
    extra = {k: v for k, v in t.items() if k not in tl.SHOWN_AS}
    extra.update(t.get("properties") or {})
    for k in sorted(extra):
        if extra[k] is not None:
            out += _format_prop(k, extra[k])
    out.append("  :END:")
    return out


def _render_task(t, level, kids):
    out = [_task_heading(t, level)]
    plan = _task_planning(t)
    if plan:
        out.append(plan)
    out += _task_properties(t)
    out += [f"  {x}" for x in str(t.get("body") or "").splitlines()]
    for child in sorted(kids.get(t["id"], []), key=_sort_key):
        out += _render_task(child, level + 1, kids)
    return out


def render(state, header="", now=None):
    """Org text for a state: sorted, deterministic, read-only. Open tasks, children under their
    parent, and tasks closed in the day before `now`."""
    kids = _build_children_map(state, now)
    out = ["# Generated from the ledger. Read-only: change tasks with the ledger commands."]
    out += [header, ""] if header else [""]
    for t in sorted(kids.get(None, []), key=_sort_key):
        out += _render_task(t, 1, kids)
    return "\n".join(out) + "\n"


def printed(repo, header=""):
    """The space's list as of now: open tasks and those closed in the last day. The one printer of every caller."""
    tl = _tl()
    return tl.render(tl.state_of(repo)[0], header=header,
                     now=tl.datetime.datetime.now(datetime.timezone.utc).isoformat())
