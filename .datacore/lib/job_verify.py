#!/usr/bin/env python3
"""job_verify.py — unified job-manifest verifier.

Loads a job manifest (`jobs.manifest.load_manifest`), filters to the jobs
declared for one `--machine`, and runs every artifact's contract check
(`jobs.checks.run_check`) for each of those jobs. Per job, the verdict
(ok/failures) is recorded as a `metric.attest` entry in the space's
task-ledger log (`taskledger.Log`, unless `--no-emit`), failures are reported on stderr, and exactly one alert is
dispatched per failing job.

Alert routing: each job's own manifest-declared `on_fail` (`log` or
`telegram`) is the source of truth for which channel that job's alert
goes to. `--alert`, when passed, OVERRIDES `on_fail` for every job in
this run (e.g. `--alert log` silences telegram for a run even if some
jobs are declared `on_fail: telegram`). Left unset (the default), each
failing job uses its own `on_fail`.

Usage:
    python3 job_verify.py --machine {mac,box,nightshift}
        [--manifest PATH] [--alert {log,telegram}] [--no-emit] [--space DIR]
        [--doctor]

`--doctor` mode: instead of running artifact checks, runs the config-plane
audit (`config_plane.doctor`) for `--machine` and prints its markdown
`report.table` to stdout. Purely informational -- it always exits 0 (a
manifest that fails to load is the one exception: see below), and
`--alert`/`--no-emit`/`--space` are irrelevant in this mode (ignored; no
events are written, no alerts are dispatched). `config_plane.doctor`'s own
SECRETS RULE guarantees the table never carries variable values, only
names -- see `config_plane.py` for that property's enforcement.

A manifest that fails to load (`ManifestError`) exits 1 with a clean
stderr message naming the manifest as the problem, same as the
artifact-check path. Any OTHER failure inside `doctor()` -- an `OSError`
or `ConfigError` raised while reading the canonical or a legacy env file
(e.g. a path that turns out to be a directory, not a regular file) --
is reported as `doctor failed: <message>` instead, still a clean stderr
message and exit 1, never mislabeled as a manifest problem and never a
traceback.

`DATACORE_CANONICAL_ENV` (advanced, primarily for tests/diagnostics):
when set, overrides the canonical env path `--doctor` mode audits
against, in place of `config_plane.CANONICAL_PATH`. Reading it here is
fine -- the "never reads `os.environ`" rule binds `config_plane`'s pure
functions, not this CLI layer.

Stdout/stderr discipline: stdout carries only the
final `OK <n> jobs <m> artifacts` summary; every diagnostic (per-job
failure blocks, alert notes, clean error messages) goes to stderr.
Expected failures (a bad manifest, an unreadable manifest file) are caught
and reported as a clean message with exit code 1 -- never a traceback.

DATACORE_ROOT resolution: `$DATACORE_ROOT` env var, else `~/Data`. It sets
the default `--manifest` path (`<DATACORE_ROOT>/.datacore/lib/jobs/manifest.yaml`),
the default `--space` (verdicts are written to `<space>/log/<writer>/`, only in a
space on the task ledger), and the location of the Telegram alert helper
(`.datacore/modules/chief-of-staff/server/lib/winston_send.py`).

The log's writer is this host's declared actor at this machine
(`taskledger.writer_here`).

Per-job isolation: an unexpected exception while checking one job's
artifacts is captured as a failure for that job rather than propagating --
one broken job must never abort verification of the rest of the manifest.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config_plane import ConfigError, doctor  # noqa: E402
from jobs.checks import check_repo_sync, run_check  # noqa: E402
from jobs.manifest import Job, ManifestError, load_manifest  # noqa: E402

DATACORE_ROOT = Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data"))
WINSTON_SEND = (
    DATACORE_ROOT / ".datacore" / "modules" / "chief-of-staff" / "server" / "lib" / "winston_send.py"
)


#: Set when this run could not record its verdicts: the run still checks every
#: job and ends non-zero, so the checker's own job goes red and says why.
_ledger_stopped: list[str] = []


def _attest(log, job_name: str, ok: bool, failures: list):
    """Record one verdict in the task ledger's log; returns the log to keep using, or None.

    A log that cannot be written stops the WRITES and nothing else: the checks go on. On the
    chief of staff's machine every hourly run once died here on its first job (2026-11-07 to
    2026-11-21), so no job was checked for two weeks.
    """
    if log is None:
        return None
    try:
        log.write("metric.attest", {"metric": "job.verify", "job": job_name, "ok": ok, "failures": failures})
        return log
    except OSError as exc:
        _ledger_stopped.append(str(exc))
        print("job.verify: verdicts are NOT being recorded in the task ledger's log, and nothing more is "
              f"written this run: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}\n"
              "  Every job is still checked below.", file=sys.stderr)
        return None


def _default_actor() -> str:
    try:
        from actor_identity import this_actor
    except ImportError:
        import importlib.util as _ilu, pathlib as _pl
        _spec = _ilu.spec_from_file_location("actor_identity", _pl.Path(__file__).resolve().parent / "actor_identity.py")
        _m = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_m)
        this_actor = _m.this_actor
    return this_actor()


def _default_manifest_path() -> Path:
    """The manifest belongs to the INSTALLATION, not to the data root.

    `$DATACORE_ROOT` stays first, because a test pointing it at a scratch tree
    must not fall through to the real manifest, and on mac, winston and
    nightshift the install and the data root are the same `~/Data` -- so this
    changes nothing there.

    They are NOT the same on the satellites: hermes and plur-claw run from
    `~/.datacore/v2-runner` while their spaces live elsewhere, so the default
    named a file that does not exist and every unattended run died with
    "cannot read manifest". hermes's cron works around it with an explicit
    `--manifest`; plur-claw has no such cron, so nothing there was verified at
    all, and `v2_verify`'s job-contract check failed on both for the same
    reason. The manifest that ships beside this file is the one belonging to
    the code actually running.
    """
    # THE INSTALL'S OWN LIST COMES FIRST (INS-5). The tracked manifest is THIS
    # fleet's list -- 57 jobs on mac, box, nightshift, hermes and plur-claw --
    # and every `git pull` rewrites it, so an install that wants its own jobs
    # cannot keep them there. `manifest.local.yaml` (gitignored) is the
    # install's list; the tracked one is used only on a machine whose roster
    # declares a machine that list schedules, i.e. by the fleet it describes.
    # Loading the local list lays it over that tracked list for such a machine
    # (jobs.manifest.effective_doc), so returning it loses none of the tracked jobs.
    local =DATACORE_ROOT / ".datacore" / "lib" / "jobs" / LOCAL_MANIFEST
    if local.exists():
        return local
    # A data root that is an install decides alone: never fall through to the
    # code's own lists (a test's scratch root must not reach the real ones).
    from_root = DATACORE_ROOT / ".datacore" / "lib" / "jobs" / "manifest.yaml"
    if from_root.exists():
        return from_root if _fleet_member(from_root) else local
    # A runner checkout: loading the tracked list beside the code lays the
    # install's manifest.local.yaml over it, so the tracked path loses nothing.
    beside = Path(__file__).resolve().parent / "jobs" / "manifest.yaml"
    if beside.exists() and _fleet_member(beside):
        return beside
    beside_local = beside.with_name(LOCAL_MANIFEST)
    return beside_local if beside_local.exists() else local


LOCAL_MANIFEST = "manifest.local.yaml"


def _fleet_member(manifest: Path) -> bool:
    """Does this machine's roster declare a machine the tracked list schedules?"""
    from jobs.manifest import lists_roster_machines
    return lists_roster_machines(manifest)


