"""The task ledger (DIP-0034). This file is all of the ledger.

One append-only file per writer (ledger/<actor>@<machine>.jsonl), state by
replay, org text printed from state, four commands in, one check, plain git.
Built and proven beside the old ledger in 2-datacore/2-projects/ledger-poc.

    taskledger.py --space DIR --writer ACTOR@MACHINE add TITLE [--state S] [--field k=v ...]
    taskledger.py ... set TASK k=v [k=v ...]       (reopen=true to move a closed task back)
    taskledger.py ... claim TASK | release TASK
    taskledger.py ... check | state [TASK] | print [--out FILE] [--header TEXT]

The writer comes from --writer or $DATACORE_LEDGER_WRITER; there is no default, so
every line says who wrote it. A change the rules refuse is still written (files only
grow), reported on stderr, and the command exits 2.
"""
import copy
import datetime
import contextlib
import hashlib
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

DIR = "ledger"
MARKER = ".datacore/ledger-phase"  # a space whose marker says `taskledger` runs on this ledger (phase E)
FINAL = {"DONE", "CANCELLED"}
ORDER = ["NEXT", "TODO", "WAITING", "REVIEW", "DEFERRED", "DONE", "CANCELLED"]
FIXED = {"id", "holder", "created_by", "author", "worker", "created", "closed"}  # never changed by `set`
LEDGER_FIELDS = {"id", "writer", "n", "prev", "lc", "type", "task"}
LOG_FIELDS = {"id", "writer", "n", "prev", "type"}
ALLOWED_KINDS = frozenset({"create", "set", "claim", "release"})
CLOSING = {"REVIEW", "DONE", "CANCELLED"}  # a repeating task's next occurrence is made here
RUN = {"attempt", "attempt_id", "fence_token", "failures", "waiting_for", "plan", "closed"}  # per-run bookkeeping, never repeated
#: Reserved DIP-0034 vNext fields for Datacore 3.0 forward compatibility.
RESERVED_VNEXT_DATA_FIELDS = frozenset({"depends_on", "rrule", "attempt_id", "fence_token"})
EXTRA_COMMAND_FIELDS = frozenset({"principal_id", "attempt_id", "fence_token"})
COMMAND_FIELDS = frozenset({"id", "type", "task", "data"}) | EXTRA_COMMAND_FIELDS
ENVELOPE_FIELDS = frozenset({"writer", "instance_id", "n", "prev", "lc", "at", "sig", "anchor"})
_SNAPSHOT_CACHE: dict[str, tuple[str, str, str]] = {}


def _check_principal_match(out: dict, writer: str | None) -> None:
    if "principal_id" in out and writer:
        actor = writer.split("@", 1)[0]
        if out["principal_id"] != actor:
            raise ValueError(f"principal_id {out['principal_id']!r} must match writer actor {actor!r}")


def _validated_extra(extra, writer=None) -> dict:
    if extra is None:
        return {}
    if not isinstance(extra, dict):
        raise ValueError(f"event extra must be a mapping, not {type(extra).__name__}")
    bad = sorted(str(k) for k in extra if not isinstance(k, str) or k not in EXTRA_COMMAND_FIELDS)
    if bad:
        raise ValueError(f"event extra contains forbidden keys: {', '.join(bad)}")
    out = {k: v for k, v in extra.items() if v is not None}
    _check_principal_match(out, writer)
    return out


def _resolve_principal_id(event: dict) -> str | None:
    raw_p = event.get("principal_id")
    if isinstance(raw_p, str) and raw_p.strip():
        return raw_p.strip()
    writer = event.get("writer")
    if isinstance(writer, str) and writer.strip():
        return writer.strip().split("@", 1)[0]
    return None


def _command_extra(event: dict) -> dict:
    return {k: event[k] for k in ("principal_id", "attempt_id", "fence_token") if k in event}


def command_payload(event: dict) -> dict:
    """Extract the immutable command projection separated from the transport envelope.

    Transport fields (`writer`, `instance_id`, `n`, `prev`, `lc`, `at`, `sig`,
    `anchor`) may be re-wrapped on conflict recovery without altering this
    canonical command payload.
    """
    if not isinstance(event, dict):
        raise TypeError("event must be a mapping")
    out = {k: event[k] for k in ("id", "type", "task") if k in event}
    if "data" in event:
        out["data"] = copy.deepcopy(event["data"])
    principal = _resolve_principal_id(event)
    if principal:
        out["principal_id"] = principal
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    for opt in ("attempt_id", "fence_token"):
        val = event.get(opt) if event.get(opt) is not None else data.get(opt)
        if val is not None:
            out[opt] = val
    return out


def sha(line):
    return hashlib.sha256(line.encode()).hexdigest()


def task_id(create):
    """A task's id: the first 128 bits of the sha256 of its create event (writer, n, at, title).
    Computed once at creation; a create re-appended by the recovery rule keeps its original id."""
    birth = json.dumps([create["writer"], create["n"], create["at"], create["data"]["title"]])
    return hashlib.sha256(birth.encode()).hexdigest()[:32]


DATES = ("scheduled", "deadline")
ORG_STAMP = re.compile(r"^[<\[](\d{4}-\d{2}-\d{2})(?: \w+)?(?: (\d{1,2}):(\d{2}))?[>\]]$")
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$")
WRITER = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$")


def iso_date(value):
    """A date field as ISO: org stamps (<2026-09-09 Wed>, <2026-08-10 Mon 15:00>) are converted."""
    m = ORG_STAMP.match(value.strip()) if isinstance(value, str) else None
    return (m.group(1) + (f"T{int(m.group(2)):02d}:{m.group(3)}" if m.group(2) else "")) if m else value


def dates(fields):
    """Date fields as ISO. A date the printed list could not show is refused (ValueError), so one
    bad value can never stop the whole list from printing."""
    out = {k: iso_date(v) if k in DATES else v for k, v in fields.items()}
    for k in DATES:
        if out.get(k) is not None and not (isinstance(out[k], str) and ISO.match(out[k])):
            raise ValueError(f"{k}: {fields[k]!r} is not a date (YYYY-MM-DD, optionally THH:MM)")
    return out


def dump(event):
    return json.dumps(event, sort_keys=True, separators=(",", ":"))


def complete(text):
    """The text up to and including its last newline: drops a crash tail."""
    return text[: text.rfind("\n") + 1]


