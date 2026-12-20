"""The one check of job health, and one repair per failing job (the spec is SPEC.md).

Each job on this machine has its artifacts checked against their contracts. One verdict per job per
run goes to the space's log. A failing job gets one repair task under the key repair:<job>, filed
through the task ledger's one door; a passing job's open repair is closed.

    jobcheck.py run --machine M [--space DIR] [--manifest PATH] [--dry]
    jobcheck.py check --job NAME --machine M --contract SHA [--task ID]

`run` exits 1 when any job fails, else 0. `check` is a repair's done-check: 0 only when the job's
contract is unchanged and the job passes, or a pull request for the task is open.
"""
import argparse
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("DATACORE_ROOT") or Path.home() / "Data")
LIB = Path(__file__).resolve().parent  # the code's own checkout: a runner checkout runs its own job list
import taskledger as L  # noqa: E402

SELF = Path(__file__).resolve()
OPEN = ("TODO", "NEXT", "WAITING", "REVIEW")
JUDGE_FILES = (
    "jobs/manifest.yaml",
    "jobs/manifest.local.yaml",
    "jobs/manifest.py",
    "jobs/fix_check.py",
    "lib/job_verify.py",
    "lib/jobcheck.py",
    "lib/taskrun.py",
)
CRASH_MARKERS = ("Traceback (most recent call last)", "command not found", "No such file or directory",
                 "Permission denied", "fatal:", "Killed", "Segmentation fault", "ModuleNotFoundError",
                 "SyntaxError:")
SLEEP = time.sleep  # the pause before an empty file is read once more (tests replace it)
RETRY_S = 3.0


# ---- the job list ---------------------------------------------------------------------------

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*$")  # job and machine names go into a shell command line


def _named(v):
    return isinstance(v, str) and bool(NAME.match(v))


def _read(path, ignored, *, required=False):
    """The list of jobs in one file; an unreadable or missing required file is reported, never raised."""
    import yaml
    if not path or not Path(path).exists():
        if required and path:
            ignored.append(f"ignored: the job list {path} (missing)")
        return []
    try:
        doc = yaml.safe_load(Path(path).read_text())
    except (OSError, ValueError, yaml.YAMLError) as exc:
        ignored.append(f"ignored: the job list {path} ({type(exc).__name__})")
        return []
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, list):
        ignored.append(f"ignored: the job list {path} (no list of jobs)")
        return []
    return jobs


def _has_name(entry):
    return isinstance(entry, dict) and _named(entry.get("name"))


def _overlay_entry(entry, by_name):
    if _has_name(entry) and entry["name"] in by_name:
        return by_name.pop(entry["name"])
    return entry


def _merge_job_lists(base, mine):
    good = [j for j in mine if _has_name(j)]
    by_name = {j["name"]: j for j in good}
    merged = [_overlay_entry(j, by_name) for j in base]
    merged.extend(j for j in good if j["name"] in by_name)
    merged.extend(j for j in mine if not _has_name(j))
    return merged


def _valid_artifacts(artifacts):
    return isinstance(artifacts, list) and bool(artifacts) and all(isinstance(a, dict) for a in artifacts)


def _job_error(entry):
    if not isinstance(entry, dict):
        return "not a mapping"
    if not _named(entry.get("name")):
        return "no usable name"
    if not _named(entry.get("machine")):
        return "no usable machine"
    if not _valid_artifacts(entry.get("artifacts")):
        return "no artifacts"
    return None


def load(tracked, local=None):
    """(jobs, ignored): the tracked list with the local list laid over it. A local job replaces the
    tracked job of the same name in place; local-only jobs follow. A malformed entry is skipped and
    reported in `ignored`."""
    ignored = []
    base, mine = _read(tracked, ignored, required=True), _read(local, ignored, required=False)
    jobs = []
    for i, j in enumerate(_merge_job_lists(base, mine)):
        why = _job_error(j)
        if why:
            label = j["name"] if _has_name(j) else f"#{i}"
            ignored.append(f"ignored: job {label} in the job list ({why})")
        else:
            jobs.append(j)
    return jobs, ignored