def _alert_command() -> str:
    """The command an install routes `on_fail: command` alerts to, or "".

    `$DATACORE_ALERT_COMMAND`, else `command:` in ~/.datacore/alerts.yaml. It
    reads the alert text on stdin: `mail -s 'datacore' me@example.com`, a
    `curl` to a webhook, `ntfy publish ...` -- whatever this install uses.
    """
    cmd = os.environ.get("DATACORE_ALERT_COMMAND", "").strip()
    if cmd:
        return cmd
    try:
        import yaml
        # DATACORE_ALERTS_FILE moves the file (the test suite points it at nothing,
        # so no test run can send a real alert -- 2026-09-30, CAP-4 posted twice).
        where = os.environ.get("DATACORE_ALERTS_FILE") or str(Path.home() / ".datacore" / "alerts.yaml")
        cfg = yaml.safe_load(Path(where).read_text()) or {}
        return str(cfg.get("command") or "").strip() if isinstance(cfg, dict) else ""
    except (OSError, ValueError, ImportError):
        return ""


def _send_command(message: str) -> bool:
    """Deliver an alert through the install's own command; False when there is none or it failed."""
    cmd = _alert_command()
    if not cmd:
        return False
    try:
        result = subprocess.run(["bash", "-c", cmd], input=message, capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _send_telegram(message: str) -> bool:
    """Best-effort Telegram alert via winston_send.py.

    Returns False (never raises) if the helper script isn't present on
    this machine, or if the subprocess exits nonzero -- callers must treat
    False as "fall back to logging", not as an error to propagate. Tests
    monkeypatch this function directly; it must never be exercised for
    real in the test suite.
    """
    if not WINSTON_SEND.exists():
        return False
    try:
        result = subprocess.run(
            [sys.executable, str(WINSTON_SEND), "--alert"], input=message, capture_output=True, text=True
        )
    except OSError:
        return False
    return result.returncode == 0


_NO_EMIT = False

#: MSG-13: a failure that was never alerted persists this long → tell the owner once.
_WITHHELD_ALERT_WINDOW_S = 24 * 3600

#: MSG-11: when set by main(), escalations are collected here (keyed by machine)
#: instead of being sent one-per-job; main() flushes one grouped message per machine.
_pending_escalations: dict | None = None


def _recurrence():
    """The recurrence module, by package import or by path (same fallback the
    two call sites below used to carry separately)."""
    try:
        from jobs import recurrence as _rec
    except ImportError:  # pragma: no cover
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "recurrence", Path(__file__).parent / "jobs" / "recurrence.py")
        _rec = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_rec)
    return _rec


def _prune_recurrence(jobs) -> None:
    """Forget counters for jobs the manifest no longer names (any machine).

    Runs on every real verification so a renamed or deleted job cannot stay
    "recurring" forever -- a record with no job can never receive the pass
    that would reset it.
    """
    if _NO_EMIT:
        return
    try:
        gone = _recurrence().prune({j.name for j in jobs})
    except Exception as exc:  # noqa: BLE001 -- bookkeeping must not stop verification
        print(f"recurrence prune skipped: {exc}", file=sys.stderr)
        return
    for name in gone:
        print(f"recurrence: forgot {name} (no longer in the manifest)", file=sys.stderr)