def writer_of(path):
    return Path(path).name[: -len(".jsonl")]


# --- the one check -------------------------------------------------------------

def _clock_problem(at_val, writer, line_no):
    """Flag malformed or far-future (>24h) timestamps without stopping healthy records (LED-7)."""
    if at_val is None:
        return None
    if not isinstance(at_val, str) or not at_val.strip():
        return f"{writer} line {line_no}: invalid clock {at_val!r}"
    try:
        parsed = datetime.datetime.fromisoformat(at_val.replace("Z", "+00:00"))
    except ValueError:
        return f"{writer} line {line_no}: invalid clock {at_val!r}"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    if parsed > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=24):
        return f"{writer} line {line_no}: future clock {at_val}"
    return None


def _validate_event(e, writer, need, prev, i):
    if not isinstance(e, dict) or not need <= set(e):
        return f"{writer} line {i}: missing fields", False
    if e["writer"] != writer:
        return f"{writer} line {i}: written by {e['writer']}", False
    raw_pid = e.get("principal_id")
    if raw_pid is not None and raw_pid != writer.split("@", 1)[0]:
        return f"{writer} line {i}: principal_id {raw_pid!r} disagrees with writer {writer!r}", False
    if not isinstance(e.get("data") or {}, dict):
        return f"{writer} line {i}: data is not a mapping", False
    if e["prev"] != prev:
        return f"{writer} line {i}: chain broken (line {i - 1} or {i} was changed)", True
    if e["n"] != i:
        return f"{writer} line {i}: numbered {e['n']}", False
    return None, False


def parse(text, writer, need=LEDGER_FIELDS):
    """Events of one file, up to its first bad line, and what was wrong.

    A broken `prev` link at line k means line k-1 or line k was changed, so
    both are left out. An unterminated last line is a write in progress (or a
    crash) and is not read at all.
    """
    events, problems, prev = [], [], ""
    for i, line in enumerate(complete(text).splitlines(), 1):
        try:
            e = json.loads(line)
        except ValueError:
            return events, problems + [f"{writer} line {i}: not JSON"]
        err, drop_prev = _validate_event(e, writer, need, prev, i)
        if err:
            return (events[:-1] if drop_prev else events), problems + [err]
        cprob = _clock_problem(e.get("at"), writer, i)
        if cprob:
            problems.append(cprob)
        events.append(e)
        prev = sha(line)
    return events, problems


def load(repo):
    """Every readable event in the space, and every problem found reading."""
    import ledger_recover
    events, problems = [], ledger_recover.check_committed_history(repo)
    for path in sorted((Path(repo) / DIR).glob("*.jsonl")):
        evs, probs = parse(path.read_text(), writer_of(path))
        events += evs
        problems += probs
    return events, problems


def check(repo):
    """Problems in the ledger and in the log beside it."""
    problems = load(repo)[1]
    for path in sorted((Path(repo) / "log").glob("*/*.jsonl")):
        problems += parse(path.read_text(), path.parent.name, LOG_FIELDS)[1]
    return problems


def log_entries(repo):
    """Every entry of the log beside the ledger, oldest file first; each file read only up to its first bad
    line (the same rule as the ledger). The one reader of telemetry in a switched space."""
    for path in sorted((Path(repo) / "log").glob("*/*.jsonl")):
        yield from parse(path.read_text(), path.parent.name, LOG_FIELDS)[0]


def _path_owner_and_fields(name):
    if name.startswith(DIR + "/") and name.endswith(".jsonl"):
        return writer_of(name), LEDGER_FIELDS
    parts = Path(name).parts
    if len(parts) == 3 and parts[0] == "log" and parts[2].endswith(".jsonl"):
        return parts[1], LOG_FIELDS
    return None, None


def _check_changed_content(name, text, owner, need):
    if need is LOG_FIELDS:
        return [f"{name}: {p}" for p in parse(text, owner, LOG_FIELDS)[1]]
    probs = []
    for i, line in enumerate(complete(text).splitlines(), 1):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("writer") and rec.get("writer") != owner:
            probs.append(f"{name}: {owner} line {i}: written by {rec['writer']}")
    return probs


def check_change(old, new, writer):
    """Files only grow, and only your own (both ledger/ and log/). `old`/`new` map path -> text."""
    problems = []
    for name in sorted(set(old) | set(new)):
        owner, need = _path_owner_and_fields(name)
        if owner is None or old.get(name) == new.get(name):
            continue
        o, n = old.get(name), new.get(name)
        if owner != writer:
            problems.append(f"{name}: another writer's file")
        elif n is None:
            problems.append(f"{name}: own file deleted")
        elif o is not None and not n.startswith(complete(o)):
            problems.append(f"{name}: an existing line was changed")
        else:
            problems.extend(_check_changed_content(name, n, owner, need))
    return problems


def writer_here(actor=None):
    """The writer name of this host's tools: $DATACORE_LEDGER_WRITER, else its declared actor @ this machine."""
    import socket
    if not actor and os.environ.get("DATACORE_LEDGER_WRITER"):
        return os.environ["DATACORE_LEDGER_WRITER"]
    if not actor:
        from actor_identity import this_actor
        actor = this_actor(strict=True)
    return actor if "@" in actor else f"{actor}@{socket.gethostname().split('.')[0].lower()}"


def _fenced(repo):
    """Refuse a write under $DATACORE_LEDGER_WRITE_FENCE. Only the test suite sets it, to the real installation;
    the processes a test starts inherit it."""
    for root in filter(None, os.environ.get("DATACORE_LEDGER_WRITE_FENCE", "").split(os.pathsep)):
        if Path(repo).resolve().is_relative_to(Path(root).resolve()):
            raise PermissionError(f"{repo} is inside the fenced installation {root}: a test writes into its own space")