MARKER = Path(".datacore") / "jobcheck-phase"  # a space whose marker says `jobcheck` runs this check


def off_here():
    """This machine's own off switch, written when its daily comparison finds an unexplained difference."""
    return Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state") / "jobcheck-off"


def switched(space):
    """True when `space`'s marker says the one check runs here and this machine is not switched back.
    The one place the switch is read."""
    try:
        return (Path(space) / MARKER).read_text().strip() == "jobcheck" and not off_here().exists()
    except (OSError, TypeError):
        return False


def load_list(path):
    """The job list named by `path` (tracked or local): the tracked list with any sibling local list laid over."""
    p = Path(path)
    if p.name == "manifest.local.yaml":
        if not p.exists():
            return [], [f"ignored: the job list {p} (missing)"]
        tracked = p.with_name("manifest.yaml")
        return load(tracked if tracked.exists() else None, p)
    return load(p, p.with_name("manifest.local.yaml"))


def home_space(root, system):
    """Where verdicts and repairs go: the system space when it runs the task ledger, else the first space
    under `root` that does (the pods have no system role); None when there is none."""
    def ok(c):
        return (c / ".git").exists() and L.switched(c)
    if system and ok(Path(root) / system):
        return Path(root) / system
    return next((c for c in sorted(Path(root).glob("[0-9]*-*")) if ok(c)), None)


def contract(job):
    """The hash of a job's entry: a repair's check refuses a contract that changed."""
    return hashlib.sha256(json.dumps(job, sort_keys=True, default=str).encode()).hexdigest()


# ---- the one check ----------------------------------------------------------------------------

def expand(path, now):
    today = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    p = os.path.expanduser(path.replace("{today}", today))
    matches = glob.glob(p) if "*" in p else []
    return max(matches, key=os.path.getmtime) if matches else p


def behind(repo):
    """Commits the repository lacks from its upstream; 0 when it has none or is not a repository."""
    try:
        r = subprocess.run(["git", "-C", os.path.expanduser(repo), "rev-list", "--count", "HEAD..@{u}"],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip()) if r.returncode == 0 else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def read_text(path):
    """(text, error). An empty file is read once more after a pause: its producer may be rewriting it."""
    try:
        raw = Path(path).read_bytes()
        if not raw.strip():
            SLEEP(RETRY_S)
            raw = Path(path).read_bytes()
    except (OSError, ValueError) as exc:
        return None, f"cannot read file ({exc})"
    return raw.decode("utf-8", errors="replace"), None


def window_start(now, every, after):
    """Start of the local-time window `now` falls in, or None before this period's window opened."""
    t = datetime.datetime.fromtimestamp(now)
    h, m = (int(x) for x in (after or "00:00").split(":"))
    start = t.replace(hour=h, minute=m, second=0, microsecond=0)
    if every == "week":
        start -= datetime.timedelta(days=t.weekday())
    elif every == "month":
        start = start.replace(day=1)
    return start.timestamp() if now >= start.timestamp() else None


def session_error(where, mtime, since, job, now, join):
    """A visitor's duty: was it written in this session (or, for a gated duty, in this window)?"""
    if not isinstance(join, dict):
        return f"{where}: since={since} is unprovable -- no join record"
    if job.get("every"):
        start = window_start(now, job["every"], job.get("after"))
        joined = join.get("joined_at")
        if start is None or not isinstance(joined, (int, float)) or joined < start:
            return None  # not present since the window opened: not judged yet
        return (f"{where}: not written since its window opened (every {job['every']}) although this "
                f"machine has been present since") if mtime < start else None
    key = "joined_at" if since == "join" else "arrived_at"
    mark = join.get(key)
    if not isinstance(mark, (int, float)):
        return f"{where}: since={since} is unprovable -- the join record has no {key}"
    return f"{where}: not written since the last {since}" if mtime < mark else None


def _check_min_bytes(where, arg, size):
    if not isinstance(arg, int) or isinstance(arg, bool) or arg < 0:
        return f"{where}: min_bytes needs a non-negative whole number, not {arg!r}"
    return f"{where}: {size} bytes is below the floor of {arg}" if size < arg else None


