"""Runner admission, scheduling, budget, intent, remote-claim, and resilience guards for taskrun.py.

Keeps taskrun.py under the complexity ratchet while wiring core algorithms
(`algos.scheduler`, `algos.resilience`) and operational safety invariants
(CAD-12, NS-2, NS-6, NS-7, NS-8, MEM-58, OPS-13, OPS-23).
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

import taskledger as L
from algos.resilience import BreakerState, CircuitBreaker, TokenBucket, full_jitter_delay
from algos.scheduler import PriorityQueue, ScheduledTask

_GIT_CONFLICT_MARKERS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply")
_WORD_RE = re.compile(r"[a-z0-9_-]+")
_HEADING_RE = re.compile(r"^\*+\s")


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _ts(iso: str | None, default: float) -> float:
    if not iso:
        return default
    try:
        raw = str(iso).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(raw if ("T" in raw or " " in raw) else raw + "T00:00:00")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return default


def prioritize(picked: list[tuple[Path, dict]], priority_map: dict[str, int]) -> list[tuple[Path, dict]]:
    """Order due tasks with algos.scheduler.PriorityQueue (priority, NEXT before TODO, scheduled, created, id)."""
    pq = PriorityQueue()
    by_key: dict[str, tuple[Path, dict]] = {}
    default_prio = len(priority_map)
    for idx, (space, task) in enumerate(picked):
        key = f"{task['id']}\x00{idx}"
        by_key[key] = (space, task)
        base = priority_map.get(task.get("priority"), default_prio)
        pq.push(
            ScheduledTask(
                task_id=key,
                priority=base * 2 + (0 if task.get("state") == "NEXT" else 1),
                scheduled_ts=_ts(task.get("scheduled"), float("inf")),
                created_ts=_ts(task.get("created"), 0.0),
                overdue=False,
            )
        )
    out: list[tuple[Path, dict]] = []
    while len(pq):
        out.append(by_key[pq.pop().task_id])
    return out


def has_done_when(task: dict, prop_fn) -> bool:
    """True when a task carries an executable check or an explicit DONE_WHEN / ACCEPTANCE_CRITERIA."""
    for val in (task.get("check"), prop_fn(task, "done_when"), prop_fn(task, "acceptance_criteria")):
        if val is not None and str(val).strip():
            return True
    return False


def _should_bounce_missing_done(t: dict, agent: str, overnight: bool, events: list, is_person, helpers: tuple) -> bool:
    is_mine_fn, tags_of_fn, approved_fn, human_only_fn, fixes_itself_fn = helpers
    if human_only_fn(str(t.get("title")), str(t.get("body") or "")) or fixes_itself_fn(t, agent):
        return False
    if is_mine_fn(t, agent, overnight):
        return True
    unassigned_ai = overnight and not t.get("assignee") and not t.get("runner") and "AI" in tags_of_fn(t)
    return unassigned_ai and approved_fn(events, t["id"], is_person)


def bounce_missing_acceptance(
    space: Path,
    writer: str,
    agent: str,
    today: str,
    overnight: bool,
    is_person,
    refused: list[str],
    helpers: tuple,
) -> None:
    """Send back eligible open tasks lacking DONE_WHEN/check before execution (NS-2)."""
    readable_fn, free_fn, is_mine_fn, tags_of_fn, prop_fn, approved_fn, human_only_fn, fixes_itself_fn = helpers
    state, events = L.state_of(space)[0], L.load(space)[0]
    led = L.Ledger(space, writer)
    check_helpers = (is_mine_fn, tags_of_fn, approved_fn, human_only_fn, fixes_itself_fn)
    for t in readable_fn(state, []):
        if not free_fn(t, today) or has_done_when(t, prop_fn):
            continue
        if not _should_bounce_missing_done(t, agent, overnight, events, is_person, check_helpers):
            continue
        led.set(
            t["id"],
            state="WAITING",
            waiting_for="missing DONE_WHEN: add clear acceptance criteria before starting",
        )
        refused.append(t["id"])


def _is_fatal_ledger_problem(problem: str) -> bool:
    low = problem.lower()
    return any(tok in low for tok in ("not json", "forked", "cannot read", "unreadable"))


def space_fault(space: Path, git_fn, held_marker_fn, safe_to_sync_fn, online: bool) -> str:
    """Return a non-empty reason if `space` must sit out before running tasks (NS-6)."""
    marker = held_marker_fn(space)
    if marker.exists():
        return "held for a person: " + marker.read_text().strip()[:200]
    gitdir = git_fn(space, "rev-parse", "--absolute-git-dir")
    if gitdir:
        gpath = Path(gitdir)
        for name in _GIT_CONFLICT_MARKERS:
            if (gpath / name).exists():
                return f"unfinished git operation ({name})"
    _events, problems = L.load(space)
    fatal = [p for p in problems if _is_fatal_ledger_problem(p)]
    if fatal:
        return "corrupt ledger: " + "; ".join(fatal[:3])[:250]
    return safe_to_sync_fn(space, online)


def _walk_up_file(space: Path, rel: str) -> Path | None:
    here = Path(space).resolve()
    for cand in (here, *here.parents):
        p = cand / rel
        if p.is_file():
            return p
        if cand != here and (cand / ".datacore").is_dir():
            break
    return None


def _find_root_file(spaces: list[Path], rel: str) -> Path | None:
    for space in spaces:
        hit = _walk_up_file(space, rel)
        if hit is not None:
            return hit
    env_root = (os.environ.get("DATACORE_ROOT") or "").strip()
    if not env_root:
        return None
    root = Path(env_root).resolve()
    p = root / rel
    return p if p.is_file() and any(Path(s).resolve().is_relative_to(root) for s in spaces) else None


def _parse_intents(path: Path) -> tuple[set[str], set[str]]:
    on_kw: set[str] = set()
    off_kw: set[str] = set()
    switch: str | None = None
    keywords: list[str] = []

    def flush() -> None:
        if switch == "on":
            on_kw.update(keywords)
        elif switch == "off":
            off_kw.update(keywords)

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if _HEADING_RE.match(raw):
            flush()
            switch, keywords = None, []
        elif line.upper().startswith(":SWITCH:"):
            switch = line.split(":", 2)[2].strip().lower()
        elif line.upper().startswith(":KEYWORDS:"):
            val = line.split(":", 2)[2].strip().lower()
            keywords = [w for w in re.split(r"[\s,;]+", val) if w]
    flush()
    return on_kw, off_kw


def _task_blocked_by_intents(task: dict, tags_of_fn, on_kw: set[str], off_kw: set[str]) -> bool:
    terms = {t.lower() for t in tags_of_fn(task) if t.upper() != "AI"}
    terms.update(_WORD_RE.findall((task.get("title") or "").lower()))
    terms.update(_WORD_RE.findall((task.get("body") or "").lower()))
    if off_kw & terms:
        return True
    return bool(on_kw) and not (on_kw & terms)


def filter_by_intents(
    picked: list[tuple[Path, dict]],
    tags_of_fn,
    refused: list[str],
    where: dict[str, str],
) -> list[tuple[Path, dict]]:
    """Keep only tasks within active intents when `.datacore/intents.org` declares switches (MEM-58)."""
    if not picked:
        return picked
    intents_path = _find_root_file([s for s, _ in picked], ".datacore/intents.org")
    if intents_path is None:
        return picked
    on_kw, off_kw = _parse_intents(intents_path)
    if not on_kw and not off_kw:
        return picked
    kept: list[tuple[Path, dict]] = []
    for space, task in picked:
        if _task_blocked_by_intents(task, tags_of_fn, on_kw, off_kw):
            refused.append(task["id"])
            where[task["id"]] = str(space)
        else:
            kept.append((space, task))
    return kept


def _agent_budget_info(spaces: list[Path], agent: str) -> tuple[float | None, set[str]]:
    import yaml

    pfile = _find_root_file(spaces, ".datacore/registry/principals.yaml")
    if pfile is None:
        return None, {agent}
    doc = yaml.safe_load(pfile.read_text(encoding="utf-8"))
    principals = doc.get("principals") if isinstance(doc, dict) else None
    if not isinstance(principals, dict):
        return None, {agent}
    for name, entry in principals.items():
        if not isinstance(entry, dict):
            continue
        aliases = {str(name), *(str(w) for w in entry.get("writes_as") or [])}
        if agent in aliases:
            cap = entry.get("budget_monthly_usd")
            return (float(cap) if cap is not None else None), aliases
    return None, {agent}


def _positive_cents(ev) -> float:
    if not isinstance(ev, dict) or ev.get("type") != "spend":
        return 0.0
    data = ev.get("data")
    if not isinstance(data, dict):
        return 0.0
    try:
        val = float(data.get("cost_cents") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return val if math.isfinite(val) and val > 0.0 else 0.0


def _file_spent_cents(path: Path, aliases: set[str]) -> float:
    total = 0.0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and L.actor(str(ev.get("writer") or "")) in aliases:
            total += _positive_cents(ev)
    return total


def _monthly_spent_cents(spaces: list[Path], aliases: set[str], month: str) -> float:
    total = 0.0
    for space in spaces:
        log_dir = Path(space) / "log"
        if not log_dir.is_dir():
            continue
        for p in sorted(log_dir.glob(f"*/{month}.jsonl")):
            total += _file_spent_cents(p, aliases)
    return total


def budget_exceeded(spaces: list[Path], agent: str, today: str) -> str:
    """Return a non-empty deferral reason when `agent` has reached its declared monthly budget (NS-7)."""
    cap_usd, aliases = _agent_budget_info(spaces, agent)
    if cap_usd is None:
        return ""
    cap_cents = round(cap_usd * 100.0, 6)
    spent_cents = round(_monthly_spent_cents(spaces, aliases, today[:7]), 6)
    if spent_cents >= cap_cents:
        return f"monthly budget cap reached ({spent_cents / 100:.2f} >= {cap_usd:.2f} USD)"
    return ""


def _task_revision(space: Path, tid: str) -> int:
    events = L.load(space)[0]
    return sum(1 for e in events if e.get("task") == tid and e.get("type") in ("create", "set"))


def claim_remote_lock(space: Path, tid: str, task: dict, writer: str, online: bool) -> bool:
    """Atomic create-only Git ref CAS across independent clones contending for the same task (NS-8)."""
    if not online or not L.is_work_tree(space) or not L.has(space, "origin/main"):
        return True
    before_head = L.git(space, "rev-parse", "HEAD", check=False).stdout.strip()
    res = L.commit_own(space, writer)
    after_head = L.git(space, "rev-parse", "HEAD", check=False).stdout.strip()
    if res.get("refused") or not after_head or after_head == before_head:
        return False
    rev = _task_revision(space, tid)
    ref = f"refs/datacore/claims/{tid}-r{rev}-f{_safe_int(task.get('failures'))}"
    pushed = L.git(space, "push", "-q", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}", check=False)
    return pushed.returncode == 0


class ResilienceGate:
    """Per-run admission, retry jitter, and circuit-breaker wrapper over algos.resilience (OPS-23)."""

    def __init__(self) -> None:
        self.bucket = TokenBucket(capacity=64.0, refill_per_sec=1.0, tokens=64.0, updated_at=time.monotonic())
        self.breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=60.0)

    def admit(self, task: dict) -> bool:
        now_t = time.monotonic()
        was_open = self.breaker.state is BreakerState.OPEN
        if not self.breaker.allow(now=now_t):
            return False
        if not self.bucket.allow(1.0, now=now_t):
            if was_open and self.breaker.state is BreakerState.HALF_OPEN:
                self.breaker.state = BreakerState.OPEN
                self.breaker.opened_at = now_t
            return False
        failures = _safe_int(task.get("failures"))
        if failures > 0:
            delay = float(full_jitter_delay(failures))
            if delay > 0:
                time.sleep(min(delay, 60.0))
        return True

    def observe(self, result: dict, stop) -> float | None:
        outcome = result.get("outcome")
        if stop:
            self.breaker.record_failure(now=time.monotonic())
            return float(full_jitter_delay(1))
        if outcome in ("failed", "unknown", "error", "held"):
            self.breaker.record_failure(now=time.monotonic())
        elif outcome in ("review", "plan"):
            self.breaker.record_success()
        elif self.breaker.state is BreakerState.HALF_OPEN:
            self.breaker.state = BreakerState.OPEN
            self.breaker.opened_at = time.monotonic()
        return None


def defer_remaining(rec: dict, items: list[tuple[Path, dict]], start_idx: int) -> None:
    """Record unstarted task IDs in `rec['deferred']` without charging failures."""
    deferred = rec.setdefault("deferred", [])
    for _space, task in items[start_idx:]:
        if task["id"] not in deferred:
            deferred.append(task["id"])


def record_outcome(rec, dirty, where, space, task, result, stop, agent, now_fn, held_marker_fn, claim_backoff_mod):
    """Apply post-task bookkeeping (held marker, outcomes, backoff clear)."""
    if result.get("escaped"):
        dirty.add(space)
        marker = held_marker_fn(space)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{now_fn()} {rec['run']} task {task['id']}: {result['why']}\n")
    rec["tasks"].append(result)
    where[task["id"]] = str(space)
    outcome = result.get("outcome")
    if outcome == "plan":
        rec["plan_only"].append(task["id"])
    elif outcome == "refused":
        rec["refused"].append(task["id"])
    if outcome in ("review", "failed") and not stop:
        claim_backoff_mod.clear(agent)


def handle_stop(rec: dict, agent: str, result: dict, stop, claim_backoff_mod) -> None:
    """Record usage-limit vs login-failure stop reason and update claim_backoff (OPS-13)."""
    if stop == "login":
        why = str(result.get("why") or "login failure")
        rec["stopped"] = why if why.startswith("login failure") else f"login failure: {why}"
        claim_backoff_mod.record_failure(agent, rec["stopped"])
    else:
        rec["stopped"] = "usage limit"
        claim_backoff_mod.record_failure(agent, str(result.get("why") or "usage limit"))


def _lanes_config_path(spaces: list[Path]) -> Path | None:
    import yaml

    install = _find_root_file(spaces, "install.yaml")
    if install is not None:
        try:
            doc = yaml.safe_load(install.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            doc = None
        roles = doc.get("roles") if isinstance(doc, dict) else None
        firm = roles.get("firm") if isinstance(roles, dict) else None
        if isinstance(firm, str) and firm.strip():
            cand = install.parent / firm.strip() / ".datacore" / "config" / "agent_lanes.yaml"
            if cand.is_file():
                return cand
    return _find_root_file(spaces, ".datacore/config/agent_lanes.yaml")


def _load_lanes(spaces: list[Path]) -> dict[str, set[str]]:
    import yaml

    cfg = _lanes_config_path(spaces)
    if cfg is None:
        return {}
    try:
        doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    lanes = doc.get("lanes") if isinstance(doc, dict) else None
    if not isinstance(lanes, dict):
        return {}
    out: dict[str, set[str]] = {}
    for name, spec in lanes.items():
        if isinstance(spec, dict) and isinstance(spec.get("tags"), list):
            out[str(name).strip().lower()] = {str(t).strip().lower() for t in spec["tags"] if str(t).strip()}
    return out


def _canonical_agent(agent: str) -> str:
    raw = str(agent or "").strip().lower()
    try:
        import actor_identity
        canon = actor_identity.principal_of(raw)[0]
        return str(canon).strip().lower() if canon else raw
    except Exception:  # noqa: BLE001 -- fallback to raw actor
        return raw


def _lane_owner_for(task_tags: set[str], agent: str, lanes: dict[str, set[str]]) -> str | None:
    me = _canonical_agent(agent)
    own_tags = lanes.get(agent.lower(), set()) | lanes.get(me, set())
    if task_tags & own_tags:
        return None
    for other, other_tags in lanes.items():
        if other not in (agent.lower(), me) and (task_tags & other_tags):
            return other
    return None


def filter_by_lanes(
    picked: list[tuple[Path, dict]],
    agent: str,
    writer: str,
    tags_of_fn,
    rec: dict,
    where: dict[str, str],
) -> list[tuple[Path, dict]]:
    """Refuse and hand off tasks whose tags belong to another agent's lane (AGT-2)."""
    if not picked:
        return picked
    lanes = _load_lanes([s for s, _ in picked])
    if not lanes:
        return picked
    kept: list[tuple[Path, dict]] = []
    for space, task in picked:
        task_tags = {str(t).strip().lower() for t in tags_of_fn(task) if str(t).strip().lower() != "ai"}
        target = _lane_owner_for(task_tags, agent, lanes)
        if target is None:
            kept.append((space, task))
            continue
        L.Ledger(space, writer).set(task["id"], assignee=target)
        rec["tasks"].append({
            "task": task["id"],
            "space": str(space),
            "title": task["title"],
            "outcome": "refused",
            "why": f"out of lane: handed off to {target}",
        })
        rec["refused"].append(task["id"])
        where[task["id"]] = str(space)
    return kept