@contextlib.contextmanager
def _locked(path):
    """One writer file is appended by one process at a time on this host (review B1: concurrent appends broke the
    chain). The lock lives outside the repository, at one place for every process of this user."""
    import fcntl
    key = hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()[:32]
    lock = Path.home() / ".cache" / "datacore" / "locks" / f"{key}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as h:
        fcntl.flock(h, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(h, fcntl.LOCK_UN)


def switched(repo):
    """True when the space runs on this ledger: its marker says `taskledger`. The one place the switch is read."""
    try:
        return (Path(repo) / MARKER).read_text().strip() == "taskledger"
    except OSError:
        return False


# --- replay ----------------------------------------------------------------------

def actor(writer):
    """The actor of a writer name (actor@machine); one actor may write from several machines."""
    return writer.split("@", 1)[0] if writer else None


def order(e):
    return (e["lc"], e["writer"], e["n"])


def fold(events):
    state, problems = {}, []
    for e in sorted(events, key=order):
        t, kind, data = e["task"], e["type"], e.get("data") or {}
        where = f"{e['writer']} n={e['n']}"
        if kind == "create":
            if t in state:
                problems.append(f"{where}: task {t} created twice")
                continue
            state[t] = {"title": "", "state": "TODO", "assignee": None, **data,  # a create may carry
                        "id": t, "holder": None, "worker": data.get("worker"),     # who already worked on it
                        "created_by": e["writer"], "created": e.get("at"),
                        "closed": (data.get("closed") or e.get("at")) if data.get("state") in FINAL else None}
            continue
        task = state.get(t)
        if task is None:
            problems.append(f"{where}: {kind} on unknown task {t}")
        elif task["state"] in FINAL and kind != "release" and not (kind == "set" and data.get("reopen")):
            problems.append(f"{where}: {kind} on closed task {t} ignored")  # closed stays closed
        elif kind == "set" and data.get("state") == "DONE" and actor(task["worker"]) == actor(e["writer"]):
            problems.append(f"{where}: DONE on own work for task {t} ignored")  # someone else confirms
        elif kind == "set":
            for k, v in data.items():
                if k == "reopen":
                    continue
                if k in FIXED:
                    problems.append(f"{where}: {k} cannot be set")
                else:
                    task[k] = v
            if task["state"] in FINAL:
                task["holder"] = None
                task["closed"] = task["closed"] if data.get("state") is None else e.get("at")
            else:
                task["closed"] = None
        elif kind == "claim":
            if task["holder"] is None:
                task["holder"] = task["worker"] = e["writer"]
        elif kind == "release":
            if task["holder"] == e["writer"]:
                task["holder"] = None
        else:
            problems.append(f"{where}: unknown event type {kind}")
    return state, problems


def _compute_state(repo):
    events, problems = load(repo)
    state, more = fold(events)
    return state, problems + more


def state_of(repo):
    state, problems, _snap = state_with_snapshot(repo, _make_snapshot=False)
    return state, problems


def tip_fingerprint(repo):
    """Content-addressed SHA-256 fingerprint across all per-writer ledger file tips."""
    from algos.hlc import tip_digest

    ledger_dir = Path(repo) / DIR
    if not ledger_dir.is_dir():
        return tip_digest({})
    tips = {}
    for p in sorted(ledger_dir.glob("*.jsonl")):
        raw = p.read_bytes()
        tips[p.name] = hashlib.sha256(raw).hexdigest()
    return tip_digest(tips)


def _snapshot_cache_hit(repo, key, head_sha, digest, snapshot):
    import ledger_recover
    cached = _SNAPSHOT_CACHE.get(key)
    if cached is None or cached[0] != head_sha or cached[1] != digest:
        return None
    if snapshot is not None and snapshot.digest != digest:
        return None
    return None if ledger_recover.check_committed_history(repo) else cached[2]


def state_with_snapshot(repo, snapshot=None, *, _make_snapshot=True):
    """Return `(state, problems, snapshot)` reusing bounded immutable cached JSON when log tips and HEAD match."""
    from algos.hlc import Snapshot

    key = str(Path(repo).resolve())
    head_sha = (_out(repo, "rev-parse", "--verify", "-q", "HEAD") or "") if is_work_tree(repo) else ""
    digest = tip_fingerprint(repo)
    hit = _snapshot_cache_hit(repo, key, head_sha, digest, snapshot)
    if hit is not None:
        state = json.loads(hit)
        snap = snapshot or (Snapshot(digest=digest, offset=len(state), state=json.loads(hit)) if _make_snapshot else None)
        return state, [], snap
    state, problems = _compute_state(repo)
    if problems:
        return state, problems, None
    payload = json.dumps(state, sort_keys=True)
    _SNAPSHOT_CACHE[key] = (head_sha, digest, payload)
    snap = Snapshot(digest=digest, offset=len(state), state=json.loads(payload)) if _make_snapshot else None
    return state, problems, snap


def _parse_iso_utc(iso):
    if not isinstance(iso, str) or not iso.strip():
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)


def _recently_closed(t, now):
    now_dt, closed_dt = _parse_iso_utc(now), _parse_iso_utc(t.get("closed"))
    if now_dt is None or closed_dt is None:
        return False
    return (now_dt - closed_dt) <= datetime.timedelta(days=1)


SHOWN_AS = {"title", "state", "priority", "tags", "scheduled", "deadline", "body", "parent", "properties",
            "id", "created", "closed", "created_by", "holder", "worker"}


def stamp(iso, active=False, time=True):
    try:
        raw = str(iso).replace("Z", "+00:00")
        d = datetime.datetime.fromisoformat(raw) if "T" in raw else datetime.datetime.fromisoformat(raw + "T00:00")
    except ValueError:
        return f"<{iso}>" if active else f"[{iso}]"
    text = d.strftime("%Y-%m-%d %a" + (" %H:%M" if time else ""))
    return f"<{text}>" if active else f"[{text}]"


