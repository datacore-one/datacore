"""Space sync, ledger-only fallback push, code-repo updates, and repo dispatch for gitsync."""
import shlex
import sys
from pathlib import Path

from gitsync_ops import facade as _gs


def _classify_incoming_row(repo, base: str, target: str, row: str) -> tuple[str | None, str | None]:
    gs = _gs()
    parts = row.split("\t")
    kind, path = parts[0], parts[-1]
    if gs.git(repo, "cat-file", "-e", f"HEAD:{path}").returncode != 0:
        return None, None
    if kind == "D":
        return path, None
    if kind == "M":  # what the incoming side did to the file: base against theirs
        old = gs.blob(repo, f"{base}:{path}").count(b"\n")
        new = gs.blob(repo, f"{target}:{path}").count(b"\n")
        if old >= gs.LOSS_LINES and new <= old * gs.LOSS_KEEP:
            return None, f"{path} cut from {old} to {new} lines"
    return None, None


def incoming_loss(repo, branch):
    """What the incoming change would remove here, or ''. Moves and files already gone here do not count."""
    gs = _gs()
    target = f"origin/{branch}"
    base = gs.out(repo, "merge-base", "HEAD", target)
    if not base:
        return ""
    r = gs.git(repo, "diff", "--name-status", "-M", base, target)
    if r.returncode:
        return "the incoming changes cannot be listed"
    gone, cut = [], []
    for row in r.stdout.splitlines():
        gone_path, cut_msg = _classify_incoming_row(repo, base, target, row)
        if gone_path:
            gone.append(gone_path)
        if cut_msg:
            cut.append(cut_msg)
    if len(gone) >= gs.LOSS_FILES:
        return f"{len(gone)} files would be deleted here, for example {gone[0]}"
    return cut[0] if cut else ""


def _local_shrink(repo):
    """Return description if any tracked modified file shrank below the loss guard, else ''."""
    gs = _gs()
    for xy, path in gs.status(repo):
        if "M" not in xy:
            continue
        p = Path(repo) / path
        if not p.is_file() or p.is_symlink():
            continue
        try:
            if p.stat().st_size >= gs.MAX_BYTES:
                continue
            new = p.read_bytes().count(b"\n")
        except OSError:
            continue
        old = gs.blob(repo, f"HEAD:{path}").count(b"\n")
        if old >= gs.LOSS_LINES and new <= old * gs.LOSS_KEEP:
            return f"{path} cut from {old} to {new} lines"
    return ""


def _stranded_local_branches(repo, branch, max_age_s=86400):
    """Return non-default local branches with unpushed commits older than max_age_s."""
    gs = _gs()
    r = gs.git(repo, "for-each-ref", "--format=%(refname:short)\t%(committerdate:unix)", "refs/heads/")
    if r.returncode != 0:
        return []
    now, stranded = gs.time.time(), []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or parts[0] == branch:
            continue
        name, ts_raw = parts
        try:
            age = now - int(ts_raw)
        except ValueError:
            continue
        if age < max_age_s:
            continue
        unpushed = int(gs.out(repo, "rev-list", "--count", f"refs/heads/{name}", "--not", "--remotes") or 0)
        if unpushed > 0:
            stranded.append(name)
    return stranded


