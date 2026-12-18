"""Disposable current-ledger fixture for the preserved task-edit contract.

No installed practice space is read or changed. Legacy-shaped observations
below only adapt field names; they do not implement ingest or repair behavior.
The actual taskledger cycle and projector decide every outcome.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

INSTALL = Path(__file__).resolve().parents[4]
LIB = INSTALL / ".datacore" / "lib"
HUMAN = "drill-human"
AGENT = "drill-agent"


def seed_space(root):
    import taskledger as L
    import ledger_project_org as P
    space = root / "1-drill"
    (space / "org").mkdir(parents=True)
    (space / ".datacore").mkdir()
    (space / ".datacore/ledger-phase").write_text("taskledger\n")
    (space / "org/inbox.org").write_text("#+TITLE: Inbox\n")
    for args in (("init", "-qb", "main"), ("config", "user.name", "Promise fixture"),
                 ("config", "user.email", "fixture@example.invalid"),
                 ("config", "core.hooksPath", "/dev/null")):
        subprocess.run(["git", "-C", str(space), *args], check=True, capture_output=True)
    for n in range(6):
        L.Ledger(space, HUMAN + "@fixture").add(f"Drill task {n}", state="TODO")
    P.project_space(space)
    subprocess.run(["git", "-C", str(space), "add", "."], check=True)
    subprocess.run(["git", "-C", str(space), "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], check=True)
    return space


@dataclass
class Cycle:
    ingest_error: str | None = None
    project: str | None = None
    sync: dict = field(default_factory=dict)

    @property
    def stopped(self):
        return bool(self.ingest_error or (self.project or "").startswith("REFUSED"))

    @property
    def reason(self):
        return self.ingest_error or self.project or ""


def cycle(space):
    import taskledger as L
    import ledger_project_org as P
    out = Cycle()
    try:
        out.sync = L.cycle(space, online=False, writer=HUMAN + "@fixture")
        if out.sync["refused"] or out.sync["problems"]:
            out.ingest_error = str(out.sync)
        else:
            out.project = P.project_space(space)
    except Exception as exc:
        out.ingest_error = f"{type(exc).__name__}: {exc}"
    return out


def state(space):
    import taskledger as L
    tasks, problems = L.state_of(space)
    assert not problems, problems
    items = {}
    for ident, task in tasks.items():
        payload = dict(task)
        payload["org"] = {key: task.get(key) for key in ("body", "properties", "priority")}
        status = "dismissed" if task["state"] in ("DONE", "CANCELLED") else "created"
        items[ident] = SimpleNamespace(id=ident, payload=payload, title=task["title"], status=status,
                                      closed_kind="done" if task["state"] == "DONE" else None,
                                      edit_conflicts=task.get("edit_conflicts", []))
    return SimpleNamespace(items=items)


def events(space):
    import taskledger as L
    return L.load(space)[0]


def agent_edit(space, item_id, fields):
    import taskledger as L
    L.Ledger(space, AGENT + "@fixture").set(item_id, **fields)


def base_text(space):
    import ledger_project_org as P
    last = P._last_print(space)
    return last.read_text() if last and last.exists() else None


# ── org text, edited the way a person edits it ────────────────────────────────

HEADING = re.compile(r"^(\*+) ")


def org(space: Path) -> Path:
    return space / "org" / "next_actions.org"


def read(space: Path) -> str:
    return org(space).read_text(encoding="utf-8")


def write(space: Path, text: str) -> None:
    org(space).write_text(text, encoding="utf-8")


def _lines(text: str) -> list[str]:
    return text.split("\n")


def block(text: str, item_id: str) -> tuple[int, int]:
    """(start, end) line indexes of the heading whose OWN drawer has `:ID: item_id`, subtree included."""
    lines = _lines(text)
    for i, line in enumerate(lines):
        m = HEADING.match(line)
        if not m:
            continue
        level = len(m.group(1))
        j = i + 1
        own = True
        found = False
        while j < len(lines):
            mm = HEADING.match(lines[j])
            if mm and len(mm.group(1)) <= level:
                break
            if mm:
                own = False
            if own and re.match(rf"^\s*:ID:\s*{re.escape(item_id)}\s*$", lines[j]):
                found = True
            j += 1
        if found:
            return i, j
    raise KeyError(f"no heading with :ID: {item_id}")


def heading_order(text: str) -> list[str]:
    """Item ids in file order."""
    return re.findall(r"^\s*:ID:\s*(\S+)\s*$", text, re.M)


def edit_heading(text: str, item_id: str, fn) -> str:
    lines = _lines(text)
    s, _ = block(text, item_id)
    lines[s] = fn(lines[s])
    return "\n".join(lines)


def set_state(text: str, item_id: str, new: str) -> str:
    return edit_heading(text, item_id,
                        lambda h: re.sub(r"^(\*+) (TODO|NEXT|WAITING|REVIEW|DONE|DEFERRED|CANCELLED) ",
                                         rf"\1 {new} ", h))


def retitle(text: str, item_id: str, new_title: str) -> str:
    def fn(h):
        m = re.match(r"^(\*+ (?:TODO|NEXT|WAITING|REVIEW|DONE|DEFERRED|CANCELLED) (?:\[#[A-C]\] )?)(.*?)(\s+:[\w@:]+:)?$", h)
        return f"{m.group(1)}{new_title}{m.group(3) or ''}"
    return edit_heading(text, item_id, fn)


def add_property(text: str, item_id: str, key: str, value: str) -> str:
    lines = _lines(text)
    s, e = block(text, item_id)
    for k in range(s, e):
        if re.match(rf"^\s*:ID:\s*{re.escape(item_id)}\s*$", lines[k]):
            indent = re.match(r"^(\s*)", lines[k]).group(1)
            lines.insert(k, f"{indent}:{key}: {value}")
            return "\n".join(lines)
    raise KeyError(item_id)


def append_body(text: str, item_id: str, body_lines: list[str]) -> str:
    lines = _lines(text)
    s, e = block(text, item_id)
    end = e
    while end > s + 1 and not lines[end - 1].strip():
        end -= 1
    lines[end:end] = body_lines
    return "\n".join(lines)


def after_drawer(text: str, item_id: str, new_lines: list[str]) -> str:
    """Insert lines right after the item's PROPERTIES drawer (where Emacs puts LOGBOOK)."""
    lines = _lines(text)
    s, e = block(text, item_id)
    for k in range(s, e):
        if lines[k].strip() == ":END:":
            lines[k + 1:k + 1] = new_lines
            return "\n".join(lines)
    raise KeyError(item_id)