def render(state, header="", now=None):
    """Org text for a state: sorted, deterministic, read-only. Open tasks, children under their
    parent, and tasks closed in the day before `now`."""
    def shown(t):
        return t["state"] not in FINAL or _recently_closed(t, now)

    def key(t):
        s = t["state"]
        return (ORDER.index(s) if s in ORDER else len(ORDER), str(t["title"]), t["id"])

    visible = {i: t for i, t in state.items() if shown(t)}
    below = {}
    for t in visible.values():
        below.setdefault(t.get("parent"), []).append(t)

    def holds_work(t, seen=()):  # an area heading (no state) is printed only when open work sits under it
        return bool(t["state"]) or any(holds_work(c, seen + (t["id"],)) for c in below.get(t["id"], [])
                                       if c["id"] not in seen)
    visible = {i: t for i, t in visible.items() if holds_work(t)}
    kids = {}
    for t in visible.values():
        kids.setdefault(t.get("parent") if t.get("parent") in visible else None, []).append(t)

    def prop(k, v):
        lines = str(v).splitlines() or [""]
        if len(lines) == 1:
            return [f"  :{k.upper()}: {lines[0]}"]
        return [f"  :{k.upper()}: |"] + [f"  :   {x}" for x in lines]

    def task(t, level):
        tags = t.get("tags") or []
        tags = [x for x in (tags.strip(":").replace(",", ":").split(":") if isinstance(tags, str) else tags) if x]
        head = f"{'*' * level}" + (f" {t['state']}" if t["state"] else "") \
            + (f" [#{t['priority']}]" if t.get("priority") else "") + f" {t['title']}"  # no state: an area heading
        out = [head + (f"  :{':'.join(tags)}:" if tags else "")]
        plan = [f"SCHEDULED: {stamp(t['scheduled'], True, False)}" if t.get("scheduled") else "",
                f"DEADLINE: {stamp(t['deadline'], True, False)}" if t.get("deadline") else "",
                f"CLOSED: {stamp(t['closed'])}" if t.get("closed") and t["state"] in FINAL else ""]
        if any(plan):
            out.append("  " + " ".join(x for x in plan if x))
        out.append("  :PROPERTIES:")
        out += prop("ID", t["id"])
        if t.get("created"):
            out += prop("CREATED", stamp(t["created"]))
        extra = {**{k: v for k, v in t.items() if k not in SHOWN_AS}, **(t.get("properties") or {})}
        for k in sorted(extra):
            if extra[k] is not None:
                out += prop(k, extra[k])
        out.append("  :END:")
        out += [f"  {x}" for x in str(t.get("body") or "").splitlines()]
        for child in sorted(kids.get(t["id"], []), key=key):
            out += task(child, level + 1)
        return out

    out = ["# Generated from the ledger. Read-only: change tasks with the ledger commands."]
    out += [header, ""] if header else [""]
    for t in sorted(kids.get(None, []), key=key):
        out += task(t, 1)
    return "\n".join(out) + "\n"


# --- one door in --------------------------------------------------------------

def printed(repo, header=""):
    """The space's list as of now: open tasks and those closed in the last day. The one printer of every caller."""
    return render(state_of(repo)[0], header=header,
                  now=datetime.datetime.now(datetime.timezone.utc).isoformat())


def visible_clock(repo):
    """Highest clock visible. A writer's clock only rises along its file, so
    the last complete line of each file is enough."""
    top = 0
    for path in (Path(repo) / DIR).glob("*.jsonl"):
        rows = complete(path.read_text()).splitlines()
        try:
            top = max(top, int(json.loads(rows[-1])["lc"])) if rows else top
        except (ValueError, KeyError, TypeError):
            top = max([top] + [e["lc"] for e in parse(path.read_text(), writer_of(path))[0]])
    return top


def _principal_matches(entry, name, target):
    if str(name).lower() == target:
        return True
    if not isinstance(entry, dict):
        return False
    return target in {str(w).lower() for w in (entry.get("writes_as") or [])}


def _principal_entry(pfile, target):
    import yaml
    doc = yaml.safe_load(pfile.read_text(encoding="utf-8"))
    principals = doc.get("principals") if isinstance(doc, dict) else None
    if not isinstance(principals, dict):
        return None
    for name, entry in principals.items():
        if _principal_matches(entry, name, target):
            return entry if isinstance(entry, dict) else {}
    return None


def _is_declared_agent(pfile, env_actor):
    entry = _principal_entry(pfile, env_actor)
    return entry is not None and str(entry.get("kind", "")).lower() == "agent"


def _env_actor():
    return (os.environ.get("DATACORE_ACTOR") or os.environ.get("DATACORE_POLICY_PRINCIPAL", "")).strip().lower()


def _check_ledger_writer_identity(repo, writer):
    """Prevent an agent from forging another agent's or migration ledger (and any foreign ledger inside an agent run)."""
    env_actor = _env_actor()
    target = (actor(writer) or "").strip().lower()
    if not env_actor or target == env_actor:
        return
    pfile = _principals_file(repo)
    if pfile is None or not _is_declared_agent(pfile, env_actor):
        return
    in_agent_run = bool(os.environ.get("NIGHTSHIFT_RUN") or os.environ.get("DATACORE_POLICY_PRINCIPAL"))
    if in_agent_run or target == "migration" or _is_declared_agent(pfile, target):
        raise PermissionError(f"actor {env_actor!r} cannot write ledger for {writer!r}")


MAX_LEDGER_BYTES = 50 * 1024 * 1024  # matches gitsync.MAX_BYTES so written ledgers are never held back (SYN-10)


def _check_ledger_size(existing_text: str, line: str) -> None:
    total = len(existing_text.encode("utf-8")) + len(line.encode("utf-8"))
    if total >= MAX_LEDGER_BYTES:
        raise ValueError(f"ledger write exceeds size limit of {MAX_LEDGER_BYTES} bytes ({total} bytes)")


