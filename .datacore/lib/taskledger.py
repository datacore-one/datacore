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
import subprocess  # noqa: F401
import sys
import uuid
from pathlib import Path

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import taskledger_ops as _ops  # noqa: E402
from taskledger_ops.render import (  # noqa: E402, F401
    SHOWN_AS,
    _parse_iso_utc,
    _recently_closed,
    printed,
    render,
    stamp,
)
from taskledger_ops.sync import (  # noqa: E402, F401
    GIT_ENV,
    OUTSIDE_MAIN_OK,
    OUTSIDE_MAIN_OK_FILES,
    OUTSIDE_MAIN_OK_PREFIXES,
    _commit_touched_files,
    _cycle_locked,
    _git_commit_paths,
    _gitsync,
    _out,
    _outside_main_ok,
    _own_commit_paths,
    _repo_lock,
    _unpushed_non_artifact_files,
    _unverified_commits,
    _verified_result_commits,
    at_rev,
    broken,
    changed_writers,
    commit_own,
    cycle,
    edited,
    git,
    has,
    is_work_tree,
    old_ledger_writes,
    reappend,
    repair_own,
    resolve,
    safe_to_sync,
    sync,
    through_gitsync,
    tree,
)

_ops.bind(__name__, sys.modules.get(__name__), globals())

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


def _fold_create(state, problems, e, data, where):
    t = e["task"]
    if t in state:
        problems.append(f"{where}: task {t} created twice")
        return
    closed = (data.get("closed") or e.get("at")) if data.get("state") in FINAL else None
    state[t] = {
        "title": "", "state": "TODO", "assignee": None, **data,  # a create may carry
        "id": t, "holder": None, "worker": data.get("worker"),   # who already worked on it
        "created_by": e["writer"], "created": e.get("at"), "closed": closed,
    }


def _is_closed_refusal(task, kind, data):
    if task["state"] not in FINAL or kind == "release":
        return False
    return not (kind == "set" and data.get("reopen"))


def _fold_set(task, problems, e, data, where):
    if data.get("state") == "DONE" and actor(task["worker"]) == actor(e["writer"]):
        problems.append(f"{where}: DONE on own work for task {e['task']} ignored")  # someone else confirms
        return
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


def _fold_existing(task, problems, e, kind, data, where):
    if _is_closed_refusal(task, kind, data):
        problems.append(f"{where}: {kind} on closed task {e['task']} ignored")  # closed stays closed
        return
    if kind == "set":
        _fold_set(task, problems, e, data, where)
    elif kind == "claim":
        if task["holder"] is None:
            task["holder"] = task["worker"] = e["writer"]
    elif kind == "release":
        if task["holder"] == e["writer"]:
            task["holder"] = None
    else:
        problems.append(f"{where}: unknown event type {kind}")


def fold(events):
    state, problems = {}, []
    for e in sorted(events, key=order):
        t, kind, data = e["task"], e["type"], e.get("data") or {}
        where = f"{e['writer']} n={e['n']}"
        if kind == "create":
            _fold_create(state, problems, e, data, where)
            continue
        task = state.get(t)
        if task is None:
            problems.append(f"{where}: {kind} on unknown task {t}")
        else:
            _fold_existing(task, problems, e, kind, data, where)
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


# --- one door in --------------------------------------------------------------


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
        self._prepare_write()
        with _locked(self.repo / DIR):
            return self._add_unlocked(title, state, **fields)

    def _add_unlocked(self, title, state="TODO", **fields):
        key = fields.get("key")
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
        """Serialize local close and recurrence admission; each append stays durable separately."""
        self._prepare_write()
        fields = dates(fields)
        with _locked(self.repo / DIR):
            before = state_of(self.repo)[0].get(task) if fields.get("state") in CLOSING else None
            event = self._append_unlocked("set", task, fields)
            if before:
                self._repeat_unlocked(task, before, fields)
            return event

    def _repeat_unlocked(self, task, before, fields):
        rule = {**before, **fields}.get("repeat")
        if rule and before["state"] not in CLOSING and before.get("scheduled"):
            after = state_of(self.repo)[0].get(task)
            if not after or after["state"] != fields.get("state"):
                return  # a refused close cannot create its next occurrence
            keep = {k: v for k, v in {**before, **fields}.items()  # a run's bookkeeping stays with this occurrence
                    if k not in FIXED | RUN | {"state", "title", "scheduled"} and v is not None}
            self._add_unlocked(before["title"], scheduled=next_date(before["scheduled"], rule, self.now()[:10]),
                               **{**keep, "series": before.get("series") or task, "previous": task})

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


# --- command line --------------------------------------------------------------

from taskledger_ops import cli as _cli  # noqa: E402
from taskledger_ops.cli import (  # noqa: E402, F401
    _cmd_state,
    main,
    pairs,
    refused,
)
value = _cli.value

if __name__ == "__main__":
    import taskledger as _self
    raise SystemExit(_self.main())
