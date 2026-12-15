#!/usr/bin/env python3
"""The layer between the chat room and the agent: a gate, tickets, an effect queue.

The shape follows the super-agent design reviewed earlier (trigger, decision,
ticket with a mandate, assignment, durable effects), built small and on the
Datacore ledger instead of on a private database:

- **Gate.** A pure function with safe defaults decides, from who wrote and how
  they addressed the agent, whether a message may start or continue work. No
  model is involved. Every message goes through it, follow-ups included.
- **Tickets.** Work is a task in the ledger: created in the requester's name,
  claimed by the worker, set to REVIEW by the worker, closed by a person. The
  ledger's own rules do the rest (one holder; the worker cannot approve its own
  work; a closed task stays closed).
- **Effect queue.** What must reach the room (the answer) is stored together
  with the result before it is sent, and sent until it succeeds, so a restart
  between "done" and "posted" loses nothing and repeats nothing.

Decisions that are not about a task (rejections, observations) go to a plain
log beside the ledger, not into it.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), "/opt/ledger"]  # beside this file (pod image) or mounted (Compose)
import smallledger as L  # noqa: E402

DEFAULT_POLICY = {
    "mode": "auto",  # off | observe | auto
    "people": {"owner": {"may": ["task", "close"]}},
    "agents": {"coordinator": {"may": ["task"], "on_behalf_of": "owner"}},
    # who (kind) x how they addressed the agent -> accept. A missing cell rejects.
    "admission": {
        "person": {"direct": "accept", "mention": "accept", "thread": "accept"},
        "agent": {"mention": "accept"},
    },
    "mandate": {
        "scope": "tenders",
        "may": ["read public notices and documents", "write in the tenders workspace",
                "record questions for people"],
        "may_not": ["send anything outside", "sign", "set a price", "submit", "log in to a portal"],
        "max_minutes": 60,
    },
}

CLOSE_ALL = re.compile(r"^(zaključi vse|zakljuci vse|/zakljuci-vse|/done-all)\b", re.I)
CLOSE = re.compile(r"^(zaključi|zakljuci|zaključeno|potrjujem|potrjeno|/zakljuci|/done)\b", re.I)
REOPEN = re.compile(r"^(ponovno odpri|/reopen|/odpri)\b", re.I)


@dataclass(frozen=True)
class Trigger:
    id: str
    thread: str
    channel: str
    sender: str
    sender_kind: str            # "person" | "agent"
    addressed: str | None       # "mention" | "direct" | "thread" | None
    text: str


@dataclass(frozen=True)
class Decision:
    verdict: str                # accept | observe | reject | ignore
    reason: str
    action: str = "work"        # work | close | close-all | reopen
    on_behalf_of: str = ""
    mandate: dict | None = None


def gate(t: Trigger, policy: dict) -> Decision:
    """May this message start or continue work? Anything not explicitly allowed is rejected."""
    if t.addressed is None:
        return Decision("ignore", "not addressed to the agent")
    mode = policy.get("mode")
    if mode not in ("auto", "observe"):
        return Decision("reject", f"the gate is not open (mode {mode!r})")
    section = policy.get("people" if t.sender_kind == "person" else "agents") or {}
    entry = section.get(t.sender)
    if not isinstance(entry, dict) or "task" not in (entry.get("may") or []):
        return Decision("reject", f"{t.sender_kind} @{t.sender} is not permitted to give work")
    cell = ((policy.get("admission") or {}).get(t.sender_kind) or {}).get(t.addressed)
    if cell != "accept":
        return Decision("reject", f"a {t.sender_kind} addressing the agent by {t.addressed} is not admitted")
    action = "work"
    if t.sender_kind == "person" and "close" in entry["may"]:
        words = re.sub(r"^(@[\w.-]+\s*)+", "", t.text.strip())
        if CLOSE_ALL.match(words):
            action = "close-all"
        elif CLOSE.match(words):
            action = "close"
        elif REOPEN.match(words):
            action = "reopen"
    why = f"{t.sender_kind} @{t.sender}, {t.addressed}"
    if mode == "observe":
        return Decision("observe", f"would accept: {why}", action, entry.get("on_behalf_of") or t.sender,
                        policy.get("mandate"))
    return Decision("accept", why, action, entry.get("on_behalf_of") or t.sender, policy.get("mandate"))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Desk:
    """Tickets in the ledger, plus the small local store a restart needs."""

    def __init__(self, ledger: Path, db_path: Path, gate_log: Path, worker: str, machine: str,
                 printed: Path | None = None):
        self.ledger, self.db_path, self.gate_log = Path(ledger), Path(db_path), Path(gate_log)
        self.printed = Path(printed) if printed else None
        self.worker, self.worker_writer = worker, f"{worker}@{machine}"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.gate_log.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS triggers (id TEXT PRIMARY KEY, thread TEXT, sender TEXT,
                    verdict TEXT, state TEXT, ticket TEXT, post TEXT, received_at TEXT);
                CREATE TABLE IF NOT EXISTS threads (thread TEXT PRIMARY KEY, ticket TEXT);
                CREATE TABLE IF NOT EXISTS effects (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE,
                    kind TEXT, payload TEXT, created TEXT, attempts INTEGER DEFAULT 0, last_error TEXT,
                    done_at TEXT);
            """)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def room(sender: str) -> str:
        """The writer name for something a person or agent did through the chat room."""
        return f"{sender}@room"

    # ---- intake -----------------------------------------------------------

    def receive(self, t: Trigger, d: Decision) -> bool:
        """Record a trigger and its decision once. False if it was seen before."""
        with self._db() as db:
            cur = db.execute("INSERT OR IGNORE INTO triggers (id, thread, sender, verdict, state, received_at)"
                             " VALUES (?,?,?,?,?,?)", (t.id, t.thread, t.sender, d.verdict, "received", _now()))
            if cur.rowcount == 0:
                return False
        with open(self.gate_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), "trigger": t.id, "thread": t.thread, "channel": t.channel,
                                 "sender": t.sender, "kind": t.sender_kind, "addressed": t.addressed,
                                 "verdict": d.verdict, "action": d.action, "reason": d.reason},
                                ensure_ascii=False) + "\n")
        return True

    # ---- tickets ----------------------------------------------------------

    def _last_ticket(self, thread: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT ticket FROM threads WHERE thread=?", (thread,)).fetchone()
        return row["ticket"] if row else None

    def ticket_for(self, thread: str) -> str | None:
        """The thread's open ticket, if it has one."""
        last = self._last_ticket(thread)
        if last is None:
            return None
        task = L.replay(self.ledger).tasks.get(last)
        return last if task and task["state"] not in L.FINAL else None

    def open_ticket(self, t: Trigger, d: Decision) -> str:
        """Create the ticket in the requester's name (or reuse the thread's open one) and claim it."""
        ticket = self.ticket_for(t.thread)
        if ticket:
            L.set_(self.ledger, self.room(t.sender), ticket, {"state": "TODO", "followup": t.text[:200]})
        else:
            data = {"title": (t.text.strip().splitlines() or [""])[0][:140], "assignee": self.worker,
                    "tags": ["AI"], "requested_by": d.on_behalf_of or t.sender, "thread": t.thread,
                    "channel": t.channel, "trigger": t.id, "mandate": d.mandate}
            previous = self._last_ticket(t.thread)
            if previous:
                data["follows"] = previous
            ticket = L.add(self.ledger, self.room(t.sender), data)
            with self._db() as db:
                db.execute("INSERT INTO threads (thread, ticket) VALUES (?,?) "
                           "ON CONFLICT(thread) DO UPDATE SET ticket=excluded.ticket", (t.thread, ticket))
        L.claim(self.ledger, self.worker_writer, ticket)
        with self._db() as db:
            db.execute("UPDATE triggers SET ticket=? WHERE id=?", (ticket, t.id))
        self.print_tasks()
        return ticket

    def mark_running(self, t: Trigger, ticket: str | None, post: dict) -> None:
        with self._db() as db:
            db.execute("UPDATE triggers SET state='running', ticket=?, post=? WHERE id=?",
                       (ticket, json.dumps(post), t.id))

    def finish(self, t: Trigger, ticket: str | None, ok: bool, answer: str, seconds: int, tool_calls: int,
               session: str | None, post: dict, error: str = "") -> None:
        """The result and the message that announces it are stored together; then the ledger is updated."""
        text = answer if (ok and answer) else ((answer + "\n\n" if answer else "")
                                               + f"Naloge nisem mogel dokončati. Napaka: {error[:300] or 'ni odgovora'}")
        with self._db() as db:  # one transaction
            db.execute("UPDATE triggers SET state=? WHERE id=?", ("finished" if ok else "failed", t.id))
            self._enqueue(db, f"answer:{t.id}", "post", {**post, "text": text, "trigger": t.id, "ok": ok})
        if ticket:
            if ok:
                L.set_(self.ledger, self.worker_writer, ticket,
                       {"state": "REVIEW", "result": answer[:300], "seconds": seconds,
                        "tool_calls": tool_calls, "session": session})
            else:
                L.set_(self.ledger, self.worker_writer, ticket, {"state": "TODO", "last_error": error[:300]})
            L.release(self.ledger, self.worker_writer, ticket)
            self.print_tasks()

    def close(self, thread: str, by: str) -> list[str]:
        """A person closes the thread's ticket. Returns what was actually closed."""
        ticket = self.ticket_for(thread)
        if not ticket:
            return []
        L.set_(self.ledger, self.room(by), ticket, {"state": "DONE", "closed_by": by})
        self.print_tasks()
        return [ticket] if L.replay(self.ledger).tasks[ticket]["state"] == "DONE" else []

    def close_all(self, by: str) -> list[str]:
        """A person closes every ticket that waits for review and was asked for by them."""
        waiting = [t["task"] for t in L.replay(self.ledger).tasks.values()
                   if t["state"] == "REVIEW" and t.get("requested_by") == by]
        for ticket in waiting:
            L.set_(self.ledger, self.room(by), ticket, {"state": "DONE", "closed_by": by})
        state = L.replay(self.ledger).tasks
        self.print_tasks()
        return [t for t in waiting if state[t]["state"] == "DONE"]

    def reopen(self, thread: str, by: str) -> str | None:
        ticket = self._last_ticket(thread)
        if not ticket:
            return None
        L.set_(self.ledger, self.room(by), ticket, {"reopen": True, "state": "TODO", "reopened_by": by})
        self.print_tasks()
        return ticket

    # ---- the printed task list ---------------------------------------------

    def print_tasks(self) -> list[dict]:
        """Print the task list from the ledger (state by replay), for readers that
        should not need the ledger's code. It is never edited; it is printed again
        after every change."""
        st = L.replay(self.ledger)
        label = {"REVIEW": "in review", "DONE": "done", "CANCELLED": "cancelled"}
        rows = []
        for task in st.tasks.values():
            events = [e for e in st.events if e["task"] == task["task"]]
            claims = [e["at"] for e in events if e["type"] == "claim"]
            closed = [e["at"] for e in events if e["type"] == "set" and e["data"].get("state") in L.FINAL]
            state = label.get(task["state"]) or ("in progress" if task["holder"] else "open")
            rows.append({"task": task["task"][:8], "id": task["task"], "state": state,
                         "asked_by": task.get("created_by"), "requested_by": task.get("requested_by"),
                         "to": task.get("assignee"), "taken_by": task.get("worker"),
                         "asked_at": events[0]["at"] if events else None,
                         "taken_at": claims[-1] if claims else None,
                         "ended_at": closed[-1] if task["state"] in L.FINAL and closed else None,
                         "seconds": task.get("seconds"), "tool_calls": task.get("tool_calls"),
                         "text": task.get("title", ""), "thread": task.get("thread"),
                         "last_error": task.get("last_error")})
        rows.sort(key=lambda r: str(r["asked_at"]))
        if self.printed:
            self.printed.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.printed.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            tmp.replace(self.printed)
        return rows

    # ---- effects ----------------------------------------------------------

    @staticmethod
    def _enqueue(db: sqlite3.Connection, key: str, kind: str, payload: dict) -> None:
        db.execute("INSERT OR IGNORE INTO effects (key, kind, payload, created) VALUES (?,?,?,?)",
                   (key, kind, json.dumps(payload, ensure_ascii=False), _now()))

    def enqueue(self, key: str, kind: str, payload: dict) -> None:
        with self._db() as db:
            self._enqueue(db, key, kind, payload)

    def pending(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM effects WHERE done_at IS NULL ORDER BY id").fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def deliver(self, send) -> int:
        """Try every pending effect once, oldest first. An effect leaves the queue only on success."""
        done = 0
        for effect in self.pending():
            try:
                send(effect)
            except Exception as e:  # noqa: BLE001 - whatever went wrong, the effect stays queued
                with self._db() as db:
                    db.execute("UPDATE effects SET attempts=attempts+1, last_error=? WHERE id=?",
                               (repr(e)[:300], effect["id"]))
                continue
            with self._db() as db:
                db.execute("UPDATE effects SET done_at=?, attempts=attempts+1 WHERE id=?", (_now(), effect["id"]))
            done += 1
        return done

    # ---- after a restart --------------------------------------------------

    def recover(self) -> list[str]:
        """Work that was running when the process died: give the ticket back and say so in the room."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM triggers WHERE state='running'").fetchall()
        tickets = []
        for r in rows:
            if r["ticket"]:
                L.set_(self.ledger, self.worker_writer, r["ticket"],
                       {"state": "TODO", "last_error": "interrupted by a restart of the agent's host process"})
                L.release(self.ledger, self.worker_writer, r["ticket"])
                tickets.append(r["ticket"])
            with self._db() as db:
                db.execute("UPDATE triggers SET state='interrupted' WHERE id=?", (r["id"],))
                self._enqueue(db, f"interrupted:{r['id']}", "post",
                              {**json.loads(r["post"] or "{}"), "trigger": r["id"], "ok": False,
                               "text": "Delo na tej nalogi je prekinil ponovni zagon. Naloga je spet prosta; "
                                       "napiši »nadaljuj«, da jo prevzamem znova."})
        self.print_tasks()
        return tickets


def load_policy(path: Path) -> dict:
    """The policy file is edited by a person on the machine; the agent's shell cannot write it."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(DEFAULT_POLICY, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return json.loads(json.dumps(DEFAULT_POLICY))


if __name__ == "__main__":
    print(json.dumps(DEFAULT_POLICY, indent=1, ensure_ascii=False))
    time.sleep(0)