class Ledger:
    """The four commands. Every writer (owner, app, agent) uses these."""

    def __init__(self, repo, writer, clock=None):
        if not WRITER.match(writer or ""):
            raise ValueError(f"writer {writer!r} is not actor@machine")
        self.repo, self.writer = Path(repo), writer
        self.path = self.repo / DIR / f"{writer}.jsonl"
        self.now = clock or (lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())

    def _prepare_write(self):
        _check_ledger_writer_identity(self.repo, self.writer)
        _fenced(self.repo)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def add(self, title, state="TODO", **fields):
        key = fields.get("key")
        self._prepare_write()
        with _locked(self.repo / DIR):
            if key and any(t.get("key") == key and t["state"] != "DONE" for t in state_of(self.repo)[0].values()):
                raise ValueError(f"a task with key {key} is open or was cancelled")
            return self._append_unlocked("create", None, {"title": title, "state": state, **dates(fields)})["task"]

    def ensure(self, title, key, state="TODO", **fields):
        """(id, added): the task under `key`, added only when none is open or was cancelled. Repairs, cadences
        and every 'file this once' caller use it (phase E: six check-then-create paths became this one)."""
        self._prepare_write()
        with _locked(self.repo / DIR):
            for t in state_of(self.repo)[0].values():
                if t.get("key") == key and t["state"] != "DONE":
                    return t["id"], False
            return self._append_unlocked("create", None, {"title": title, "state": state, "key": key, **dates(fields)})["task"], True

    def set(self, task, **fields):
        before = state_of(self.repo)[0].get(task) if fields.get("state") in CLOSING else None
        fields = dates(fields)
        event = self.append("set", task, fields)
        rule = before and {**before, **fields}.get("repeat")
        if rule and before["state"] not in CLOSING and before.get("scheduled"):
            keep = {k: v for k, v in {**before, **fields}.items()  # a run's bookkeeping stays with this occurrence
                    if k not in FIXED | RUN | {"state", "title", "scheduled"} and v is not None}
            self.add(before["title"], scheduled=next_date(before["scheduled"], rule, self.now()[:10]),
                     **{**keep, "series": before.get("series") or task, "previous": task})
        return event

    def claim(self, task):
        return self.append("claim", task, {})

    def release(self, task):
        return self.append("release", task, {})

    def _existing_event(self, text, event_id):
        if not event_id or not text:
            return None
        for ev in parse(text, self.writer)[0]:
            if ev.get("id") == event_id:
                return ev
        return None

    def _clean_text(self):
        text = self.path.read_text() if self.path.exists() else ""
        clean = complete(text)
        if text != clean:  # a crash left half a line: drop it
            self.path.write_text(clean)
        return clean

    def append(self, kind, task, data, event_id=None, extra=None):
        self._prepare_write()
        with _locked(self.repo / DIR):
            return self._append_unlocked(kind, task, data, event_id=event_id, extra=extra)

    def _append_unlocked(self, kind, task, data, event_id=None, extra=None):
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"{kind!r} event is refused; record a forward correction with 'set' instead")
        if not isinstance(data, dict):
            raise ValueError(f"event data must be a mapping, not {type(data).__name__}")
        extra_fields = _validated_extra(extra, writer=self.writer)
        _check_ledger_writer_identity(self.repo, self.writer)
        _fenced(self.repo)
        text = self._clean_text()
        prior = self._existing_event(text, event_id)
        if prior is not None:
            return prior
        rows = text.splitlines()
        event = {"id": event_id or uuid.uuid4().hex, "writer": self.writer, "n": len(rows) + 1,
                 "prev": sha(rows[-1]) if rows else "", "lc": visible_clock(self.repo) + 1,
                 "at": self.now(), "type": kind, "task": task, "data": data, **extra_fields}
        if event["task"] is None:  # a new task is named after its create event
            event["task"] = task_id(event)
        line = dump(event) + "\n"
        _check_ledger_size(text, line)
        with self.path.open("a", encoding="utf-8") as h:
            h.write(line)
            h.flush()
            os.fsync(h.fileno())
        return event


def next_date(scheduled, rule, today):
    """Org repeaters (+/++/.) and RFC 5545 RRULEs via algos.scheduler.next_occurrence."""
    from algos.scheduler import next_occurrence

    spec = (rule or "").strip()
    base_str = today if spec.startswith(".+") else (scheduled or today)
    utc = "UNTIL=" in spec.upper() and "Z" in spec.upper()
    tz = datetime.timezone.utc if utc else None
    base_dt = datetime.datetime.fromisoformat(base_str[:10] + "T00:00:00").replace(tzinfo=tz)
    nxt = next_occurrence(spec, base_dt)
    if spec.startswith("++"):
        today_dt = datetime.datetime.fromisoformat(today[:10] + "T00:00:00").replace(tzinfo=tz)
        while nxt <= today_dt:
            nxt = next_occurrence(spec, nxt)
    return nxt.date().isoformat()


def _principals_file(repo):
    env_root = (os.environ.get("DATACORE_ROOT") or "").strip()
    if env_root:
        p = Path(env_root) / ".datacore" / "registry" / "principals.yaml"
        return p if p.is_file() else None
    here = Path(repo).resolve()
    for cand in (here, *here.parents):
        p = cand / ".datacore" / "registry" / "principals.yaml"
        if p.is_file():
            return p
    return None


def _check_log_writer_identity(repo, writer):
    """Prevent a declared agent principal from appending to another actor's log (AGT-10)."""
    env_actor = (os.environ.get("DATACORE_ACTOR") or os.environ.get("DATACORE_POLICY_PRINCIPAL", "")).strip().lower()
    target = (actor(writer) or "").strip().lower()
    if not env_actor or target == env_actor:
        return
    pfile = _principals_file(repo)
    if pfile is not None and _is_declared_agent(pfile, env_actor):
        raise PermissionError(f"actor {env_actor!r} cannot write log for {writer!r}")


class Log:
    """The log beside the ledger: log/<writer>/<YYYY-MM>.jsonl, same line format, never replayed."""

    def __init__(self, repo, writer, clock=None):
        if not WRITER.match(writer or ""):
            raise ValueError(f"writer {writer!r} is not actor@machine")
        self.repo, self.writer = Path(repo), writer
        self.now = clock or (lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())

    def write(self, kind, data, task=None, ref=None):
        _check_log_writer_identity(self.repo, self.writer)
        _fenced(self.repo)
        at = self.now()
        path = self.repo / "log" / self.writer / f"{at[:7]}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(path):
            text = path.read_text() if path.exists() else ""
            if text != complete(text):  # a crash left half a line: drop it
                path.write_text(complete(text))
            rows = complete(text).splitlines()
            entry = {"id": uuid.uuid4().hex, "writer": self.writer, "n": len(rows) + 1,
                     "prev": sha(rows[-1]) if rows else "", "at": at, "type": kind,
                     "task": task, "ref": ref, "data": data}
            payload = dump(entry) + "\n"
            _check_ledger_size(complete(text), payload)
            with path.open("a", encoding="utf-8") as h:
                h.write(payload)
                h.flush()
                os.fsync(h.fileno())
        return entry


# --- transport: plain git ------------------------------------------------------

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}  # never wait on a prompt


def git(repo, *args, check=True, timeout=120):
    """Every git call of the ledger and the runner: a timeout, and no password, passphrase or host-key prompt."""
    cmd = ["git", "-c", "commit.gpgsign=false", *args]
    try:
        p = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, **GIT_ENV})
    except subprocess.TimeoutExpired:
        p = subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p


def at_rev(repo, rev, path):
    p = git(repo, "show", f"{rev}:{path}", check=False)
    return p.stdout if p.returncode == 0 else None