def _nightshift_lock_busy():
    """Return True if an overnight run currently holds ~/.datacore/state/nightshift-run.lock."""
    gs = _gs()
    lock_path = Path.home() / ".datacore" / "state" / "nightshift-run.lock"
    try:
        with open(lock_path, "r") as fh:
            try:
                gs.fcntl.flock(fh, gs.fcntl.LOCK_SH | gs.fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            gs.fcntl.flock(fh, gs.fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _preflight_space(repo, branch, online):
    gs = _gs()
    from algos.sync_fsm import SyncAction
    decision = gs.plan_sync(repo, branch)
    if decision.action is SyncAction.HOLD_FOR_HUMAN:
        return "blocked", decision.reason, []
    why = gs.unsafe(repo, branch)
    if why:
        return "blocked", why, []
    shrink = gs._local_shrink(repo)
    if shrink:
        return "blocked", f"local shrink held for a person: {shrink}", []
    if not gs.out(repo, "remote", "get-url", "origin"):
        return "current", "single host: no remote, nothing to do", []
    if str(gs.LIB) not in sys.path:
        sys.path.append(str(gs.LIB))
    import ledger_recover
    fork_notes = ledger_recover.recover_history(repo, online=online)[1]
    if fork_notes:
        return "blocked", fork_notes[0], fork_notes
    return None, "", []


def _plan_after_fetch(repo, branch):
    gs = _gs()
    from algos.sync_fsm import SyncAction
    decision = gs.plan_sync(repo, branch, last_synced_tree_oid=gs._read_last_tree(repo))
    if decision.action is SyncAction.HOLD_FOR_HUMAN:
        return "blocked", decision.reason
    if decision.action is SyncAction.NOOP:
        gs._save_last_tree(repo)
        return "noop", decision.reason
    return None, decision.reason


def _push_empty_remote(repo, branch, notes):
    gs = _gs()
    p = gs.push(repo, branch) if gs.has_head(repo) else None  # an empty remote: the first push
    if p is None or p.returncode == 0:
        gs._save_last_tree(repo)
        return ("synced" if p else "current", "first push" if p else "", notes)
    r = gs.network_result(repo, branch, p.stderr, notes)
    return (r["state"], r["why"], r["notes"])


def _fetch_and_plan(repo, branch, moved, notes):
    gs = _gs()
    f = gs.git(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    if f.returncode and "couldn't find remote ref" in f.stderr.lower():
        return gs._push_empty_remote(repo, branch, notes)
    if f.returncode:
        r = gs.network_result(repo, branch, f.stderr, notes)
        return (r["state"], r["why"], r["notes"])
    plan_state, plan_why = gs._plan_after_fetch(repo, branch)
    if plan_state == "blocked":
        return ("blocked", plan_why, notes)
    if plan_state == "noop":
        return ("synced" if moved else "current", "", notes)
    return None


def _check_stranded(repo, branch, outcome):
    gs = _gs()
    if outcome["state"] not in ("synced", "current"):
        return outcome
    stranded = gs._stranded_local_branches(repo, branch)
    if not stranded:
        return outcome
    return gs.res(repo, "blocked", f"local-only branch not on origin: {', '.join(stranded)}",
                  outcome["notes"], committed=outcome["committed"])


def _incoming_loss_message(repo, branch: str, loss: str) -> str:
    gs = _gs()
    return (f"incoming loss held for a person: {loss}; after checking, take it with: "
            f"git -C {shlex.quote(str(repo))} merge origin/{branch} && python3 "
            f"{shlex.quote(str(gs.LIB / 'gitsync.py'))} run --repo {shlex.quote(str(repo))}")


def _merge_origin_into_head(repo, branch, file_task, resolve_ledger, notes):
    gs = _gs()
    if gs.git(repo, "merge-base", "--is-ancestor", f"origin/{branch}", "HEAD").returncode == 0:
        return True, False, ""
    new, more = gs.merged_commit(repo, f"origin/{branch}", file_task, resolve_ledger, branch)
    notes += more
    if not new:
        return False, False, more[-1]
    notes += gs.adopt(repo, gs.out(repo, "rev-parse", "HEAD"), new)
    return True, True, ""


def _sync_space_attempt(repo, branch, file_task, resolve_ledger, moved, notes, make_res):
    gs = _gs()
    early = gs._fetch_and_plan(repo, branch, moved, notes)
    if early is not None:
        return gs._check_stranded(repo, branch, make_res(repo, *early)), moved
    loss = gs.incoming_loss(repo, branch)
    if loss:  # requirement 5: the hold says which command clears it
        return make_res(repo, "blocked", _incoming_loss_message(repo, branch, loss), notes), moved
    ok, adopted, why = _merge_origin_into_head(repo, branch, file_task, resolve_ledger, notes)
    if not ok:
        return make_res(repo, "blocked", why, notes), moved
    moved = moved or adopted
    if not gs.ahead(repo, branch):
        gs._save_last_tree(repo)
        return gs._check_stranded(repo, branch, make_res(repo, "synced" if moved else "current", "", notes)), moved
    p = gs.push(repo, branch)
    if p.returncode == 0:
        gs._save_last_tree(repo)
        return gs._check_stranded(repo, branch, make_res(repo, "synced", "", notes)), moved
    if not gs.rejected(p.stderr):
        return gs.network_result(repo, branch, p.stderr, notes), moved
    return None, moved


def sync_space(repo, file_task, resolve_ledger, online=True):
    gs = _gs()
    n = 0

    def make_res(*a, **k):  # every outcome says how many files it committed
        return gs.res(*a, committed=n, **k)

    branch = gs.default_branch(repo)
    state, why, pre_notes = gs._preflight_space(repo, branch, online)
    if state is not None:
        return make_res(repo, state, why, pre_notes)
    moved, notes = gs.commit_work(repo)
    n = moved
    if not online:
        return make_res(repo, "offline", "not online", notes)
    for _ in range(gs.ATTEMPTS):
        done, moved = _sync_space_attempt(repo, branch, file_task, resolve_ledger, moved, notes, make_res)
        if done is not None:
            return done
    return make_res(repo, "blocked", f"the push was refused {gs.ATTEMPTS} times", notes)


def _is_own_ledger_path(path: str, me: str) -> bool:
    return bool(me) and (path == f"ledger/{me}.jsonl" or path.startswith(f"log/{me}/"))


def _ledger_push_row(repo, target: str, path: str, me: str) -> str:
    gs = _gs()
    f = Path(repo) / path
    if not gs.WHOLE_LINES.match(path) or f.is_symlink() or not f.is_file():
        return ""
    if gs.git(repo, "cat-file", "-e", f"{target}:{path}").returncode and not _is_own_ledger_path(path, me):
        return ""  # review 1: a file the remote no longer has comes back only as this machine's own
    sha = gs.grown(repo, path, target)
    if sha and sha != gs.out(repo, "rev-parse", "-q", "--verify", f"{target}:{path}"):
        return f"100644 {sha}\t{path}\0"
    return ""


def _collect_ledger_rows(repo, target: str) -> list[str]:
    gs = _gs()
    me = gs.own_writer()
    candidates = sorted({p for p in gs.names(repo, "ls-files")} | {p for _, p in gs.status(repo)})
    rows = []
    for path in candidates:
        row = _ledger_push_row(repo, target, path, me)
        if row:
            rows.append(row)
    return rows


def _commit_ledger_rows(repo, target: str, rows: list[str]) -> str:
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        idx = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        gs.git(repo, "read-tree", target, env=idx)
        gs.git(repo, "update-index", "-z", "--index-info", data="".join(rows).encode(), env=idx)
        tree = gs.git(repo, "write-tree", env=idx).stdout.strip()
    return gs.out(repo, "commit-tree", tree, "-p", target, "-m", "sync: the task ledger, while the rest is held")


def push_ledger(repo, branch):
    """The task ledger goes out even when the rest is held (requirement 2): one commit on origin's branch with
    every ledger and log file that grew here by whole lines (one writer each, so they cannot conflict). The
    checkout, its index and HEAD are not touched."""
    gs = _gs()
    target = f"origin/{branch}"
    for _ in range(gs.ATTEMPTS):
        fetched = gs.git(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/{target}").returncode == 0
        if not fetched or gs.git(repo, "rev-parse", "--verify", "-q", target).returncode:
            return []
        rows = _collect_ledger_rows(repo, target)
        if not rows:
            return []
        commit = _commit_ledger_rows(repo, target, rows)
        if commit and gs.git(repo, "push", "-q", "origin", f"{commit}:refs/heads/{branch}").returncode == 0:
            return [f"the task ledger was pushed alone ({len(rows)} file(s)); the rest stays here until it clears"]
    return ["the task ledger could not be pushed alone either"]


def compiles(repo, target):
    """The merged code compiles and the hooks validate, tried in a scratch worktree (owner, 6 December)."""
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        w = Path(tmp) / "w"
        if gs.git(repo, "worktree", "add", "-q", "--detach", str(w), "HEAD").returncode:
            return False
        try:
            ok = gs.git(w, "merge", "-q", "--no-edit", target).returncode == 0
            lib = w / ".datacore" / "lib"
            cmds = ([[sys.executable, "-m", "compileall", "-q", str(lib)]] if lib.is_dir() else []) + (
                [[sys.executable, str(lib / "hooks_composer.py"), "validate"]]
                if (lib / "hooks_composer.py").exists() else []
            )
            for cmd in cmds:
                ok = ok and gs.subprocess.run(cmd, capture_output=True, cwd=w, timeout=600).returncode == 0
            return ok
        finally:
            gs.git(repo, "worktree", "remove", "--force", str(w))
            gs.git(repo, "worktree", "prune")


def only_here(repo):
    """What exists only here in a code repository, for the agent that made it (owner, 6 December)."""
    gs = _gs()
    files = [p for _, p in gs.status(repo)]
    k = int(gs.out(repo, "rev-list", "--count", "--branches", "--not", "--remotes") or 0)
    named = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return ([f"uncommitted here, never committed by the sync: {named}; open a pull request or remove them"]
            if files else []) + ([f"{k} commit(s) here on no remote: push them on a branch for a pull request"]
                                 if k else [])


def _take_updates_preflight(repo, branch: str, remote: str, online: bool):
    gs = _gs()
    staged_why = "something is staged: the update would sweep it in" if gs.out(repo, "diff", "--cached", "--name-only") else ""
    why = gs.unsafe(repo, branch) or staged_why
    if why:
        return "blocked", why
    if not gs.out(repo, "remote", "get-url", remote):
        return "current", "single host: no remote, nothing to do"
    if not online:
        return "offline", "not online"
    return None


def _overlapping_uncommitted(repo, target: str) -> list[str]:
    gs = _gs()
    incoming = set(gs.names(repo, "diff", "--name-only", f"HEAD...{target}"))
    dirty = {p.rstrip("/") for _, p in gs.status(repo)}

    def _already_taken(path: str) -> bool:
        return gs.out(repo, "hash-object", "--", path) == gs.out(repo, "rev-parse", "-q", "--verify", f"{target}:{path}")

    return sorted(p for p in incoming & dirty if not _already_taken(p))  # finding 3


def _apply_update_merge(repo, target: str, behind_count: int, check: bool, notes: list[str]):
    gs = _gs()
    new, why = gs.merged_commit(repo, target)
    if not new:
        return "blocked", why[0], notes
    if check and not gs.compiles(repo, target):
        return "blocked", "the merged core does not compile or its hooks do not validate", notes
    notes += gs.adopt(repo, gs.out(repo, "rev-parse", "HEAD"), new)
    return "synced", f"took {behind_count} commit(s)", notes


def take_updates(repo, remote="origin", online=True, check=False):
    """Merge the remote's default branch when it is safe. (state, why, notes). Never commits work or pushes."""
    gs = _gs()
    branch = gs.default_branch(repo)
    pre = _take_updates_preflight(repo, branch, remote, online)
    if pre is not None:
        return pre[0], pre[1], []
    f = gs.git(repo, "fetch", "-q", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
    if f.returncode:
        why = gs.network_reason(f.stderr)
        return ("offline" if why.startswith("offline") else "unreachable"), why, []
    target = f"{remote}/{branch}"
    notes = gs.only_here(repo) if remote == "origin" else []
    behind_count = int(gs.out(repo, "rev-list", "--count", f"HEAD..{target}") or 0)
    if not behind_count:
        return "current", "", notes
    overlap = _overlapping_uncommitted(repo, target)
    if overlap:
        return "blocked", f"the update changes uncommitted files: {', '.join(overlap[:3])}", notes
    return _apply_update_merge(repo, target, behind_count, check, notes)


def _sync_code_repo(repo, online):
    gs = _gs()
    if gs._nightshift_lock_busy():
        return gs.result(repo, "busy", "overnight run is in progress")
    return gs.result(repo, *gs.take_updates(repo, "origin", online))


def _sync_locked_repo(repo: Path, cat, online: bool, file_task, resolve_ledger):
    gs = _gs()
    if cat == "code":
        return gs._sync_code_repo(repo, online)
    notes = []
    if cat == "agent-personal" and gs.out(repo, "remote", "get-url", "upstream"):
        state, why, _ = gs.take_updates(repo, "upstream", online, check=True)
        if state in ("blocked", "unreachable"):
            notes.append(f"core update not taken: {why}")
    r = gs.sync_space(repo, file_task or gs.file_conflict_task, resolve_ledger or gs.resolve_ledger_files, online)
    if r["state"] == "blocked" and online and gs.out(repo, "remote", "get-url", "origin"):
        notes += gs.push_ledger(repo, gs.default_branch(repo))  # requirement 2
    r["notes"] = notes + r["notes"]
    return r


def sync_repo(repo, category, *, online=True, wait=120.0, file_task=None, resolve_ledger=None):
    """Sync one repository under its lock. A dict: repo, name, state, why, notes."""
    gs = _gs()
    repo = Path(repo)
    if gs.by_hand(repo):
        return gs.result(repo, "by-hand", "synced by hand; no scheduled sync contacts it")
    try:
        with gs.lock(repo, wait):
            return _sync_locked_repo(repo, category, online, file_task, resolve_ledger)
    except gs.Busy:
        return gs.result(repo, "busy", "another sync of this repository is running")
    except Exception as exc:  # noqa: BLE001 -- review 1: a crash is this repository's block, never the caller's
        return gs.result(repo, "blocked", f"crashed: {type(exc).__name__}: {exc}"[:240])