def _note_pass(job_name: str) -> None:
    """Reset a job's consecutive-failure count.

    Must be called for every PASSING job, not only failing ones -- otherwise a
    job that recovers keeps its old count and escalates on its next unrelated
    failure, which is a false alarm of exactly the kind this is meant to stop.
    """
    try:
        from jobs import recurrence as _rec
    except ImportError:  # pragma: no cover
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "recurrence", Path(__file__).parent / "jobs" / "recurrence.py")
        _rec = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_rec)
    if _NO_EMIT:
        return
    rec = _rec.record(job_name, failed=False)
    try:
        from jobs.autofix import clear_escalation
        clear_escalation(job_name)      # a later, different failure is news again
    except Exception:  # noqa: BLE001 -- bookkeeping must not stop verification
        pass
    # Decision N7 (2026-09-23): a reset that could not be locked or saved is
    # warned loudly -- in the verifier's own report, not only on stderr.
    if isinstance(rec, dict) and rec.get("warning"):
        print(f"WARNING {job_name}: {rec['warning']}")
    tid = rec.get("task_id") if isinstance(rec, dict) else None
    if tid:
        # The pass is the DONE_WHEN of the task the streak filed.
        if _close_task(tid):
            print(f"recovered: task {tid} closed for {job_name}", file=sys.stderr)
        _rec.note_task(job_name, None)


def _artifact_signature(job, *, now: float | None = None) -> str:
    """path + mtime of every artifact: the same signature is the same failure.

    EXCEPT WHEN THE UNCHANGED ARTIFACT *IS* THE FAILURE. The dedup below exists
    so a verifier that looks every 30 minutes does not count one bad artifact
    48 times. But for a producer that has stopped producing, the artifact not
    changing is not "the same failure seen again" -- it is the failure getting
    worse. Measured 2026-09-21: nightshift's overnight run died on 09-18 and
    its manifest aged 29h -> 35h -> 59h while this signature stayed constant,
    so the verifier logged "alert withheld ... (1x); nothing new to report" for
    two and a half days. One alert, then silence, and a streak pinned at 1 so it
    could never become recurring either. The quieter the producer, the quieter
    the alarm.

    So a stale artifact's signature carries how many whole `max_age_hours`
    periods it has now missed, and a missing one carries the day. Each further
    missed period is a new failure: counted, delegated, and escalated like any
    other. Within one period it is still one failure, which is what the dedup
    was for.
    """
    parts = []
    now = time.time() if now is None else now
    today = _dt.date.today().isoformat()
    for a in getattr(job, "artifacts", []) or []:
        raw = os.path.expanduser(str(a.path).replace("{today}", today))
        try:
            mtime = os.stat(raw).st_mtime
        except OSError:
            parts.append(f"{raw}@missing:{today}")
            continue
        part = f"{raw}@{int(mtime)}"
        max_age = getattr(a, "max_age_hours", None)
        if max_age:
            try:
                from jobs.awake import awake_age
                age = awake_age(mtime, job.machine, now=now) if getattr(job, "machine", None) else now - mtime
            except Exception:  # noqa: BLE001 - a signature must never raise
                age = now - mtime
            missed = int(age // (float(max_age) * 3600))
            if missed >= 1:
                part += f"+missed{missed}"
        parts.append(part)
    return "|".join(parts)


def _failure_detail(job, failures: list[str], n: int = 3, width: int = 240) -> str:
    """Which machine, and what each failure actually was.

    The direct alert (box and agent hosts) read "job.verify FAILED: <job> (N
    failure(s))" and nothing else: no machine, no artifact, no reason -- the
    failure strings went to stderr and a log nobody reads (owner, 2026-10-02:
    "Errors should say what they are"). Bounded so one alert stays one screen.
    """
    machine = getattr(job, "machine", None) if job is not None else None
    lines = [f"  - {f[:width]}" + ("..." if len(f) > width else "") for f in failures[:n]]
    if len(failures) > n:
        lines.append(f"  - and {len(failures) - n} more")
    if not lines:
        return ""
    head = f"\non {machine}:" if machine else "\nfailures:"
    return head + "\n" + "\n".join(lines)


def _artifact_tail(job, n: int = 8) -> str:
    """The last `n` lines of each artifact, for an alert that must carry them."""
    out = []
    today = _dt.date.today().isoformat()
    for a in getattr(job, "artifacts", []) or []:
        raw = os.path.expanduser(str(a.path).replace("{today}", today))
        try:
            lines = Path(raw).read_text(errors="replace").rstrip().splitlines()[-n:]
        except OSError:
            continue
        if lines:
            out.append("\n".join(lines))
    return ("\n\n" + "\n\n".join(out)) if out else ""


#: Where a recurring failure becomes a task: the install's system space
#: (install.yaml roles.system), else the personal space. The machine goes on the
#: task as SURFACE so the owner knows where to look.
from spaces import space_for  # noqa: E402

TASK_FILE = os.environ.get("JOB_VERIFY_TASK_FILE") or str(
    DATACORE_ROOT / space_for("system", DATACORE_ROOT, "0-personal") / "org" / "next_actions.org")


def _delegate_repair(job, failures: list[str], rec: dict) -> tuple[str, str]:
    """Hand a recurring failure to an agent. Never raises; a delegation that
    cannot happen is reported as one, and the operator is told instead."""
    try:
        from jobs.autofix import delegate
    except ImportError:  # pragma: no cover - path layouts differ per host
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "autofix", Path(__file__).parent / "jobs" / "autofix.py")
        _mod = _ilu.module_from_spec(_spec)
        try:
            _spec.loader.exec_module(_mod)
        except Exception as exc:  # noqa: BLE001
            return "refused", f"autofix unavailable: {type(exc).__name__}: {exc}"
        delegate = _mod.delegate
    try:
        return delegate(job, failures, rec, root=DATACORE_ROOT)
    except Exception as exc:  # noqa: BLE001 -- verification must not break on this
        return "refused", f"{type(exc).__name__}: {exc}"