def _check_no_crash(where, text, lines):
    if not text.strip():
        return f"{where}: empty file"
    if re.search(r"result:\s*ok\b", lines[-1], re.I):
        return None
    tail = "\n".join(lines[-40:]).lower()
    hit = next((m for m in CRASH_MARKERS if m.lower() in tail), None)
    return f"{where}: the run left {hit!r} in its output" if hit else None


def _check_json_has_keys(where, arg, text):
    if not isinstance(arg, list):
        return f"{where}: json_has_keys needs a list of keys, not {arg!r}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return f"{where}: invalid JSON ({exc})"
    if not isinstance(data, dict):
        return f"{where}: JSON root is not an object"
    missing = [k for k in arg if k not in data]
    return f"{where}: missing JSON keys: {missing}" if missing else None


def _check_regex(where, check, arg, text, lines):
    last = next((x.strip() for x in reversed(lines) if x.strip()), "")
    try:
        hit = re.search(str(arg), text, re.MULTILINE) if check == "regex" else re.search(str(arg), last)
    except re.error as exc:
        return f"{where}: invalid pattern {arg!r} ({exc})"
    said = f"last line: {last[:160]!r}" if last else "file is empty"
    return None if hit else f"{where}: {check} {arg!r} did not match -- {said}"


def type_error(where, check, arg, path, size):
    """The artifact's type check; None when it holds."""
    if check == "exists":
        return None
    if check == "nonempty":
        return f"{where}: empty file" if size == 0 else None
    if check == "min_bytes":
        return _check_min_bytes(where, arg, size)
    text, err = read_text(path)
    if err:
        return f"{where}: {err}"
    lines = text.splitlines()
    if check == "no_crash":
        return _check_no_crash(where, text, lines)
    if check == "json_has_keys":
        return _check_json_has_keys(where, arg, text)
    if check in ("regex", "last_line_regex"):
        return _check_regex(where, check, arg, text, lines)
    return f"{where}: unknown check {check!r}"


def _is_checkable_mode(mode, check):
    import stat
    return stat.S_ISREG(mode) or (stat.S_ISDIR(mode) and check == "exists")


def _age_error(where, mtime, max_age_hours, now):
    if max_age_hours is None:
        return None
    age = now - mtime  # wall age: a visitor checks itself after its join has run its duties
    if age > float(max_age_hours) * 3600:
        return f"{where}: stale (age {age / 3600:.2f}h exceeds {max_age_hours}h)"
    return None


def check_artifact(a, job, now, join):
    if not isinstance(a.get("path"), str):
        return ["an artifact without a path"]
    where = expand(a["path"], now)
    try:
        st = os.stat(where)
    except (OSError, ValueError) as exc:
        return [f"{where}: does not exist ({exc})"]
    check = a.get("check", "exists")
    if not _is_checkable_mode(st.st_mode, check):
        return [f"{where}: not a regular file"]  # a pipe or a device would block the read
    candidates = [
        _age_error(where, st.st_mtime, a.get("max_age_hours"), now),
        session_error(where, st.st_mtime, a["since"], job, now, join) if a.get("since") else None,
        type_error(where, check, a.get("arg"), where, st.st_size),
    ]
    return [err for err in candidates if err]


def check_job(job, now=None, join=None):
    """Every failure of one job's contract; [] when it holds. Never raises."""
    now = time.time() if now is None else now
    try:
        late = [f"{r}: repository is {n} commit(s) behind its upstream; content not checked"
                for r in job.get("require_synced_repos") or [] for n in [behind(r)] if n]
        if late:
            return late
        return [e for a in job["artifacts"] for e in check_artifact(a, job, now, join)]
    except Exception as exc:  # noqa: BLE001 -- one broken job never stops the run
        return [f"checking job {job.get('name')!r} failed: {type(exc).__name__}: {exc}"]


# ---- verdicts and repairs -----------------------------------------------------------------

