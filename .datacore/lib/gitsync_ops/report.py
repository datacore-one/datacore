"""Reporting, alerting, status writing, and multi-repository run orchestration for gitsync."""
import json
import sys
from pathlib import Path

from gitsync_ops import facade as _gs


def send_alert(text):
    """Through this machine's alert route ($DATACORE_ALERT_COMMAND, else
    `command:` in ~/.datacore/alerts.yaml, else Telegram)."""
    gs = _gs()
    if str(gs.LIB) not in sys.path:
        sys.path.append(str(gs.LIB))  # last, so a copy elsewhere never shadows the live helper
    import alert_route
    return alert_route.send_alert(text)


def report(results, state_dir=None, now=None, partial=False):
    """Each new line printed once. A refusal or a file the hook refused is alerted the first time and again each
    day it lasts, until it clears; an alert not sent is tried on the next run (requirements 1, 5, 6). One status
    line for the job verifier, written atomically. A partial report (a door that synced some repositories
    only) keeps what it knows of the others."""
    gs = _gs()
    now = now or gs.datetime.now(gs.timezone.utc)
    target_dir = Path(state_dir or gs.state_dir())
    target_dir.mkdir(parents=True, exist_ok=True)
    with open(target_dir / "sync-report.lock", "a") as held_lock:  # review 1: syncs on one machine report at once
        gs.fcntl.flock(held_lock, gs.fcntl.LOCK_EX)
        return gs._report(results, target_dir, now, partial)


def _state_counts(results) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in results:
        st = row["state"]
        counts[st] = counts.get(st, 0) + 1
    return dict(sorted(counts.items()))


def _write_sync_status(results, state_dir, now):
    gs = _gs()
    counts = _state_counts(results)
    blocked = [r["name"] for r in results if r["state"] == "blocked"]
    failed = any(r["state"] in gs.FAILURE_STATES for r in results)
    status_word = "FAIL" if failed else "OK"
    summary = " ".join(f"{k}={v}" for k, v in counts.items())
    suffix = f" blocked: {', '.join(blocked)}" if blocked else ""
    text = f"{status_word} sync {now.strftime('%Y-%m-%dT%H:%M:%SZ')} repos={len(results)} {summary}{suffix}"
    tmp = state_dir / "sync-status.txt.tmp"
    tmp.write_text(text + "\n")
    tmp.replace(state_dir / "sync-status.txt")


def _load_reported(path: Path) -> dict:
    try:
        return dict(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        return {}


def _build_report_lines(results) -> list[str]:
    gs = _gs()
    lines = [f"{r['state'].upper()} {r['name']}: {r['why']}" for r in results if r["state"] not in gs.CALM]
    for row in results:
        for note in row["notes"]:
            lines.append(f"NOTE {row['name']}: {note}")
    return lines


def _merge_seen_lines(old: dict, lines: list[str], results, partial: bool) -> dict:
    here = {r["name"] for r in results}
    seen = {}
    if partial:
        for line, ts in old.items():
            repo_name = line.split(" ", 1)[-1].split(":", 1)[0]
            if repo_name not in here:
                seen[line] = ts
    for line in lines:
        seen[line] = old.get(line)
    return seen


def _is_alert_due(line: str, last_ts, now) -> bool:
    gs = _gs()
    needs_alert = line.startswith(("BLOCKED ", "REFUSED ")) or "refused by the commit hook" in line
    if not needs_alert:
        return False
    return not last_ts or now - gs.datetime.fromisoformat(last_ts) >= gs.ALERT_AGAIN


def _report(results, state_dir, now, partial):
    gs = _gs()
    f = state_dir / "sync-reported.json"  # each line reported, with the time it was last alerted
    old = _load_reported(f)
    lines = _build_report_lines(results)
    seen = _merge_seen_lines(old, lines, results, partial)
    for line in lines:
        if line not in old:
            print(line)
    due = [line for line in lines if _is_alert_due(line, seen[line], now)]
    host = gs.socket.gethostname().split(".")[0]
    if due and gs.send_alert(f"Sync on {host} needs a person:\n" + "\n".join(due)):
        seen.update(dict.fromkeys(due, now.isoformat()))
    f.with_suffix(".tmp").write_text(json.dumps(seen, indent=1, sort_keys=True))
    f.with_suffix(".tmp").replace(f)
    (state_dir / "sync-attention.txt").write_text("".join(f"{line}\n" for line in sorted(seen)))  # for this machine's agent
    if not partial:
        gs._write_sync_status(results, state_dir, now)


def _matches_repo_filter(path: Path, names) -> bool:
    return not names or path.name in names or str(path) in names


def _run_one_repo(path: Path, cat, online: bool, person: bool) -> dict:
    gs = _gs()
    if cat is None:
        return gs.result(path, "refused", "not in the repository registry; not synced")
    try:
        r = gs.sync_repo(path, cat, online=online)
        if person and r["state"] == "blocked" and r["why"].startswith("on branch"):
            r["state"] = "aside"  # a person's own branch: a note, not a failure (owner, 6 December)
        return r
    except Exception as exc:  # noqa: BLE001 -- one repository's crash is its own block
        return gs.result(path, "blocked", f"crashed: {type(exc).__name__}: {exc}"[:240])


def run(root, names=(), also=(), online=True, state_dir=None, person=False):
    gs = _gs()
    target_dir = state_dir or gs.state_dir()
    results = []
    try:
        for path, cat in gs.repositories(root, also):
            if not _matches_repo_filter(path, names):
                continue
            results.append(_run_one_repo(path, cat, online, person))
    finally:
        gs.report(results, target_dir, partial=bool(names))
    return 1 if any(r["state"] in gs.FAILURE_STATES for r in results) else 0