def _escalate_once(job_name: str, detail: str) -> bool:
    """True the first time this job's current escalation reaches the owner."""
    try:
        from jobs.autofix import escalate_once
    except Exception:  # noqa: BLE001 -- cannot tell: say it rather than lose it
        return True
    # Keyed by the reason minus its numbers' noise: the class and fingerprint.
    import re as _re
    key = _re.sub(r"\d+ repair attempts", "N repair attempts", detail)
    return escalate_once(job_name, key)


def _file_task(job, rec: dict, failures: list[str]) -> str | None:
    """A recurring failure is a defect with no owner; give it one.

    Escalation used to be a differently worded alert, once a day, forever:
    mac-id-churn reached 48 recurrences with nobody assigned. The third
    consecutive failure now files ONE task in the system space, with the
    machine, the job and the failure text, and the pass that ends the streak
    closes it. Best-effort: the adapter failing must not stop verification.
    """
    adapter = Path(__file__).resolve().parent / "org_workspace_adapter.py"
    # INTO THE INBOX, never the generated file. This used `--allow-any-file`
    # into next_actions.org, which in a Phase-1 space is a projection: the
    # adapter nested the heading at level 2 while emitting item.create at
    # level 1, and the projection then met a "concurrent edit" it could never
    # resolve -- nightshift's 2-datacore was skipped for 56 cycles from
    # 2026-09-23 (audit B-F2, P0-4). The inbox is the single capture point;
    # ingest admits the task to the ledger and the projector renders it.
    inbox = str(Path(TASK_FILE).with_name("inbox.org"))
    heading = (f"job-verify: {job.name} is failing on {job.machine} "
               f"({rec.get('consecutive')} runs since {rec.get('first_failed')})")
    body = ("Recurring failure (DIP-0031: 3 or more consecutive runs). Failures this run:\n"
            + "\n".join(f"- {f}" for f in failures[:6])
            + f"\nProducer: {getattr(job, 'cmd', '') or 'see manifest'}"
            + f"\nSchedule: {getattr(job, 'schedule', '') or 'see manifest'}")
    cmd = [sys.executable, str(adapter), "add", "--file", inbox,
           "--state", "TODO", "--heading", heading, "--tags", "datacore,ops,job_verify",
           "--priority", "B", "--property", f"SURFACE={job.machine}", "--property", f"JOB={job.name}",
           "--property", (f"DONE_WHEN=job {job.name} passes verification on {job.machine} "
                          "(job_verify records the pass and closes this)"),
           "--body", body]
    try:
        import json as _json
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                d = _json.loads(line)
                if d.get("added") and d.get("id"):
                    return str(d["id"])
        print(f"task not filed for {job.name}: {(out.stderr or out.stdout or '').strip()[-200:]}",
              file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 -- bookkeeping must not stop verification
        print(f"task not filed for {job.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return None


def _close_through_ledger(task_id: str) -> bool | None:
    """Close the task in the task ledger of the task file's space. None = no task ledger here.

    THROUGH THE LEDGER, never the printed file (owner decision 2026-10-01): the
    list is a print, and a text edit to it is refused or printed over.
    """
    try:
        from org_space import ledger_space_for_file
        from ledger_project_org import phase
        space = ledger_space_for_file(TASK_FILE)
        if space is None or phase(space) != 2:
            return None
        import taskledger
        t = taskledger.state_of(space)[0].get(task_id)
        if t is None:
            # Still a capture not filed into the ledger: it sits in the inbox,
            # an authored file, where the adapter may close it.
            return _adapter_complete(str(Path(TASK_FILE).with_name("inbox.org")), task_id)
        if t["state"] not in ("DONE", "CANCELLED"):
            taskledger.Ledger(space, taskledger.writer_here()).set(task_id, state="DONE")
        # The ledger ignores DONE on work this writer did itself (review S9): report what is really there.
        return taskledger.state_of(space)[0][task_id]["state"] in ("DONE", "CANCELLED")
    except Exception as exc:  # noqa: BLE001 -- bookkeeping must not stop verification
        print(f"task {task_id} not closed through the ledger: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return False


def _close_task(task_id: str) -> bool:
    closed = _close_through_ledger(task_id)
    if closed is not None:
        return closed
    return _adapter_complete(TASK_FILE, task_id)


def _adapter_complete(task_file: str, task_id: str) -> bool:
    """The pre-ledger path: mark the heading DONE in an authored org file."""
    adapter = Path(__file__).resolve().parent / "org_workspace_adapter.py"
    try:
        out = subprocess.run([sys.executable, str(adapter), "complete", "--file", task_file,
                              "--id", task_id], capture_output=True, text=True, timeout=120)
        return out.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _dispatch_alert(mode: str, job_name: str, failures: list[str], job=None) -> None:
    """Dispatch exactly one alert for one failing job.

    `log` mode is stderr-only -- no external call is made. `telegram` mode
    tries `_send_telegram`; if that returns False (helper missing, or the
    send itself failed) it falls back to a stderr note rather than
    silently dropping the alert.
    """
    # DIP-0035 Open Question #2, resolved 2026-09-03: a repeated failure must
    # not render identically to a first one. box-projection-drift had failed 22
    # consecutive times, correctly, while the drift it reported grew.
    # Threshold and semantics come from DIP-0031 (">=3 consecutive runs is a
    # recurring failure"), not from a second number invented here.
    try:
        from jobs import recurrence as _rec
    except ImportError:  # pragma: no cover - path layouts differ per host
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "recurrence", Path(__file__).parent / "jobs" / "recurrence.py")
        _rec = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_rec)

    # A dry run must not inflate the streak. `--no-emit` is the dry/test flag
    # (it suppresses ledger events), and running the verifier three times while
    # testing today pushed four jobs to "3 consecutive runs" that had failed
    # once. A counter polluted by its own observer is worse than no counter.
    # Scheduled runs emit, so production counting is unaffected.
    if _NO_EMIT:
        # ...AND MUST NOT PAGE ANYONE. A dry run used to fall through to the
        # Telegram send below: `--no-emit` on a host with `on_fail: telegram`
        # delivered a real alert about a verification nobody scheduled. Found
        # 2026-09-21 only because the send happened to fail from an ssh shell.
        message = f"job.verify FAILED: {job_name} ({len(failures)} failure(s))"
        mode = "log"
    else:
        sig = _artifact_signature(job) if job is not None else None
        _record = _rec.record(job_name, failed=True, artifact_sig=sig)
        if _record.get("same_artifact"):
            # SAME ARTIFACT IS NOT SILENT FOREVER (MSG-3). Within the day it is
            # the problem already sent; on a later day, if it was the
            # operator's (it was alerted), it is reminded -- once, below. A
            # problem handed to a repairer and never alerted stays with the
            # repair path, whose escalations speak for it -- UNTIL 24h pass
            # without delivery (MSG-13): then the owner is told once regardless.
            already_cool = not _rec.should_alert(_record)
            never_alerted = not _record.get("last_alerted")
            if already_cool:
                print(f"alert withheld: {job_name} failed on the same artifact already counted "
                      f"({_record.get('consecutive')}x); nothing new to report", file=sys.stderr)
                return
            if never_alerted:
                first_t = _record.get("first_failed_time")
                past_window = (first_t is not None
                               and (time.time() - float(first_t)) > _WITHHELD_ALERT_WINDOW_S)
                if not past_window:
                    print(f"alert withheld: {job_name} failed on the same artifact already counted "
                          f"({_record.get('consecutive')}x); nothing new to report", file=sys.stderr)
                    return
                # past the window, never alerted: fall through to escalate once
        # DELEGATE ON THE FIRST FAILURE, NOT THE THIRD.
        #
        # This waited for DIP-0031's recurring threshold, so failures one and
        # two still went to Telegram -- which is every alert the operator
        # actually received on 2026-09-20 and 09-21, each reading "(1
        # failure(s))". Delegation that begins after the third failure is not
        # "Winston handles it and tells me if he cannot"; it is the old
        # behaviour with a delay.
        #
        # Churn is bounded by the item id, which is one per job per day:
        # repeated failures of the same job reuse it instead of filing a
        # second. The recurring threshold still governs the ORG TASK and the
        # escalation wording, which is what DIP-0031 is about -- it was never
        # about who gets woken first.
        if job is not None:
            state, detail = _delegate_repair(job, failures, _record)
            if state in ("delegated", "exists"):
                # `exists`: today's repair is already filed; the repair path
                # (and its escalation report) owns it, as it did an hour ago.
                print(f"delegated repair of {job_name} ({detail}); "
                      f"operator not alerted", file=sys.stderr)
                if _record.get("recurring") and not _record.get("task_id"):
                    tid = _file_task(job, _record, failures)
                    if tid:
                        _rec.note_task(job_name, tid)
                return
            if state == "paused":
                # The model usage limit: the dispatcher reported it once and
                # paused; another repair would spend nothing but the wait.
                # MSG-13: but if it stays paused past the window, tell the owner once.
                first_t = _record.get("first_failed_time")
                past_window = (first_t is not None
                               and (time.time() - float(first_t)) > _WITHHELD_ALERT_WINDOW_S)
                if past_window:
                    if not _escalate_once(job_name, detail):
                        print(f"alert withheld: {job_name} already escalated ({detail[:120]})",
                              file=sys.stderr)
                        return
                    _rec.note_alerted(job_name)
                    message = (f"job.verify NEEDS THE OWNER: {job_name} has been failing for "
                               f">{_WITHHELD_ALERT_WINDOW_S // 3600}h while repairs are paused "
                               f"({detail})")
                    if mode in ("telegram", "command"):
                        message += _failure_detail(job, failures)
                    if mode == "telegram":
                        if not _send_telegram(message):
                            print(f"alert: telegram unavailable, logged only ({job_name})",
                                  file=sys.stderr)
                    elif mode == "command":
                        if not _send_command(message):
                            print(f"alert: no working alert command, logged only ({job_name}): "
                                  f"{message}", file=sys.stderr)
                    else:
                        print(f"alert: {message}", file=sys.stderr)
                    return
                print(f"repairs paused for {job_name} ({detail}); operator not alerted",
                      file=sys.stderr)
                return
            if state == "escalate":
                # A host-state fault, or the breaker is open (W1): no agent can
                # fix it, so the owner hears ONCE per job and fingerprint, with
                # the real failure, and the recurring task below is the record.
                if _record.get("recurring") and not _record.get("task_id"):
                    tid = _file_task(job, _record, failures)
                    if tid:
                        _rec.note_task(job_name, tid)
                if not _escalate_once(job_name, detail):
                    print(f"alert withheld: {job_name} was already escalated to the owner "
                          f"({detail[:120]})", file=sys.stderr)
                    return
                _rec.note_alerted(job_name)
                message = f"job.verify NEEDS THE OWNER: {detail}"
                if mode in ("telegram", "command"):
                    message += _failure_detail(job, failures)
                # MSG-11: when collecting per-machine escalations, defer the send so
                # multiple jobs on the same machine that all escalate for the same
                # host-state cause produce one grouped message instead of one each.
                machine = getattr(job, "machine", None) if job is not None else None
                if _pending_escalations is not None and machine:
                    _pending_escalations.setdefault(machine, []).append(
                        (job, job_name, detail, failures, mode, message))
                    return
                if mode == "telegram":
                    if not _send_telegram(message):
                        print(f"alert: telegram unavailable, logged only ({job_name})", file=sys.stderr)
                elif mode == "command":
                    if not _send_command(message):
                        print(f"alert: no working alert command, logged only ({job_name}): {message}",
                              file=sys.stderr)
                else:
                    print(f"alert: {message}", file=sys.stderr)
                return
            if state == "owner":
                # Board D1, 2026-10-01: the owner's machine gets no repair agent;
                # the alert and, when it recurs, the task below are the owner's.
                # Part of the failure block, not a decision: the relay sends the block only
                # when the cool-down below lets the alert through (flood of 16-17 Dec 2026).
                print(f"no repair agent for {job_name}: it is on the owner's machine ({detail}); "
                      f"the operator is told once a day and a recurring failure becomes a task", file=sys.stderr)
            else:
                print(f"could NOT delegate {job_name} ({detail}); "
                      f"escalating to the operator", file=sys.stderr)
        if _record.get("recurring") and job is not None and not _record.get("task_id"):
            tid = _file_task(job, _record, failures)
            if tid:
                _rec.note_task(job_name, tid)
                print(f"recurring: filed task {tid} for {job_name}", file=sys.stderr)
        message = _rec.describe(job_name, _record, len(failures))
        if job is not None and not getattr(job, "delegate", True):
            # A job that opts out of delegation is one whose failure IS the
            # message to a person -- the escalation report above all. Its
            # contract fails on one summary line; the lines above it are the
            # list the person needs. Carry them.
            message += _artifact_tail(job)
        if not _rec.should_alert(_record):
            print(f"alert withheld: {job_name} was already sent today "
                  f"({_record.get('consecutive')}x); the cool-down is the day", file=sys.stderr)
            return
        _rec.note_alerted(job_name)
    if mode in ("telegram", "command"):
        message += _failure_detail(job, failures)
    if mode == "telegram":
        if not _send_telegram(message):
            print(f"alert: telegram unavailable, logged only ({job_name})", file=sys.stderr)
    elif mode == "command":
        if not _send_command(message):
            print(f"alert: no working alert command (DATACORE_ALERT_COMMAND or ~/.datacore/alerts.yaml), "
                  f"logged only ({job_name}): {message}", file=sys.stderr)
    else:
        print(f"alert: {message}", file=sys.stderr)


def _not_yet_due(jobs) -> dict[str, tuple[float, float]]:
    """OPS-15: jobs this verifier first saw less than one freshness window ago.

    A job is judged once the longest max_age_hours of its artifacts (26 h when
    none is set) has passed since this host's verifier first listed it --
    before that it cannot have run on schedule. 2026-10-28: box-delegation-review
    was declared at 10:28 for 23:30 and alerted within the hour on a file from
    10-25. The first run of this bookkeeping (no state file) records every job
    it already knows as old, so installing it hides nothing. {name: (age_h, window_h)}.
    """
    if _NO_EMIT:
        return {}
    import json as _json
    path = Path(os.environ.get("DATACORE_STATE", Path.home() / ".datacore" / "state")) \
        / "job-verify-first-seen.json"
    try:
        seen = _json.loads(path.read_text())
        seeding = not isinstance(seen, dict)
    except (OSError, ValueError):
        seen, seeding = None, True
    seen = seen if isinstance(seen, dict) else {}
    now = time.time()
    new = [j.name for j in jobs if j.name not in seen]
    for name in new:
        seen[name] = 0 if seeding else now
    if new:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(_json.dumps(seen, indent=1, sort_keys=True))
            os.replace(tmp, path)
        except OSError as exc:  # bookkeeping must not stop verification
            print(f"first-seen record not saved: {exc}", file=sys.stderr)
    out = {}
    for j in jobs:
        window = max([a.max_age_hours or 0 for a in j.artifacts] or [0]) or 26
        age = (now - float(seen.get(j.name, 0))) / 3600
        if age < window:
            out[j.name] = (age, window)
    return out


def _check_job(job: Job) -> list[str]:
    """Run every artifact check for `job`, collecting failure strings.

    Staleness gate (require_synced_repos): if the job declares one or more
    repo paths under ``require_synced_repos``, each is checked with
    ``check_repo_sync`` BEFORE the artifact content checks run.  When any
    repo is behind its upstream the artifact checks are skipped entirely --
    reading a file out of an unsynced repo and asserting on its content
    produces confident wrong verdicts (the real defect is the missing pull,
    not the file contents), which is worse than producing no verdict.  The
    repo-behind errors are returned in place of the artifact check results
    so the operator knows exactly which repo to sync and by how many commits.

    Never raises: an unexpected exception anywhere in the check pipeline
    becomes a failure string naming the job and the exception, so one
    job's bug can't take down verification of the rest of the manifest.
    """
    failures: list[str] = []
    try:
        for repo_path in job.require_synced_repos:
            failures.extend(check_repo_sync(repo_path))
        if failures:
            # Repo(s) are behind -- artifact content checks would read stale
            # input and emit wrong verdicts.  Return the sync errors only.
            return failures
        for artifact in job.artifacts:
            failures.extend(run_check(artifact, machine=job.machine))
    except Exception as exc:  # noqa: BLE001 -- deliberate: see docstring
        failures.append(f"unexpected exception checking job '{job.name}': {exc}")
    return failures


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job_verify.py",
        description="Verify job-manifest artifact contracts for one machine.",
    )
    parser.add_argument(
        "--machine",
        required=True,
        metavar="NAME",   # not a fixed choice list: machines come from the installation roster
        help="Machine to verify jobs for",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Manifest path (default: <DATACORE_ROOT>/.datacore/lib/jobs/manifest.yaml)",
    )
    parser.add_argument(
        "--alert",
        choices=("log", "telegram", "command"),
        default=None,
        help="Override every job's on_fail for this run (default: unset -- each job uses its own on_fail). "
             "'command' pipes the alert to $DATACORE_ALERT_COMMAND or ~/.datacore/alerts.yaml's command",
    )
    parser.add_argument(
        "--no-emit",
        action="store_true",
        help="Do not write metric.attest ledger events",
    )
    parser.add_argument(
        "--space",
        default=None,
        help="Space directory attest events are written to (default: DATACORE_ROOT)",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help=(
            "Run the config-plane doctor for --machine and print its report "
            "table instead of checking artifacts. Informational only: exits "
            "0 always (a broken manifest still exits 1); --alert/--no-emit/"
            "--space are ignored in this mode. Advanced: set "
            "$DATACORE_CANONICAL_ENV to override the canonical env path "
            "doctor audits against (primarily for tests/diagnostics)."
        ),
    )
    return parser