def tree(repo, rev):
    """Ledger files at a revision (None: the working tree)."""
    if rev is None:
        return {f"{DIR}/{p.name}": p.read_text() for p in (Path(repo) / DIR).glob("*.jsonl")}
    p = git(repo, "ls-tree", "--name-only", rev, DIR + "/", check=False)
    names = p.stdout.split() if p.returncode == 0 else []
    return {n: at_rev(repo, rev, n) for n in names}


def has(repo, rev):
    return git(repo, "rev-parse", "--verify", "-q", rev, check=False).returncode == 0


def reappend(repo, writer, base, mine):
    """Write `base` as the writer's file, then re-append the events of `mine`
    that are not in it, with new n, prev and lc. Nothing the writer wrote is lost."""
    led = Ledger(repo, writer)
    led._prepare_write()
    with _locked(led.repo / DIR):
        led.path.write_text(base or "")
        known = {e["id"] for e in parse(base or "", writer)[0]}
        lost = [e for e in parse(mine or "", writer)[0] if e["id"] not in known]
        for e in lost:
            led._append_unlocked(e["type"], e["task"], e["data"], event_id=e["id"], extra=_command_extra(e) or None)
        return len(lost)


OUTSIDE_MAIN_OK_PREFIXES = (DIR + "/", "log/")
OUTSIDE_MAIN_OK_FILES = frozenset({"org/nightshift.org"})
OUTSIDE_MAIN_OK = OUTSIDE_MAIN_OK_PREFIXES


def _outside_main_ok(path: str) -> bool:
    return path in OUTSIDE_MAIN_OK_FILES or path.startswith(OUTSIDE_MAIN_OK_PREFIXES)


def _out(repo, *args):
    p = git(repo, *args, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def _verified_result_commits(repo) -> set[str]:
    """Commit SHAs on origin/main..HEAD created by the runner (`result: <tid>`) for verified REVIEW/DONE tasks."""
    raw = _out(repo, "log", "--format=%H%x00%s", "origin/main..HEAD") or ""
    if not raw:
        return set()
    tasks = state_of(repo)[0]
    ok: set[str] = set()
    for line in raw.splitlines():
        sha, _, subj = line.partition("\x00")
        if not subj.startswith("result: "):
            continue
        tid = subj.removeprefix("result: ").strip()
        task = tasks.get(tid)
        if isinstance(task, dict) and task.get("state") in ("REVIEW", "DONE") and task.get("worker"):
            ok.add(sha)
    return ok


def _commit_touched_files(repo, sha: str) -> list[str]:
    touched = _out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha) or ""
    return touched.splitlines()


def _unverified_commits(repo) -> list[str]:
    verified = _verified_result_commits(repo)
    raw = _out(repo, "rev-list", "origin/main..HEAD") or ""
    return [s for s in raw.splitlines() if s and s not in verified]


def _unpushed_non_artifact_files(repo, diff: str) -> list[str]:
    """Return unpushed paths outside ledger/log touched by commits other than verified runner artifact commits."""
    other_set = {p for p in diff.splitlines() if p and not _outside_main_ok(p)}
    if not other_set:
        return []
    bad: dict[str, None] = {}
    for sha in _unverified_commits(repo):
        for path in _commit_touched_files(repo, sha):
            if path in other_set:
                bad[path] = None
    return list(bad)


