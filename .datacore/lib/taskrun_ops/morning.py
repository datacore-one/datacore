"""Morning briefing room and task process-mark cleanup guards for taskrun."""
import contextlib
import datetime
import fcntl
import json
import os
import signal
from pathlib import Path

from taskrun_ops import facade as _tr

MORNING_RUN = Path.home() / ".datacore" / "cos" / "morning-run.json"  # written by the morning run (cos/morning.py)
MORNING_LOCK = Path.home() / ".datacore" / "cos" / "morning-run.lock"  # held by the morning run for its whole life
MORNING_MAX_HOURS = 4  # an unfinished record older than this holds nothing: the run cannot still be useful
MORNING_BUSY = "the morning briefing is running"
MORNING_HUNG = "the morning run has held its lock for over"  # a red stop: a person looks at the hung run
TASK_MARK = "DATACORE_TASKRUN_TASK"  # in the environment of everything one task's agent starts


def process_start(pid):
    """When the process holding `pid` started, as `ps` prints it (the morning record keeps the same), or None."""
    tr = _tr()
    try:
        out = tr.subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, tr.subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _lock_held(lock):
    """Is someone holding `lock`? Probed read-only; only "would block" counts (a missing file or no permission:
    not held)."""
    try:
        with Path(lock).open("r") as h:
            try:
                fcntl.flock(h, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(h, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _started(path):
    """When the morning record says the run started, or None."""
    try:
        return datetime.datetime.strptime(json.loads(Path(path).read_text())["started_at"],
                                          "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _lock_busy_reason(path, clock, lock):
    tr = _tr()
    started = tr._started(path)
    now_ = clock or tr.datetime.datetime.now(datetime.timezone.utc)
    if started and now_ - started > datetime.timedelta(hours=tr.MORNING_MAX_HOURS):
        return (f"{tr.MORNING_HUNG} {tr.MORNING_MAX_HOURS} hours (started {started:%Y-%m-%dT%H:%M:%SZ}): it may be hung, "
                "and the runner starts nothing while it holds it")
    return f"{tr.MORNING_BUSY} (it holds {Path(lock).name}): the runner waits for it to finish"


def _record_busy_reason(path, clock):
    tr = _tr()
    try:
        rec = json.loads(Path(path).read_text())
        started = datetime.datetime.strptime(rec["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    now_ = clock or tr.datetime.datetime.now(datetime.timezone.utc)
    if rec.get("finished_at") or now_ - started > datetime.timedelta(hours=tr.MORNING_MAX_HOURS):
        return ""
    pid, recorded = rec.get("pid"), rec.get("proc_start")
    if not pid or not recorded or tr.process_start(pid) != recorded:
        return ""
    return f"{tr.MORNING_BUSY} (started {rec['started_at']}, pid {pid}): the runner waits for it to finish"


def morning_busy(path=MORNING_RUN, clock=None, lock=MORNING_LOCK):
    """Why nothing may start: the morning run on this machine holds its lock (released by the kernel when the run
    ends or dies), or, for a morning run that keeps no lock, its record has started and not finished and the process
    it recorded is still that process (a restarted container reuses ids). Otherwise ''. A record older than
    MORNING_MAX_HOURS holds nothing."""
    if _tr()._lock_held(lock):
        return _lock_busy_reason(path, clock, lock)
    return _record_busy_reason(path, clock)


def _carrying(needle):
    found = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            if needle in (d / "environ").read_bytes().split(b"\0"):
                stat = (d / "stat").read_text()
                if stat.rsplit(")", 1)[-1].split()[0] != "Z":  # a zombie holds nothing and cannot be signalled away
                    found.append(int(d.name))
        except OSError:
            continue
    return found


def _signal_pids(pids, sig):
    tr = _tr()
    for pid in pids:
        try:
            tr.os.kill(pid, sig)
        except OSError:
            pass


def _wait_gone(needle, pids, grace):
    tr = _tr()
    end = tr.time.monotonic() + grace
    while tr.time.monotonic() < end and any(p in tr._carrying(needle) for p in pids):
        tr.time.sleep(0.1)


def stop_left_running(mark, grace=5.0, rounds=3):
    """Stop every process whose environment carries `mark` (Linux: /proc). Returns their pids. Hermes starts each
    terminal command in a session of its own, so the executor's process group does not reach them; the environment
    does, unless a process clears it on purpose. Asked first (SIGTERM: git removes its lock files), killed after
    `grace` seconds; scanned again for children forked meanwhile, at most `rounds` times."""
    tr = _tr()
    needle, stopped = f"{tr.TASK_MARK}={mark}".encode(), []
    if not Path("/proc/self/environ").exists():
        return stopped
    for _ in range(rounds):
        pids = tr._carrying(needle)
        if not pids:
            break
        _signal_pids(pids, signal.SIGTERM)
        _wait_gone(needle, pids, grace)
        _signal_pids(tr._carrying(needle), signal.SIGKILL)
        stopped += [p for p in pids if p not in stopped]
    return stopped


@contextlib.contextmanager
def marked(mark):
    """The task's mark in the environment while its agent runs; afterwards whatever still carries it is stopped."""
    tr = _tr()
    before, left = tr.os.environ.get(tr.TASK_MARK), []
    tr.os.environ[tr.TASK_MARK] = mark
    try:
        yield left
    finally:
        if before is None:
            tr.os.environ.pop(tr.TASK_MARK, None)
        else:
            tr.os.environ[tr.TASK_MARK] = before
        left.extend(tr.stop_left_running(mark))