def remove_block(text: str, item_id: str) -> tuple[str, str]:
    lines = _lines(text)
    s, e = block(text, item_id)
    removed = "\n".join(lines[s:e])
    return "\n".join(lines[:s] + lines[e:]), removed


def insert_after(text: str, item_id: str, new_block: str) -> str:
    lines = _lines(text)
    _, e = block(text, item_id)
    lines[e:e] = new_block.rstrip("\n").split("\n") + [""]
    return "\n".join(lines)


def swap(text: str, a: str, b: str) -> str:
    lines = _lines(text)
    sa, ea = block(text, a)
    sb, eb = block(text, b)
    if sa > sb:
        (sa, ea), (sb, eb) = (sb, eb), (sa, ea)
    return "\n".join(lines[:sa] + lines[sb:eb] + lines[ea:sb] + lines[sa:ea] + lines[eb:])


def pick_items(space: Path, n: int = 3) -> list[str]:
    """`n` live, level-1, childless TODO items, in file order -- the ones a gesture targets."""
    st = state(space)
    text = read(space)
    out = []
    for item_id in heading_order(text):
        item = st.items.get(item_id)
        if item is None or item.status == "dismissed":
            continue
        s, e = block(text, item_id)
        first = _lines(text)[s]
        if not re.match(r"^\* (TODO|NEXT|WAITING) ", first):
            continue
        if any(HEADING.match(l) for l in _lines(text)[s + 1:e]):
            continue
        out.append(item_id)
        if len(out) == n:
            return out
    raise RuntimeError(f"SETUP: the copy has fewer than {n} childless level-1 open tasks")


def conflict_named(space: Path, item_id: str) -> bool:
    """A recorded, named conflict for THIS item: retained in the ledger, or rendered in the file."""
    item = state(space).items.get(item_id)
    if item is not None and item.edit_conflicts:
        return True
    text = read(space)
    for m in re.finditer(r"^\*+ .*:conflict:.*$", text, re.M):
        s = m.start()
        nxt = re.search(r"^\* ", text[m.end():], re.M)
        chunk = text[s: m.end() + (nxt.start() if nxt else len(text) - m.end())]
        if item_id in chunk:
            return True
    return False


# ── one door in (owner decision 8, 2026-10-04) ────────────────────────────────
# An edit made to a view that is not applied to the ledger is HELD as one entry
# in the space's inbox.org, carrying the task id (:VIEW_EDIT_OF:), what changed
# (:VIEW_CHANGE:), the file (:VIEW_FILE:) and the human's text.

def inbox_text(space: Path) -> str:
    p = space / "org" / "inbox.org"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def held_entries(space: Path) -> list[dict]:
    """Every inbox entry that holds an edit made to a view: id, change, full text."""
    text = inbox_text(space)
    out = []
    starts = [m.start() for m in re.finditer(r"^\* ", text, re.M)] + [len(text)]
    for s, e in zip(starts, starts[1:]):
        chunk = text[s:e]
        m = re.search(r"^\s*:VIEW_EDIT_OF:\s*(\S+)\s*$", chunk, re.M)
        if m:
            change = re.search(r"^\s*:VIEW_CHANGE:\s*(.+?)\s*$", chunk, re.M)
            out.append({"of": m.group(1), "change": change.group(1) if change else "",
                        "text": chunk, "needs_review": "[NEEDS_REVIEW]" in chunk.split("\n", 1)[0]})
    return out