_IGNORED_WORKSPACE_DIRS = {".git", ".datacore", "ledger", "log", "__pycache__", "node_modules"}


def snapshot_workspace(space: Path) -> dict[str, tuple[int, int]]:
    """Record (mtime_ns, size) for workspace deliverable files before task execution."""
    root = Path(space)
    snap: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_WORKSPACE_DIRS]
        base = Path(dirpath)
        for name in filenames:
            p = base / name
            rel = p.relative_to(root).as_posix()
            if rel == "org/nightshift.org":
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            snap[rel] = (st.st_mtime_ns, st.st_size)
    return snap


def _unignored_paths(space: Path, rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []
    chk = L.git(space, "check-ignore", "--", *rel_paths, check=False)
    ignored = {ln.strip() for ln in chk.stdout.splitlines() if ln.strip()} if chk.returncode == 0 else set()
    return [p for p in rel_paths if p not in ignored]


def _surface_rel(space: Path, task: dict, prop_fn) -> str:
    raw = str(prop_fn(task, "surface") or "").strip().lstrip("./")
    if not raw:
        return ""
    space_name = Path(space).name + "/"
    rel = raw.removeprefix(space_name) if raw.startswith(space_name) else raw
    root = Path(space).resolve()
    cand = (root / rel).resolve()
    return cand.relative_to(root).as_posix() if cand.is_relative_to(root) and cand != root else ""


def _commit_artifacts(space: Path, tid: str, rel_paths: list[str]) -> str:
    if not rel_paths or not L.is_work_tree(space):
        return ""
    paths = _unignored_paths(space, rel_paths)
    if not paths:
        return ""
    add = L.git(space, "add", "--", *paths, check=False)
    if add.returncode != 0:
        return ""
    commit = L.git(space, "commit", "-q", "-m", f"result: {tid}", "--", *paths, check=False)
    if commit.returncode != 0:
        return ""
    return L.git(space, "rev-parse", "HEAD", check=False).stdout.strip()


@contextmanager
def runner_actor(agent: str):
    """Bind DATACORE_ACTOR to the runner's own actor outside nested untrusted agent runs."""
    if os.environ.get("NIGHTSHIFT_RUN") or os.environ.get("DATACORE_POLICY_PRINCIPAL"):
        yield
        return
    prev = os.environ.get("DATACORE_ACTOR")
    os.environ["DATACORE_ACTOR"] = agent
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("DATACORE_ACTOR", None)
        else:
            os.environ["DATACORE_ACTOR"] = prev


def _select_artifact_paths(space: Path, task: dict, before: dict[str, tuple[int, int]], prop_fn) -> list[str]:
    after = snapshot_workspace(space)
    changed = sorted(k for k, v in after.items() if before.get(k) != v)
    surface = _surface_rel(space, task, prop_fn)
    if not surface:
        return changed
    prefix = surface.rstrip("/") + "/"
    in_surface = [p for p in changed if p == surface or p.startswith(prefix)]
    if in_surface:
        return in_surface
    return [surface] if (Path(space) / surface).is_file() else changed


def record_and_commit_artifacts(space: Path, task: dict, before: dict[str, tuple[int, int]], out: dict, prop_fn) -> None:
    """Link verified check/files into run evidence and commit delivered workspace artifacts (AGT-12, AGT-13)."""
    if task.get("check"):
        out["check"] = task["check"]
    changed = _select_artifact_paths(space, task, before, prop_fn)
    if not changed:
        return
    out["files"] = changed
    out["result"] = changed[0]
    sha = _commit_artifacts(space, task["id"], changed)
    if sha:
        out["artifact_commit"] = sha