def safe_to_sync(repo, online=True):
    """Why the space must not be synced, or "": a sync pushes HEAD to origin main, so HEAD must be main and hold
    nothing unpushed beyond the ledger, the log, and verified runner artifact commits."""
    if not Path(repo).is_dir() or not _out(repo, "rev-parse", "HEAD"):
        return ""
    branch = _out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        return f"on branch {branch}, not main"
    if not _out(repo, "remote", "get-url", "origin"):
        return ""  # nothing to push to
    if online:
        _out(repo, "fetch", "-q", "origin")
    if not _out(repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/main"):
        return "origin/main is unknown: cannot tell what a push would publish"
    diff = _out(repo, "diff", "--name-only", "origin/main...HEAD")
    if diff is None:  # unknown is not empty: nothing is pushed
        return "cannot tell what is unpushed: the comparison with origin/main failed"
    bad = _unpushed_non_artifact_files(repo, diff)
    return "unpushed work outside the ledger: " + ", ".join(bad[:5]) if bad else ""


def is_work_tree(repo):
    return Path(repo).is_dir() and _out(repo, "rev-parse", "--is-inside-work-tree") == "true"


def changed_writers(repo):
    """Writers whose own ledger file or log folder changed here and is not committed yet."""
    status = _out(repo, "status", "--porcelain", "--untracked-files=all", "--", DIR, "log") or ""
    found = set()
    for line in status.splitlines():
        path = line[3:].strip().strip('"')
        if path.startswith(DIR + "/") and path.endswith(".jsonl"):
            found.add(writer_of(path))
        elif path.startswith("log/") and len(path.split("/")) > 2:
            found.add(path.split("/")[1])
    return sorted(w for w in found if WRITER.match(w or ""))


def old_ledger_writes(repo):
    """Commits to the old ledger's event files since the switch marker landed: only a host still on an older core
    writes there, and the task ledger never reads them (review S4: the marker reaches every host by git)."""
    marker = _out(repo, "log", "-1", "--format=%H", "--", MARKER)
    if not marker:
        return []
    found = _out(repo, "log", "--format=%h %an: %s", f"{marker}..HEAD", "--", ".datacore/events") or ""
    found = [line for line in found.splitlines() if line.strip()]
    # Each commit is reported once: it stays in history, so a repeat would only be noise (verification).
    seen_file = Path(repo) / (_out(repo, "rev-parse", "--git-dir") or ".git") / "taskledger-old-writes-seen"
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    new = [line for line in found if line.split()[0] not in seen]
    if new:
        seen_file.write_text("".join(f"{line.split()[0]}\n" for line in found))
    return new


def _cycle_locked(repo, online, writer):
    import ledger_recover
    _rec, problems = ledger_recover.recover_history(repo, online=online)
    if problems:
        return [], problems
    writers = changed_writers(repo)
    for w in writers:  # every writer that changed here commits its own files first
        problems += commit_own(repo, w)["refused"]
    # Then one merge and push, without setting anything aside: a writer that appended after the list was
    # taken keeps its lines where they are, and the next cycle commits them.
    r = sync(repo, writers[0] if writers else (writer or writer_here()), online=online, others=False)
    return writers, problems + r["problems"] + r["refused"]


def cycle(repo, online=True, writer=None, wait=120.0):
    """The hourly cycle for a switched space: each writer that changed here syncs its own files; nothing when
    the space is off main or holds unpushed work beside the ledger (then a person looks first). Under the sync
    marker (.datacore/sync-phase) the one door syncs the whole space instead (DIP-0051)."""
    if is_work_tree(repo) and (_gitsync().switched(repo) or _gitsync().by_hand(repo)):  # by hand: skipped there
        return through_gitsync(repo, online, wait)
    if not is_work_tree(repo):
        return {"synced": [], "refused": f"{repo} is not a git work tree: nothing to sync", "problems": [],
                "warnings": []}
    stale = [f"the old ledger was written after the switch (a host still on an older core?): {c}"
             for c in old_ledger_writes(repo)]
    for text in stale:  # in the space's own log, so every host and the health check see it (verification)
        Log(repo, writer or writer_here()).write("warning", {"text": text})
    why = safe_to_sync(repo, online)
    if why:
        return {"synced": [], "refused": why, "problems": [], "warnings": stale}
    try:
        with _repo_lock(repo, wait):  # the cycle, the watcher's refresh and the fleet sync never run at once (review S2)
            writers, problems = _cycle_locked(repo, online, writer)
    except _gitsync().Busy:  # a running task or another sync holds the space: it is synced after (review 1)
        return {"synced": [], "refused": "", "problems": [], "warnings": stale + ["busy: another sync or a running task holds this space"]}
    # The old-ledger writes are a warning: a problem would stop the print and the night's run (verification).
    return {"synced": writers, "refused": "", "problems": problems, "warnings": stale}


def _gitsync():
    import gitsync
    return gitsync


def through_gitsync(repo, online=True, wait=120.0):
    """The one door's outcome in the cycle's shape: held is refused; busy, offline and the like are not."""
    G = _gitsync()
    r = G.sync_repo(repo, "knowledge", online=online, wait=wait)
    G.report([r], partial=True)
    return {"synced": ["gitsync"] if r["state"] == "synced" else [], "problems": [],
            "refused": r["why"] if r["state"] in ("blocked", "refused") else "",
            "warnings": [f"{r['state']}: {r['why']}"] * (r["state"] not in G.CALM) + r["notes"]}


def _repo_lock(repo, wait=120.0):
    """The one sync lock per repository on this host (gitsync.lock): every syncer and the overnight run take it."""
    return _gitsync().lock(Path(repo), wait)


def _git_commit_paths(repo, writer, paths, result):
    git(repo, "add", "--", *paths)
    if not git(repo, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode:
        return
    p = git(repo, "commit", "-q", "-m", f"ledger: {writer}", "--", *paths, check=False)
    if p.returncode:
        if has(repo, "HEAD"):
            git(repo, "reset", "-q", "HEAD", "--", *paths, check=False)
        else:
            git(repo, "rm", "--cached", "-q", "-r", "--", *paths, check=False)
        err = " ".join((p.stderr or p.stdout or f"exit {p.returncode}").split())[:250]
        result["refused"].append(f"commit refused for {writer}: {err}")


def _own_commit_paths(repo: Path, own: str, writer: str) -> list[str]:
    paths = [p for p in (own, f"log/{writer}") if (repo / p).exists()]
    view = repo / "org" / "nightshift.org"
    if not view.is_symlink() and view.is_file():
        with view.open("r", encoding="utf-8", errors="replace") as fh:
            if fh.read(64).startswith("# Generated from the ledger"):
                paths.append("org/nightshift.org")
    return paths


def commit_own(repo, writer, result=None):
    """The commit step of one writer: its own ledger file (rebuilt on its committed copy if a committed line
    changed; never half a line) and its own log folder. Nothing else is touched."""
    repo, own = Path(repo), f"{DIR}/{writer}.jsonl"
    result = result if result is not None else {"refused": []}
    head = "HEAD" if has(repo, "HEAD") else None
    before, now = (tree(repo, head) if head else {}), tree(repo, None)
    if own in now and own in before and not now[own].startswith(complete(before[own])):
        result["refused"].append(f"{own}: an existing line was changed")
        reappend(repo, writer, before.get(own), now.get(own))
    path = repo / own
    if path.exists() and path.read_text() != complete(path.read_text()):
        path.write_text(complete(path.read_text()))  # never commit half a line
    paths = _own_commit_paths(repo, own, writer)
    if paths:  # a writer commits its own ledger file, log folder, and generated queue view
        _git_commit_paths(repo, writer, paths, result)
    return result


def sync(repo, writer, online=True, others=True):
    """Commit your own file, then (when online) merge and push. Returns what happened."""
    repo, own = Path(repo), f"{DIR}/{writer}.jsonl"
    result = {"pushed": False, "merged": False, "repaired": False, "refused": [], "problems": []}
    if not is_work_tree(repo):  # nothing is moved or committed in a folder git does not hold
        result["problems"].append(f"{repo} is not a git work tree")
        return result
    head = "HEAD" if has(repo, "HEAD") else None
    before, now = (tree(repo, head) if head else {}), tree(repo, None)

    # Another writer's uncommitted lines are set aside for a person, never committed and never lost
    # (owner, 29 November: nothing is discarded). The hourly cycle commits every writer that changed on this
    # host first (commit_own), so a writer still active here is never set aside.
    for problem in (check_change(before, now, writer) if others else []):
        name = problem.split(":")[0]
        if name == own:
            continue  # commit_own rebuilds its own file
        result["refused"].append(problem)
        aside = repo / "ledger-refused" / f"{writer_of(name)}.{sha(now.get(name) or '')[:12]}.jsonl"
        aside.parent.mkdir(exist_ok=True)
        if now.get(name) is not None:
            aside.write_text(now[name])  # kept for a person to decide, never committed
        if name in before:
            (repo / name).write_text(before[name])
        elif (repo / name).exists():
            (repo / name).unlink()  # its lines are safe in ledger-refused/
    commit_own(repo, writer, result)
    if not online:
        return result

    for _ in range(3):
        if git(repo, "fetch", "-q", "origin", check=False).returncode:
            result["problems"].append("fetch failed")
            return result
        if has(repo, "origin/main") and has(repo, "HEAD"):
            seen = tree(repo, "HEAD")
            m = git(repo, "merge", "-q", "--no-edit", "--allow-unrelated-histories", "origin/main", check=False)
            if m.returncode:
                merging = git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0
                if not merging:  # git refused before merging (another writer's uncommitted file): report, never commit
                    result["problems"].append("merge refused: " + " ".join((m.stderr or m.stdout).split())[:300])
                    return result
                resolve(repo, writer, result)
            result["merged"] = True
            repair_own(repo, writer, seen.get(own), result)
            for name, old in seen.items():  # files only grow: the reader's check
                new = at_rev(repo, "HEAD", name)
                if name != own and (new is None or not new.startswith(complete(old))):
                    result["problems"].append(f"{name}: shrank or changed since last seen")
        elif has(repo, "origin/main"):
            git(repo, "reset", "-q", "--hard", "origin/main")  # nothing local yet
        if not has(repo, "HEAD"):
            return result
        if git(repo, "push", "-q", "origin", "HEAD:main", check=False).returncode == 0:
            result["pushed"] = True
            return result
    result["problems"].append("push failed three times")
    return result


def resolve(repo, writer, result):
    """A merge conflict on a ledger file: the published copy wins, and the
    writer's own unpublished events are re-appended after it."""
    names = git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split()
    for name in names:
        if not name.startswith(DIR + "/"):
            git(repo, "merge", "--abort")
            raise RuntimeError(f"conflict outside the ledger: {name}")
        theirs, ours = at_rev(repo, "origin/main", name), at_rev(repo, "HEAD", name)
        if writer_of(name) == writer and edited(ours, theirs, writer):
            reappend(repo, writer, ours, theirs)  # someone edited my file: mine wins
        elif writer_of(name) == writer:
            reappend(repo, writer, theirs, ours)
        else:
            (Path(repo) / name).write_text(theirs or "")
        git(repo, "add", "--", name)
    git(repo, "commit", "-q", "--no-edit")
    result["repaired"] = True


def broken(text, writer):
    return bool(text) and bool(parse(text, writer)[1])


def edited(mine, published, writer):
    """Did someone other than the writer change lines of its file? Either the
    published chain is broken where mine is not, or the same event (same id,
    same position) has different text. A reset or a fork shows different
    events instead, and is left to the published-copy-wins rule."""
    if not mine or not published or mine == published:
        return False
    if broken(published, writer) and not broken(mine, writer):
        return True
    for a, b in zip(complete(mine).splitlines(), complete(published).splitlines()):
        try:
            same_event = json.loads(a)["id"] == json.loads(b)["id"]
        except (ValueError, KeyError, TypeError):
            return not broken(mine, writer)
        if same_event and a != b:
            return True
    return False


def repair_own(repo, writer, mine, result):
    """After a merge: if someone else edited my own file, my committed copy
    wins; any valid events only the published copy has are re-appended."""
    own = f"{DIR}/{writer}.jsonl"
    current = at_rev(repo, "HEAD", own)
    if not edited(mine, current, writer):
        return
    reappend(repo, writer, mine, current)
    git(repo, "add", "--", own)
    git(repo, "commit", "-q", "-m", f"ledger: {writer} repaired its own file", "--", own)
    result["repaired"] = True


# --- command line --------------------------------------------------------------

def value(text):
    """A field value: JSON when it parses (lists, numbers, true), otherwise the text itself."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def pairs(items):
    out = {}
    for item in items:
        k, sep, v = item.partition("=")
        if not sep or not k:
            raise SystemExit(f"expected key=value, got {item!r}")
        out[k] = value(v)
    return out


def refused(repo, event):
    """The rule refusals that name this event (the fold reports them as problems)."""
    where = f"{event['writer']} n={event['n']}:"
    return [p for p in state_of(repo)[1] if p.startswith(where)]


def _cmd_state(repo, task):
    import sys
    state, problems = state_of(repo)
    for p in problems:
        print(p, file=sys.stderr)
    if task and task not in state:
        print(f"no task {task}", file=sys.stderr)
        return 1
    print(json.dumps(state[task] if task else state, indent=1, sort_keys=True))
    return 0


def main(argv=None):
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="taskledger", description="The task ledger (DIP-0034)")
    ap.add_argument("--space", default=".", help="the space folder that holds ledger/")
    ap.add_argument("--writer", default=os.environ.get("DATACORE_LEDGER_WRITER"), help="actor@machine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("title")
    a.add_argument("--state", default="TODO")
    a.add_argument("--field", action="append", default=[])
    s = sub.add_parser("set")
    s.add_argument("task")
    s.add_argument("fields", nargs="+")
    for name in ("claim", "release"):
        sub.add_parser(name).add_argument("task")
    sub.add_parser("check")
    sub.add_parser("cycle", help="the hourly sync of a switched space: each changed writer's own files")
    st = sub.add_parser("state")
    st.add_argument("task", nargs="?")
    pr = sub.add_parser("print")
    pr.add_argument("--out")
    pr.add_argument("--header", default="")
    args = ap.parse_args(argv)
    repo = Path(args.space)

    if args.cmd == "check":
        problems = check(repo)
        print("\n".join(problems) if problems else "ok")
        return 1 if problems else 0
    if args.cmd == "state":
        return _cmd_state(repo, args.task)
    if args.cmd == "cycle":
        out = cycle(repo, writer=args.writer)
        print(json.dumps(out, indent=1))
        for w in out.get("warnings") or []:
            print(f"WARNING: {w}", file=sys.stderr)
        return 1 if out["refused"] or out["problems"] else 0

    if args.cmd == "print":
        text = printed(repo, header=args.header)
        if args.out:  # one step: a reader never sees half a list
            tmp = Path(args.out).with_name(f".{Path(args.out).name}.{os.getpid()}.tmp")
            tmp.write_text(text)
            os.replace(tmp, args.out)
        else:
            sys.stdout.write(text)
        return 0

    if not args.writer:
        print("a writer is required: --writer actor@machine or $DATACORE_LEDGER_WRITER", file=sys.stderr)
        return 1
    try:
        ledger = Ledger(repo, args.writer)
        if args.cmd == "add":
            task = ledger.add(args.title, state=args.state, **pairs(args.field))
            print(task)
            return 0
        if args.cmd == "set":
            event = ledger.set(args.task, **pairs(args.fields))
        else:
            event = getattr(ledger, args.cmd)(args.task)
    except ValueError as err:
        print(str(err), file=sys.stderr)
        return 2
    problems = refused(repo, event)
    for p in problems:
        print(p, file=sys.stderr)
    return 2 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
