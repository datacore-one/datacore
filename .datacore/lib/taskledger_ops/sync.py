"""Plain-git transport, sync, conflict resolution, and hourly cycle for taskledger (DIP-0034)."""
import json
import os
from pathlib import Path

from taskledger_ops import facade as _tl

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}  # never wait on a prompt
OUTSIDE_MAIN_OK_PREFIXES = ("ledger/", "log/")
OUTSIDE_MAIN_OK_FILES = frozenset({"org/nightshift.org"})
OUTSIDE_MAIN_OK = OUTSIDE_MAIN_OK_PREFIXES


def git(repo, *args, check=True, timeout=120):
    """Every git call of the ledger and the runner: a timeout, and no password, passphrase or host-key prompt."""
    tl = _tl()
    cmd = ["git", "-c", "commit.gpgsign=false", *args]
    try:
        p = tl.subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, **tl.GIT_ENV})
    except tl.subprocess.TimeoutExpired:
        p = tl.subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p


def at_rev(repo, rev, path):
    p = _tl().git(repo, "show", f"{rev}:{path}", check=False)
    return p.stdout if p.returncode == 0 else None


def tree(repo, rev):
    """Ledger files at a revision (None: the working tree)."""
    tl = _tl()
    if rev is None:
        return {f"{tl.DIR}/{p.name}": p.read_text() for p in (Path(repo) / tl.DIR).glob("*.jsonl")}
    p = tl.git(repo, "ls-tree", "--name-only", rev, tl.DIR + "/", check=False)
    names = p.stdout.split() if p.returncode == 0 else []
    return {n: tl.at_rev(repo, rev, n) for n in names}


def has(repo, rev):
    return _tl().git(repo, "rev-parse", "--verify", "-q", rev, check=False).returncode == 0


def reappend(repo, writer, base, mine):
    """Write `base` as the writer's file, then re-append the events of `mine`
    that are not in it, with new n, prev and lc. Nothing the writer wrote is lost."""
    tl = _tl()
    led = tl.Ledger(repo, writer)
    led._prepare_write()
    with tl._locked(led.repo / tl.DIR):
        led.path.write_text(base or "")
        known = {e["id"] for e in tl.parse(base or "", writer)[0]}
        lost = [e for e in tl.parse(mine or "", writer)[0] if e["id"] not in known]
        for e in lost:
            led._append_unlocked(e["type"], e["task"], e["data"], event_id=e["id"],
                                 extra=tl._command_extra(e) or None)
        return len(lost)


def _outside_main_ok(path: str) -> bool:
    tl = _tl()
    return path in tl.OUTSIDE_MAIN_OK_FILES or path.startswith(tl.OUTSIDE_MAIN_OK_PREFIXES)


def _out(repo, *args):
    p = _tl().git(repo, *args, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def _verified_result_commits(repo) -> set[str]:
    """Commit SHAs on origin/main..HEAD created by the runner (`result: <tid>`) for verified REVIEW/DONE tasks."""
    tl = _tl()
    raw = tl._out(repo, "log", "--format=%H%x00%s", "origin/main..HEAD") or ""
    if not raw:
        return set()
    tasks = tl.state_of(repo)[0]
    ok: set[str] = set()
    for line in raw.splitlines():
        commit_sha, _, subj = line.partition("\x00")
        if not subj.startswith("result: "):
            continue
        tid = subj.removeprefix("result: ").strip()
        task = tasks.get(tid)
        if isinstance(task, dict) and task.get("state") in ("REVIEW", "DONE") and task.get("worker"):
            ok.add(commit_sha)
    return ok


def _commit_touched_files(repo, commit_sha: str) -> list[str] | None:
    touched = _tl()._out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha)
    return None if touched is None else touched.splitlines()


def _unverified_commits(repo) -> list[str] | None:
    tl = _tl()
    verified = tl._verified_result_commits(repo)
    raw = tl._out(repo, "rev-list", "origin/main..HEAD")
    return None if raw is None else [s for s in raw.splitlines() if s and s not in verified]