def _run_doctor(machine: str, manifest_path: Path) -> None:
    """Run `config_plane.doctor` for `machine` and print its table.

    Informational only -- always exits 0, EXCEPT:

    - A manifest that fails to load (`ManifestError`) -- reported the same
      way the artifact-check path reports it: `error: invalid manifest
      ...`, clean stderr, exit 1, never a traceback.
    - Any OTHER failure inside `doctor()` -- an `OSError` or `ConfigError`
      raised while reading the canonical or a legacy env file (e.g. a path
      that turns out to be a directory, not a regular file) -- reported as
      `doctor failed: <message>` instead. This is NOT the same branch as
      the manifest one above: doctor()'s canonical/legacy file reads have
      nothing to do with the manifest, and mislabeling one as the other
      (a real bug found by the Task 3.3 real-machine audit) makes the
      wrong file look like the problem. Still clean stderr, exit 1, never
      a traceback either way.

    `DATACORE_CANONICAL_ENV`, read directly from `os.environ` here (the
    CLI layer, not `config_plane`'s pure functions, so this doesn't
    violate doctor's "never reads os.environ" contract), overrides the
    canonical path passed to `doctor()` when set -- advanced, primarily
    for tests and diagnostics.
    """
    canonical_override = os.environ.get("DATACORE_CANONICAL_ENV")
    canonical_path = Path(canonical_override) if canonical_override else None

    try:
        report = doctor(machine, manifest_path=manifest_path, canonical_path=canonical_path)
    except ManifestError as exc:
        print(f"error: invalid manifest {manifest_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ConfigError) as exc:
        print(f"doctor failed: {exc}", file=sys.stderr)
        sys.exit(1)

    print(report.table)


def _attest_space() -> Path:
    """First space checkout that converges: the system space where present, else any
    `[0-9]*-*` repository on the task ledger under the root, then under ~/Data
    (hermes keeps a 5-plur clone at ~/Data/2-plur). Spaces live under ~/Data
    only; a ~/spaces clone is never selected (see ledger_attest._roots)."""
    import taskledger
    home = Path.home()
    roots = [DATACORE_ROOT, home / "Data"]
    system = space_for("system", DATACORE_ROOT)
    for r in roots if system else []:
        c = r / system
        if taskledger.switched(c) and (c / ".git").exists():
            return c
    for r in roots:
        for c in sorted(r.glob("[0-9]*-*")):
            if taskledger.switched(c) and (c / ".git").exists():
                return c
    return DATACORE_ROOT


def _state_dir() -> Path:
    return Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")


def _jobcheck_off() -> Path:
    """This machine's own off switch: written when the daily comparison finds an unexplained difference, so the
    shared marker in the space is never deleted by one machine (review, 13 December). Remove it to switch back on."""
    import jobcheck
    return jobcheck.off_here()


def _jobcheck_space(args):
    """The space the one check records in, whose marker switches this machine (fat-loss step 12)."""
    import jobcheck
    if args.space:
        return Path(args.space)
    return jobcheck.home_space(DATACORE_ROOT, space_for("system", DATACORE_ROOT, "0-personal"))


def _daily_compare(machine: str, manifest: Path, space: Path) -> str | None:
    """Once a day per machine, the old and the new verdicts on this machine's real files. An unexplained
    difference, or a comparison that cannot run, removes the marker (owner, 13 December 2026)."""
    import json
    import re
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", machine).lstrip(".")
    out = _state_dir() / "jobcheck-compare" / f"{safe}-{_dt.date.today().isoformat()}.json"
    if out.exists():
        return None
    try:
        import jobcheck_compare
        result = jobcheck_compare.compare(machine, manifest)
    except Exception as exc:  # noqa: BLE001 -- a comparison that cannot run is not a pass
        result = {"machine": machine, "unexplained": 1, "error": f"{type(exc).__name__}: {exc}"}
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1, default=str))
    except OSError as exc:
        result = {"unexplained": result.get("unexplained") or 1, "error": f"comparison not saved: {exc}"}
    if not result.get("unexplained"):
        return None
    try:
        _jobcheck_off().write_text(f"{out}\n")
    except OSError:
        pass
    return (f"jobcheck: {result['unexplained']} unexplained difference(s) from the old check on {machine}: this "
            f"machine is switched back to the old check ({_jobcheck_off()}; see {out})")