def assignee(job, roster):
    """(who, is_person): another agent than the machine's own; a person on a person's machine, or for a job the
    list gives to a person (`repair: host`, `delegate: false`); (None, False) when nobody."""
    person = roster.person_on(job["machine"])
    if job.get("repair") == "host" or job.get("delegate") is False:
        return person or roster.owner(), True
    if person:
        return person, True
    agent = roster.repairer(job["machine"])          # never the agent whose job failed (owner, 16 December 2026)
    return (agent, False) if agent else (None, False)


def _resolve_machine(machine):
    """Resolve an actor or renamed host alias to its canonical manifest machine (OPS-17)."""
    from jobs.manifest import actor_to_machine, roster_path
    local_roster = ROOT / ".datacore" / "registry" / "infrastructure.yaml"
    path = local_roster if local_roster.exists() else roster_path()
    return actor_to_machine(machine, path) or machine


def _first_seen_path():
    state_dir = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")
    return state_dir / "jobcheck-first-seen.json"


def _load_first_seen(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_first_seen(path, all_seen, scope_key, seen):
    pruned = {k: v for k, v in all_seen.items()
              if isinstance(v, dict) and Path(k.split("::", 1)[0]).exists()}
    pruned[scope_key] = seen
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(pruned, indent=1, sort_keys=True))
            os.replace(tmp, path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
    except OSError:
        pass


def _safe_float(val, default=0.0):
    if isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _job_window_h(job):
    hours = [_safe_float(a.get("max_age_hours") or 0.0) for a in job.get("artifacts") or []]
    return max(hours, default=0.0) or 26.0


def _first_seen_pending(mine, space, machine, now, dry):
    """OPS-15: jobs newly added after first observation wait one freshness window before judging."""
    if dry or not mine:
        return {}
    path = _first_seen_path()
    all_seen = _load_first_seen(path)
    scope_key = f"{Path(space).resolve()}::{machine}"
    existing = all_seen.get(scope_key)
    seeding = not isinstance(existing, dict)
    seen = {} if seeding else dict(existing)
    changed = seeding
    for j in mine:
        if j["name"] not in seen:
            seen[j["name"]] = None if seeding else float(now)
            changed = True
    if changed:
        _save_first_seen(path, all_seen, scope_key, seen)
    return _collect_pending(mine, seen, now)


def _collect_pending(mine, seen, now):
    pending = {}
    for j in mine:
        seen_at = seen.get(j["name"])
        if seen_at is None:
            continue
        ts = _safe_float(seen_at, default=-1.0)
        if ts < 0.0:
            continue
        window = _job_window_h(j)
        age_h = (float(now) - ts) / 3600.0
        if age_h < window:
            pending[j["name"]] = (age_h, window)
    return pending


def _capture_repair_to_inbox(space, tid, name, machine):
    """P0-4: record repair filings in inbox.org (single capture point), never next_actions.org."""
    inbox = Path(space) / "org" / "inbox.org"
    if not inbox.exists():
        return
    try:
        with inbox.open("r+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                if f":ID: {tid}" in fh.read():
                    return
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime("[%Y-%m-%d %a %H:%M]")
                entry = (
                    f"\n* TODO Repair {name}: failing on {machine}\n"
                    f":PROPERTIES:\n:ID: {tid}\n:CREATED: {stamp}\n:JOB: {name}\n:MACHINE: {machine}\n:END:\n"
                )
                fh.seek(0, os.SEEK_END)
                fh.write(entry)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _file_repair(j, machine, failures, keyed, led, writer, who, person, space, manifest, notes):
    """File or reopen the single repair task for a failing job and record it in inbox.org."""
    name = j["name"]
    again = max(keyed, key=lambda t: t.get("created") or "", default=None)
    if person:
        why = ("the job list gives it to a person"
               if j.get("repair") == "host" or j.get("delegate") is False
               else "it runs on your machine")
        notes.append(f"yours: repair of {name} on {machine} ({why})")
    sha = contract(j)
    body = "\n".join([f"Job {name} fails its check on {machine}:", *[f"- {f}" for f in failures[:6]],
                      f"Producer: {j.get('cmd', '')}", f"Schedule: {j.get('schedule', '')}", "",
                      "Done means the job passes its check with its contract unchanged. A code fix is "
                      "a pull request; nobody but the owner merges."])
    title, tags = f"Repair {name}: failing on {machine}", [] if person else ["AI"]
    if again:
        tid = again["id"]
        led.set(tid, reopen=True, state="TODO", title=title, tags=tags, assignee=who, machine=machine,
                contract=sha, body=body, failures=None, attempt=None, waiting_for=None, resolution=None)
    else:
        tid, _ = led.ensure(title, key=f"repair:{name}", state="TODO", tags=tags, assignee=who, job=name,
                            machine=machine, contract=sha, body=body, requested_by=writer, route="dev")
    q = shlex.quote
    led.set(tid, check=f"python3 {q(str(SELF))} check --job {q(name)} --machine {q(machine)} --contract {sha} "
                       f"--task {q(tid)} --manifest {q(str(manifest or LIB / 'jobs' / 'manifest.yaml'))}")
    _capture_repair_to_inbox(space, tid, name, machine)


def _artifact_sig(job, now):
    parts = []
    for a in job.get("artifacts") or []:
        where = expand(str(a.get("path") or ""), now)
        try:
            st = os.stat(where)
            parts.append(f"{where}:{st.st_size}:{int(st.st_mtime)}")
        except OSError:
            parts.append(f"{where}:missing")
    return "|".join(parts)


def _clear_job_alerts(name, now, dry):
    if dry:
        return
    import job_alerts
    job_alerts.record_and_should_alert(None, name, failed=False, now=now)
    job_alerts.observe_withheld(None, name, failed=False, withheld=False, now=now)


def ack_alerts(items, now=None):
    """Mark relayed alerts as delivered ONLY after external delivery succeeded (MSG-3 / MSG-13)."""
    import job_alerts
    ts = time.time() if now is None else now
    count = 0
    for item in items or []:
        name = item.get("job") if isinstance(item, dict) else None
        if not name:
            continue
        if item.get("withheld"):
            job_alerts.mark_withheld_alerted(None, name, now=ts)
        else:
            job_alerts.mark_alert_sent(None, name, artifact_sig=item.get("sig", ""), now=ts)
        count += 1
    return count


def _emit_log_alert(notes, j, failures, reason, *, withheld=False, sig="", now=0.0, pending_alerts=None):
    import job_alerts
    if not withheld and not job_alerts.is_alert_due(None, j["name"], now=now):
        return
    if pending_alerts is not None:
        pending_alerts.append({"job": j["name"], "withheld": bool(withheld), "sig": sig})
    if notes is not None:
        notes.extend([f"job '{j['name']}' FAILED:", *(f"  - {f}" for f in failures),
                      f"alert: {reason}"])


def _queue_failure_alert(alert_items, j, failures, channel, *, reason="", sig="", withheld=False,
                         now=0.0, dry=False, notes=None, relay_log=False, pending_alerts=None):
    if dry:
        return
    if withheld:
        import job_alerts
        if not job_alerts.observe_withheld(None, j["name"], failed=True, withheld=True, now=now):
            return
    if channel == "log":
        if relay_log:
            _emit_log_alert(notes, j, failures,
                            reason or ("repair stalled" if withheld else "operator action required"),
                            withheld=withheld, sig=sig, now=now, pending_alerts=pending_alerts)
        return
    item = {"job": j["name"], "channel": channel, "failures": failures, "reason": reason, "sig": sig}
    if withheld:
        item["withheld"] = True
    alert_items.append(item)


def _close_passing_repairs(keyed, name, machine, led, dry):
    closed = 0
    for t in keyed:
        if t["state"] in OPEN:
            closed += 1
            if not dry:
                led.set(t["id"], state="DONE", resolution=f"job {name} passed its check on {machine}")
    return closed


def _reassign_resident_repair(j, keyed, machine, roster, led, dry):
    resident = roster.resident_agent(machine)
    for t in keyed:
        if t["state"] in OPEN and resident and t.get("assignee") == resident:
            who, _ = assignee(j, roster)
            if who and who != resident and not dry:
                led.set(t["id"], assignee=who)


def _handle_existing_repair(j, failures, keyed, machine, roster, led, dry, channel, now, alert_items,
                            notes=None, relay_log=False, pending_alerts=None):
    _reassign_resident_repair(j, keyed, machine, roster, led, dry)
    _, person = assignee(j, roster)
    if person:
        _queue_failure_alert(alert_items, j, failures, channel, sig=_artifact_sig(j, now),
                             now=now, dry=dry, notes=notes, relay_log=relay_log,
                             pending_alerts=pending_alerts)
        return
    waiting = next((t for t in keyed if t.get("state") == "WAITING"), None)
    if waiting is not None:
        reason = waiting.get("waiting_for") or "repair stalled"
        _queue_failure_alert(alert_items, j, failures, channel, reason=reason,
                             sig=_artifact_sig(j, now), withheld=True, now=now,
                             dry=dry, notes=notes, relay_log=relay_log,
                             pending_alerts=pending_alerts)
    elif not dry:
        import job_alerts
        job_alerts.observe_withheld(None, j["name"], failed=True, withheld=False, now=now)


def _handle_failing_job(j, failures, keyed, machine, roster, led, writer, space, manifest, notes,
                        dry, channel, now, alert_items, relay_log=False, pending_alerts=None):
    name = j["name"]
    if dry:
        notes.extend([f"job '{name}' FAILED:", *(f"  - {f}" for f in failures)])
    if any(t["state"] != "DONE" for t in keyed):
        _handle_existing_repair(j, failures, keyed, machine, roster, led, dry, channel, now,
                                alert_items, notes=notes, relay_log=relay_log,
                                pending_alerts=pending_alerts)
        return 0
    who, person = assignee(j, roster)
    if not who:
        notes.append(f"nobody to repair {name} on {machine}: reported, nothing filed")
        _queue_failure_alert(alert_items, j, failures, channel,
                             reason=f"no repairer for {name} on {machine}", sig=_artifact_sig(j, now),
                             now=now, dry=dry, notes=notes, relay_log=relay_log,
                             pending_alerts=pending_alerts)
        return 0
    if not dry:
        _file_repair(j, machine, failures, keyed, led, writer, who, person, space, manifest, notes)
    if person:
        _queue_failure_alert(alert_items, j, failures, channel, sig=_artifact_sig(j, now),
                             now=now, dry=dry, notes=notes, relay_log=relay_log,
                             pending_alerts=pending_alerts)
    return 1


def _dispatch_run_alerts(machine, alert_items, now, dry, send_fn=None):
    if dry or not alert_items:
        return []
    import job_alerts
    return job_alerts.dispatch_machine_alerts(machine, alert_items, now=now, send_fn=send_fn)


def _process_job(j, *, pending, state, machine, roster, led, log, writer, space, manifest,
                 notes, dry, alert, now, join, alert_items, pending_alerts):
    name = j["name"]
    if name in pending:
        age_h, window = pending[name]
        notes.append(f"not yet due: {name} first seen {age_h:.1f}h ago (window {window:g}h)")
        return 0, 0, 0
    failures = check_job(j, now, join)
    keyed = [t for t in state.values() if t.get("key") == f"repair:{name}"]
    if not dry:
        log.write("metric.attest", {"metric": "job.verify", "job": name, "ok": not failures, "failures": failures})
    if not failures:
        closed = _close_passing_repairs(keyed, name, machine, led, dry)
        _clear_job_alerts(name, now, dry)
        return 0, 0, closed
    channel = alert or j.get("on_fail") or "log"
    filed = _handle_failing_job(j, failures, keyed, machine, roster, led, writer, space,
                                manifest, notes, dry, channel, now, alert_items,
                                relay_log=(alert == "log"), pending_alerts=pending_alerts)
    return 1, filed, 0


def run(jobs, machine, space, roster, now=None, join=None, dry=False, writer=None, manifest=None,
        alert=None, send_fn=None):
    """Check every job on `machine`, record verdicts, file or close repairs, and dispatch alerts."""
    now = time.time() if now is None else now
    machine = _resolve_machine(machine)
    writer = writer or f"jobcheck@{machine}"
    led, log = L.Ledger(space, writer), L.Log(space, writer)
    state = L.state_of(space)[0]
    mine = [j for j in jobs if j["machine"] == machine]
    pending = _first_seen_pending(mine, space, machine, now, dry)
    failing = filed = closed = 0
    notes, alert_items, pending_alerts = [], [], []
    for j in mine:
        df, dl, dc = _process_job(j, pending=pending, state=state, machine=machine, roster=roster,
                                  led=led, log=log, writer=writer, space=space, manifest=manifest,
                                  notes=notes, dry=dry, alert=alert, now=now, join=join,
                                  alert_items=alert_items, pending_alerts=pending_alerts)
        failing, filed, closed = failing + df, filed + dl, closed + dc
    sent = _dispatch_run_alerts(machine, alert_items, now, dry, send_fn=send_fn)
    return {"jobs": len(mine), "failing": failing, "filed": filed, "closed": closed, "alerts": sent,
            "pending_alerts": pending_alerts,
            "lines": [f"OK {len(mine)} jobs {failing} failing {filed} filed {closed} closed", *notes]}


def check_repair(jobs, name, machine, sha, now=None, join=None, pr_open=None):
    """A repair's done-check: 0 when the contract is unchanged and the job passes (or its pull request
    is open, waiting for the owner); 1 otherwise."""
    machine = _resolve_machine(machine)
    job = next((j for j in jobs if j["name"] == name and j["machine"] == machine), None)
    if job is None:
        print(f"job {name} on {machine} is not in the job list")
        return 1
    if contract(job) != sha:
        print(f"the contract of {name} changed since the repair was filed: that is not a fix")
        return 1
    failures = check_job(job, now, join)
    if not failures:
        return 0
    if pr_open and pr_open():
        print(f"{name} still fails, and the repair's pull request is open: waiting for the owner's merge")
        return 0
    print("\n".join(failures))
    return 1


# ---- the live installation ----------------------------------------------------------------

class LiveRoster:
    def __init__(self):
        import roster
        self.r = roster

    def person_on(self, m):
        return self.r.person_on(m)

    def resident_agent(self, m):
        return self.r.resident_agent(m)

    def repairer(self, m):
        return self.r.repairer(m)

    def owner(self):
        return self.r.owner()


def join_record():
    path = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state") / "join.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def default_manifest_path(root=None):
    """INS-5: default job list path belongs to the install (untracked manifest.local.yaml on fresh installs)."""
    from jobs.manifest import lists_roster_machines
    base = Path(root) if root is not None else ROOT
    local = base / ".datacore" / "lib" / "jobs" / "manifest.local.yaml"
    tracked = base / ".datacore" / "lib" / "jobs" / "manifest.yaml"
    if local.exists():
        return local
    if tracked.exists() and lists_roster_machines(tracked):
        return tracked
    return local


def _load_default_jobs():
    """INS-3 / INS-5: load local manifest; include tracked fleet manifest only when roster matches it."""
    from jobs.manifest import lists_roster_machines
    local = ROOT / ".datacore" / "lib" / "jobs" / "manifest.local.yaml"
    tracked = ROOT / ".datacore" / "lib" / "jobs" / "manifest.yaml"
    if local.exists():
        base = tracked if tracked.exists() and lists_roster_machines(tracked) else None
        return local, *load(base, local)
    if tracked.exists():
        return (tracked, *load(tracked, local)) if lists_roster_machines(tracked) else (None, [], [])
    beside = LIB / "jobs" / "manifest.yaml"
    beside_local = beside.with_name("manifest.local.yaml")
    if beside.exists() and lists_roster_machines(beside):
        return beside, *load(beside, beside_local)
    if beside_local.exists():
        return beside_local, *load(None, beside_local)
    return None, [], []


def _pr_touches_judge(files):
    paths = [f.get("path", "") if isinstance(f, dict) else str(f) for f in (files or [])]
    return any(any(p.endswith(j) for j in JUDGE_FILES) for p in paths)


def _pr_files(num):
    try:
        v = subprocess.run(["gh", "pr", "view", str(num), "--json", "files"],
                           capture_output=True, text=True, timeout=60, cwd=LIB)
    except (OSError, subprocess.SubprocessError):
        return None
    if v.returncode != 0:
        return None
    try:
        files = (json.loads(v.stdout or "{}") or {}).get("files")
    except ValueError:
        return None
    return files if isinstance(files, list) and len(files) > 0 else None


def _pr_open_for_task(task_id):
    """AGT-6: True only if an open PR naming `task_id` exists, has changed files, and never edits a judge file."""
    try:
        r = subprocess.run(["gh", "pr", "list", "--state", "open", "--search", str(task_id),
                            "--json", "number"], capture_output=True, text=True, timeout=60, cwd=LIB)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    try:
        prs = json.loads(r.stdout or "[]")
    except ValueError:
        return False
    for pr in prs if isinstance(prs, list) else []:
        files = _pr_files(pr.get("number")) if pr.get("number") is not None else None
        if files is not None and not _pr_touches_judge(files):
            return True
    return False


def _build_parser():
    ap = argparse.ArgumentParser(prog="jobcheck.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "check"):
        p = sub.add_parser(name)
        p.add_argument("--machine", required=True)
        p.add_argument("--manifest", default=None)
    sub.choices["run"].add_argument("--space")
    sub.choices["run"].add_argument("--dry", action="store_true")
    sub.choices["run"].add_argument("--alert", choices=("log", "telegram", "command"), default=None)
    sub.choices["run"].add_argument("--pending-alerts", default=None)
    for flag in ("--job", "--contract"):
        sub.choices["check"].add_argument(flag, required=True)
    sub.choices["check"].add_argument("--task")
    ack = sub.add_parser("ack-alerts")
    ack.add_argument("path")
    return ap


build_parser = _build_parser


def _resolve_manifest(manifest_arg):
    if manifest_arg:
        manifest = Path(manifest_arg)
        return manifest, *load_list(manifest)
    return _load_default_jobs()


def _ack_alerts_file(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    ack_alerts(payload.get("alerts") or [], now=payload.get("now"))
    return 0


def _write_pending_alerts(path, now, pending_alerts, dry):
    if path and not dry:
        Path(path).write_text(json.dumps({"now": now, "alerts": pending_alerts}), encoding="utf-8")


def _run_cli_check(a, jobs, ignored):
    if any(line.startswith("ignored: the job list") for line in ignored):
        print("\n".join(ignored), file=sys.stderr)
        return 1
    return check_repair(jobs, a.job, a.machine, a.contract, join=join_record(),
                        pr_open=(lambda: _pr_open_for_task(a.task)) if a.task else None)


def _has_unread_error(ignored):
    return any(line.startswith(("ignored: the job list", "no space under")) for line in ignored)


def _run_cli_run(a, manifest, jobs, ignored):
    roster = LiveRoster()
    import spaces
    space = Path(a.space) if a.space else home_space(ROOT, spaces.space_for("system", ROOT, "0-personal"))
    if space is None:
        ignored.append(f"no space under {ROOT} runs the task ledger: verdicts and repairs not recorded")
    now, is_dry = time.time(), (a.dry or space is None)
    out = run(jobs, a.machine, space or ROOT, roster, now=now, join=join_record(), dry=is_dry,
              manifest=manifest, alert=a.alert)
    _write_pending_alerts(a.pending_alerts, now, out["pending_alerts"], is_dry)
    print("\n".join([out["lines"][0], *ignored, *out["lines"][1:]]))
    return 1 if out["failing"] or _has_unread_error(ignored) else 0  # a list nobody could read is a failure the wrapper relays


def main(argv=None):
    a = _build_parser().parse_args(argv)
    if a.cmd == "ack-alerts":
        return _ack_alerts_file(a.path)
    manifest, jobs, ignored = _resolve_manifest(a.manifest)
    if a.cmd == "check":
        return _run_cli_check(a, jobs, ignored)
    return _run_cli_run(a, manifest, jobs, ignored)


if __name__ == "__main__":
    sys.exit(main())