def _unpushed_non_artifact_files(repo, diff: str) -> list[str] | None:
    """Return unpushed paths outside ledger/log touched by commits other than verified runner artifact commits."""
    tl = _tl()
    other_set = {p for p in diff.splitlines() if p and not tl._outside_main_ok(p)}
    if not other_set:
        return []
    commits = tl._unverified_commits(repo)
    if commits is None:
        return None
    bad: dict[str, None] = {}
    for commit_sha in commits:
        touched = tl._commit_touched_files(repo, commit_sha)
        if touched is None:
            return None
        for path in touched:
            if path in other_set:
                bad[path] = None
    return list(bad)


def safe_to_sync(repo, online=True):
    """Why the space must not be synced, or "": a sync pushes HEAD to origin main, so HEAD must be main and hold
    nothing unpushed beyond the ledger, the log, and verified runner artifact commits."""
    tl = _tl()
    if not Path(repo).is_dir() or not tl._out(repo, "rev-parse", "HEAD"):
        return ""
    branch = tl._out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        return f"on branch {branch}, not main"
    if not tl._out(repo, "remote", "get-url", "origin"):
        return ""  # nothing to push to
    if online:
        tl._out(repo, "fetch", "-q", "origin")
    if not tl._out(repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/main"):
        return "origin/main is unknown: cannot tell what a push would publish"
    diff = tl._out(repo, "diff", "--name-only", "origin/main...HEAD")
    if diff is None:  # unknown is not empty: nothing is pushed
        return "cannot tell what is unpushed: the comparison with origin/main failed"
    bad = tl._unpushed_non_artifact_files(repo, diff)
    if bad is None:
        return "cannot tell what is unpushed: commit or changed-path inspection failed"
    return "unpushed work outside the ledger: " + ", ".join(bad[:5]) if bad else ""


def is_work_tree(repo):
    return Path(repo).is_dir() and _tl()._out(repo, "rev-parse", "--is-inside-work-tree") == "true"


def changed_writers(repo):
    """Writers whose own ledger file or log folder changed here and is not committed yet."""
    tl = _tl()
    status = tl._out(repo, "status", "--porcelain", "--untracked-files=all", "--", tl.DIR, "log") or ""
    found = set()
    for line in status.splitlines():
        path = line[3:].strip().strip('"')
        if path.startswith(tl.DIR + "/") and path.endswith(".jsonl"):
            found.add(tl.writer_of(path))
        elif path.startswith("log/") and len(path.split("/")) > 2:
            found.add(path.split("/")[1])
    return sorted(w for w in found if tl.WRITER.match(w or ""))


def _filter_unseen_old_writes(repo, found):
    git_dir = _tl()._out(repo, "rev-parse", "--git-dir") or ".git"
    seen_file = Path(repo) / git_dir / "taskledger-old-writes-seen"
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    new = [line for line in found if line.split()[0] not in seen]
    if new:
        seen_file.write_text("".join(f"{line.split()[0]}\n" for line in found))
    return new


def old_ledger_writes(repo):
    """Commits to the old ledger's event files since the switch marker landed: only a host still on an older core
    writes there, and the task ledger never reads them (review S4: the marker reaches every host by git)."""
    tl = _tl()
    marker = tl._out(repo, "log", "-1", "--format=%H", "--", tl.MARKER)
    if not marker:
        return []
    raw = tl._out(repo, "log", "--format=%h %an: %s", f"{marker}..HEAD", "--", ".datacore/events") or ""
    found = [line for line in raw.splitlines() if line.strip()]
    # Each commit is reported once: it stays in history, so a repeat would only be noise (verification).
    return _filter_unseen_old_writes(repo, found)


def _cycle_locked(repo, online, writer):
    import ledger_recover
    tl = _tl()
    _rec, problems = ledger_recover.recover_history(repo, online=online)
    if problems:
        return [], problems
    writers = tl.changed_writers(repo)
    for w in writers:  # every writer that changed here commits its own files first
        problems += tl.commit_own(repo, w)["refused"]
    # Then one merge and push, without setting anything aside: a writer that appended after the list was
    # taken keeps its lines where they are, and the next cycle commits them.
    r = tl.sync(repo, writers[0] if writers else (writer or tl.writer_here()), online=online, others=False)
    return writers, problems + r["problems"] + r["refused"]


def _record_stale_old_writes(repo, writer):
    tl = _tl()
    stale = [f"the old ledger was written after the switch (a host still on an older core?): {c}"
             for c in tl.old_ledger_writes(repo)]
    for text in stale:  # in the space's own log, so every host and the health check see it (verification)
        tl.Log(repo, writer or tl.writer_here()).write("warning", {"text": text})
    return stale


def cycle(repo, online=True, writer=None, wait=120.0):
    """The hourly cycle for a switched space: each writer that changed here syncs its own files; nothing when
    the space is off main or holds unpushed work beside the ledger (then a person looks first). Under the sync
    marker (.datacore/sync-phase) the one door syncs the whole space instead (DIP-0051)."""
    tl = _tl()
    if not tl.is_work_tree(repo):
        return {"synced": [], "refused": f"{repo} is not a git work tree: nothing to sync", "problems": [],
                "warnings": []}
    gs = tl._gitsync()
    if gs.switched(repo) or gs.by_hand(repo):  # by hand: skipped there
        return tl.through_gitsync(repo, online, wait)
    stale = _record_stale_old_writes(repo, writer)
    why = tl.safe_to_sync(repo, online)
    if why:
        return {"synced": [], "refused": why, "problems": [], "warnings": stale}
    try:
        with tl._repo_lock(repo, wait):  # the cycle, the watcher's refresh and the fleet sync never run at once (review S2)
            writers, problems = tl._cycle_locked(repo, online, writer)
    except gs.Busy:  # a running task or another sync holds the space: it is synced after (review 1)
        return {"synced": [], "refused": "", "problems": [],
                "warnings": stale + ["busy: another sync or a running task holds this space"]}
    # The old-ledger writes are a warning: a problem would stop the print and the night's run (verification).
    return {"synced": writers, "refused": "", "problems": problems, "warnings": stale}


def _gitsync():
    import gitsync
    return gitsync


def through_gitsync(repo, online=True, wait=120.0):
    """The one door's outcome in the cycle's shape: held is refused; busy, offline and the like are not."""
    G = _tl()._gitsync()
    r = G.sync_repo(repo, "knowledge", online=online, wait=wait)
    G.report([r], partial=True)
    return {"synced": ["gitsync"] if r["state"] == "synced" else [], "problems": [],
            "refused": r["why"] if r["state"] in ("blocked", "refused") else "",
            "warnings": [f"{r['state']}: {r['why']}"] * (r["state"] not in G.CALM) + r["notes"]}


def _repo_lock(repo, wait=120.0):
    """The one sync lock per repository on this host (gitsync.lock): every syncer and the overnight run take it."""
    return _tl()._gitsync().lock(Path(repo), wait)


def _git_commit_paths(repo, writer, paths, result):
    tl = _tl()
    tl.git(repo, "add", "--", *paths)
    if not tl.git(repo, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode:
        return
    p = tl.git(repo, "commit", "-q", "-m", f"ledger: {writer}", "--", *paths, check=False)
    if p.returncode:
        if tl.has(repo, "HEAD"):
            tl.git(repo, "reset", "-q", "HEAD", "--", *paths, check=False)
        else:
            tl.git(repo, "rm", "--cached", "-q", "-r", "--", *paths, check=False)
        err = " ".join((p.stderr or p.stdout or f"exit {p.returncode}").split())[:250]
        result["refused"].append(f"commit refused for {writer}: {err}")


def _own_commit_paths(repo: Path, own: str, writer: str) -> list[str]:
    tl = _tl()
    paths = [p for p in (own, f"log/{writer}") if (repo / p).exists()]
    view = repo / "org" / "nightshift.org"
    if not view.is_symlink() and view.is_file():
        with view.open("r", encoding="utf-8", errors="replace") as fh:
            if fh.read(64).startswith("# Generated from the ledger"):
                rel = "org/nightshift.org"
                tracked = tl.git(repo, "ls-files", "--error-unmatch", "--", rel, check=False).returncode == 0
                ignored = not tracked and tl.git(repo, "check-ignore", "-q", "--", rel, check=False).returncode == 0
                if not ignored:
                    paths.append(rel)
    return paths


def commit_own(repo, writer, result=None):
    """The commit step of one writer: its own ledger file (rebuilt on its committed copy if a committed line
    changed; never half a line) and its own log folder. Nothing else is touched."""
    tl = _tl()
    repo, own = Path(repo), f"{tl.DIR}/{writer}.jsonl"
    result = result if result is not None else {"refused": []}
    head = "HEAD" if tl.has(repo, "HEAD") else None
    before, now = (tl.tree(repo, head) if head else {}), tl.tree(repo, None)
    if own in now and own in before and not now[own].startswith(tl.complete(before[own])):
        result["refused"].append(f"{own}: an existing line was changed")
        tl.reappend(repo, writer, before.get(own), now.get(own))
    path = repo / own
    if path.exists() and path.read_text() != tl.complete(path.read_text()):
        path.write_text(tl.complete(path.read_text()))  # never commit half a line
    paths = tl._own_commit_paths(repo, own, writer)
    if paths:  # a writer commits its own ledger file, log folder, and generated queue view
        tl._git_commit_paths(repo, writer, paths, result)
    return result


def _set_aside_other_writers(repo, writer, own, before, now, result):
    """Another writer's uncommitted lines are set aside for a person, never committed and never lost
    (owner, 29 November: nothing is discarded). The hourly cycle commits every writer that changed on this
    host first (commit_own), so a writer still active here is never set aside."""
    tl = _tl()
    for problem in tl.check_change(before, now, writer):
        name = problem.split(":")[0]
        if name == own:
            continue  # commit_own rebuilds its own file
        result["refused"].append(problem)
        aside = repo / "ledger-refused" / f"{tl.writer_of(name)}.{tl.sha(now.get(name) or '')[:12]}.jsonl"
        aside.parent.mkdir(exist_ok=True)
        if now.get(name) is not None:
            aside.write_text(now[name])  # kept for a person to decide, never committed
        if name in before:
            (repo / name).write_text(before[name])
        elif (repo / name).exists():
            (repo / name).unlink()  # its lines are safe in ledger-refused/


def _merge_origin_main(repo, writer, own, result):
    tl = _tl()
    seen = tl.tree(repo, "HEAD")
    m = tl.git(repo, "merge", "-q", "--no-edit", "--allow-unrelated-histories", "origin/main", check=False)
    if m.returncode:
        merging = tl.git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0
        if not merging:  # git refused before merging (another writer's uncommitted file): report, never commit
            result["problems"].append("merge refused: " + " ".join((m.stderr or m.stdout).split())[:300])
            return False
        tl.resolve(repo, writer, result)
    result["merged"] = True
    tl.repair_own(repo, writer, seen.get(own), result)
    for name, old in seen.items():  # files only grow: the reader's check
        new = tl.at_rev(repo, "HEAD", name)
        if name != own and (new is None or not new.startswith(tl.complete(old))):
            result["problems"].append(f"{name}: shrank or changed since last seen")
    return True


def _sync_attempt(repo, writer, own, result):
    tl = _tl()
    if tl.git(repo, "fetch", "-q", "origin", check=False).returncode:
        result["problems"].append("fetch failed")
        return True
    has_origin, has_head = tl.has(repo, "origin/main"), tl.has(repo, "HEAD")
    if has_origin and has_head:
        if not _merge_origin_main(repo, writer, own, result):
            return True
    elif has_origin:
        tl.git(repo, "reset", "-q", "--hard", "origin/main")  # nothing local yet
    if not tl.has(repo, "HEAD"):
        return True
    if tl.git(repo, "push", "-q", "origin", "HEAD:main", check=False).returncode == 0:
        result["pushed"] = True
        return True
    return False


def sync(repo, writer, online=True, others=True):
    """Commit your own file, then (when online) merge and push. Returns what happened."""
    tl = _tl()
    repo, own = Path(repo), f"{tl.DIR}/{writer}.jsonl"
    result = {"pushed": False, "merged": False, "repaired": False, "refused": [], "problems": []}
    if not tl.is_work_tree(repo):  # nothing is moved or committed in a folder git does not hold
        result["problems"].append(f"{repo} is not a git work tree")
        return result
    if others:
        head = "HEAD" if tl.has(repo, "HEAD") else None
        before, now = (tl.tree(repo, head) if head else {}), tl.tree(repo, None)
        _set_aside_other_writers(repo, writer, own, before, now, result)
    tl.commit_own(repo, writer, result)
    if not online:
        return result
    for _ in range(3):
        if _sync_attempt(repo, writer, own, result):
            return result
    result["problems"].append("push failed three times")
    return result


def resolve(repo, writer, result):
    """A merge conflict on a ledger file: the published copy wins, and the
    writer's own unpublished events are re-appended after it."""
    tl = _tl()
    names = tl.git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split()
    for name in names:
        if not name.startswith(tl.DIR + "/"):
            tl.git(repo, "merge", "--abort")
            raise RuntimeError(f"conflict outside the ledger: {name}")
        theirs, ours = tl.at_rev(repo, "origin/main", name), tl.at_rev(repo, "HEAD", name)
        if tl.writer_of(name) == writer and tl.edited(ours, theirs, writer):
            tl.reappend(repo, writer, ours, theirs)  # someone edited my file: mine wins
        elif tl.writer_of(name) == writer:
            tl.reappend(repo, writer, theirs, ours)
        else:
            (Path(repo) / name).write_text(theirs or "")
        tl.git(repo, "add", "--", name)
    tl.git(repo, "commit", "-q", "--no-edit")
    result["repaired"] = True


def broken(text, writer):
    return bool(text) and bool(_tl().parse(text, writer)[1])


def edited(mine, published, writer):
    """Did someone other than the writer change lines of its file? Either the
    published chain is broken where mine is not, or the same event (same id,
    same position) has different text. A reset or a fork shows different
    events instead, and is left to the published-copy-wins rule."""
    tl = _tl()
    if not mine or not published or mine == published:
        return False
    if tl.broken(published, writer) and not tl.broken(mine, writer):
        return True
    for a, b in zip(tl.complete(mine).splitlines(), tl.complete(published).splitlines()):
        try:
            same_event = json.loads(a)["id"] == json.loads(b)["id"]
        except (ValueError, KeyError, TypeError):
            return not tl.broken(mine, writer)
        if same_event and a != b:
            return True
    return False


def repair_own(repo, writer, mine, result):
    """After a merge: if someone else edited my own file, my committed copy
    wins; any valid events only the published copy has are re-appended."""
    tl = _tl()
    own = f"{tl.DIR}/{writer}.jsonl"
    current = tl.at_rev(repo, "HEAD", own)
    if not tl.edited(mine, current, writer):
        return
    tl.reappend(repo, writer, mine, current)
    tl.git(repo, "add", "--", own)
    tl.git(repo, "commit", "-q", "-m", f"ledger: {writer} repaired its own file", "--", own)
    result["repaired"] = True