def _run_jobcheck(args, machine: str, manifest: Path, space: Path) -> int:
    """The one check, for a machine whose space is switched; relays what became a person's on a direct run."""
    import contextlib
    import io
    import jobcheck
    from job_verify_alert_filter import operator_facing
    argv = ["run", "--machine", machine, "--manifest", str(manifest), "--space", str(space)]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = jobcheck.main(argv + (["--dry"] if args.no_emit else []))
    print(buf.getvalue(), end="")
    relay = operator_facing(buf.getvalue())
    if relay and args.alert in ("telegram", "command"):
        (_send_telegram if args.alert == "telegram" else _send_command)(relay)
    return rc


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    # See _dispatch_alert: a dry run must not inflate the recurrence streak.
    global _NO_EMIT, _pending_escalations
    _NO_EMIT = bool(getattr(args, "no_emit", False))
    # MSG-11: collect escalations during the job loop; flush grouped at the end.
    _pending_escalations = {}

    manifest_path = Path(args.manifest) if args.manifest else _default_manifest_path()

    if args.doctor:
        _run_doctor(args.machine, manifest_path)
        return

    jc_space = _jobcheck_space(args)
    import jobcheck
    if jc_space and jobcheck.switched(jc_space) and not _jobcheck_off().exists():
        _pending_escalations = None  # the old check's grouping is not in use on this path (it leaked into later calls)
        from jobs.manifest import actor_to_machine, roster_path
        machine = actor_to_machine(args.machine, roster_path()) or args.machine
        note = None if args.no_emit else _daily_compare(machine, manifest_path, jc_space)
        if note is None:
            try:
                rc = _run_jobcheck(args, machine, manifest_path, jc_space)
            except Exception as exc:  # noqa: BLE001 -- never neither check: the old one runs this hour
                note = f"jobcheck: the one check crashed on {machine} ({type(exc).__name__}: {exc}); the old check runs this hour"
            else:
                sys.exit(rc)
        print(note)
        if args.alert in ("telegram", "command"):
            (_send_telegram if args.alert == "telegram" else _send_command)(note)

    # The attestation must land in a repository that CONVERGES. The root
    # checkout on a runner never pushes, so a job.verify written there stayed
    # on that host forever: on 2026-09-06 not one verifier attestation from
    # any agent host had reached the operator's machine, and the per-principal
    # scoreboard rows read "not heard from". First space that carries an event
    # log wins; the root is the last resort.
    space = Path(args.space) if args.space else _attest_space()

    if not args.manifest and manifest_path.name == LOCAL_MANIFEST and not manifest_path.exists():
        # An install that has not chosen any jobs has none to verify. Said as
        # "0 jobs" -- which v2_verify reads as "nothing checked", not a pass.
        print(f"OK 0 jobs 0 artifacts (this install lists no jobs: {manifest_path})")
        return

    try:
        jobs = load_manifest(manifest_path)
    except ManifestError as exc:
        print(f"error: invalid manifest {manifest_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"error: cannot read manifest {manifest_path}: {exc}", file=sys.stderr)
        sys.exit(1)

    _prune_recurrence(jobs)
    # Resolve machine name from actor (OPS-17): if a machine was renamed,
    # the roster maps its old name to its new actor; check both.
    machine_name = args.machine
    from jobs.manifest import actor_to_machine, roster_path
    resolved = actor_to_machine(args.machine, roster_path())
    if resolved:
        machine_name = resolved
    machine_jobs = [job for job in jobs if job.machine == machine_name]

    if not machine_jobs:
        print("OK 0 jobs 0 artifacts")
        return

    import taskledger
    log = None if args.no_emit or not taskledger.switched(space) else taskledger.Log(
        space, taskledger.writer_here(_default_actor()))

    total_artifacts = 0
    any_failed = False
    pending = _not_yet_due(machine_jobs)
    for job in machine_jobs:
        if job.name in pending:
            age, window = pending[job.name]
            print(f"not yet due: job '{job.name}' first seen {age:.1f}h ago; judged once its "
                  f"first {window:g}h window has passed (OPS-15)", file=sys.stderr)
            continue
        failures = _check_job(job)
        total_artifacts += len(job.artifacts)
        ok = not failures

        log = _attest(log, job.name, ok, failures)

        if not ok:
            any_failed = True
            print(f"job '{job.name}' FAILED:", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            effective_alert = args.alert if args.alert is not None else job.on_fail
            _dispatch_alert(effective_alert, job.name, failures, job=job)
        else:
            # Reset on every pass, not only on the transition. A job that
            # recovers must not carry its old count into an unrelated future
            # failure and escalate on the first one.
            _note_pass(job.name)

    # MSG-11: flush grouped escalations — one message per machine.
    # Multiple jobs on the same machine that all escalate for the same host-state
    # fault are batched into one message so a single cause produces one alert.
    for machine, items in (_pending_escalations or {}).items():
        if len(items) == 1:
            _, _, _, _, grp_mode, grp_msg = items[0]
        else:
            names = [jn for _, jn, _, _, _, _ in items]
            lines = [f"  {jn}: {msg}" for _, jn, _, _, _, msg in items]
            grp_mode = items[0][4]
            grp_msg = (f"job.verify NEEDS THE OWNER: {len(items)} jobs on {machine} "
                       f"all failing:\n" + "\n".join(lines))
        if grp_mode == "telegram":
            if not _send_telegram(grp_msg):
                print(f"alert: telegram unavailable, logged only ({machine})", file=sys.stderr)
        elif grp_mode == "command":
            if not _send_command(grp_msg):
                print(f"alert: no working alert command, logged only ({machine}): {grp_msg}",
                      file=sys.stderr)
        else:
            print(f"alert: {grp_msg}", file=sys.stderr)
    _pending_escalations = None

    if any_failed:
        sys.exit(1)
    if _ledger_stopped:
        print(f"checked {len(machine_jobs)} jobs, none failed, but the verdicts were not recorded "
              "(the task ledger's log could not be written, see above)", file=sys.stderr)
        sys.exit(1)

    print(f"OK {len(machine_jobs)} jobs {total_artifacts} artifacts")


if __name__ == "__main__":
    main()
