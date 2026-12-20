#!/usr/bin/env python3
"""The one door for git sync: every repository this machine holds, one at a time (DIP-0051).

    gitsync.py run      [--root DIR] [--repo NAME ...] [--also PATH ...] [--offline] [--person]
    gitsync.py check    [--root DIR] [--also PATH ...]
    gitsync.py switched PATH [--root DIR]     exit 0 when PATH syncs through this door on this machine

Spaces and agents' own repositories: commit what is safe, fetch, merge (never rebase), push, retry a lost
race. Code repositories: take updates only, when safe; never commit or push. One lock per repository per
machine, in its git folder; the operating system releases it when the process dies.
"""
import argparse
import fcntl
import hashlib  # noqa: F401
import json
import os
import re
import shlex  # noqa: F401
import shutil  # noqa: F401
import socket  # noqa: F401
import subprocess
import sys
import tempfile  # noqa: F401
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

LIB = Path(os.path.abspath(__file__)).parent  # the core library this file lives in
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import gitsync_ops as _ops  # noqa: E402
from gitsync_ops.merge import (  # noqa: E402, F401
    _co_modified_org_files,
    _conflict_side_text,
    _has_duplicate_ids,
    _is_semantic_org,
    _load_regular_org_blobs,
    _merge_one_org_blob,
    _merge_org_into_tree,
    _org_entry,
    _record_org_conflict,
    _settle_org,
    _write_tree_updates,
    adopt,
    carry_over,
    current,
    inbox_merge,
    joined,
    live_merge,
    merge,
    merged_commit,
    settle,
    swap,
    version,
)
from gitsync_ops.report import (  # noqa: E402, F401
    _report,
    _write_sync_status,
    report,
    run,
    send_alert,
)
from gitsync_ops.sync import (  # noqa: E402, F401
    _check_stranded,
    _fetch_and_plan,
    _local_shrink,
    _nightshift_lock_busy,
    _plan_after_fetch,
    _preflight_space,
    _push_empty_remote,
    _stranded_local_branches,
    _sync_code_repo,
    compiles,
    incoming_loss,
    only_here,
    push_ledger,
    sync_repo,
    sync_space,
    take_updates,
)

_ops.bind(__name__, sys.modules.get(__name__), globals())

MAX_BYTES = 50 * 1024 * 1024        # never shared (GitHub refuses 100 MB; one 100 MB file blocked every push)
ATTEMPTS = 3                        # a lost push race is retried this often
LOSS_FILES, LOSS_LINES, LOSS_KEEP = 10, 50, 0.2
LEDGER = re.compile(r"^ledger/[^/]+\.jsonl$")
WHOLE_LINES = re.compile(r"^(ledger/[^/]+|log/.+)\.jsonl$")
NET = {"GIT_SSH_COMMAND": "ssh -o ConnectTimeout=5 -o BatchMode=yes", "GIT_TERMINAL_PROMPT": "0",
       "GIT_LITERAL_PATHSPECS": "1"}  # a file named [a].md is that file, not a pattern
CALM = {"synced", "current", "busy"}  # every other state is reported, once
FAILURE_STATES = frozenset({"blocked", "offline", "unreachable", "refused"})
COMPOSED_CONTEXT_NAMES = frozenset({"CLAUDE.MD", "AGENTS.MD", "GEMINI.MD"})
NETWORK = ("could not resolve", "timed out", "connection refused", "network is", "no route to host", "host is down",
           "connection reset", "connection closed", "temporary failure", "could not connect", "unable to access",
           "hung up", "early eof", "rpc failed", "undefined error")
_ACCESS_DENIED = ("permission denied", "authentication failed", "error: 403", "error: 401")
_MISSING_REMOTE = ("repository not found", "does not appear to be a git repository")
ALERT_AGAIN = timedelta(hours=24)   # a refusal that lasts is alerted again once a day (owner, 13 December)
MARKER = Path(".datacore") / "sync-phase"  # `gitsync` in a space (or the root, for code repositories); `manual`: by hand
_HELD = threading.local()


class Busy(TimeoutError):
    pass


def git(repo, *args, data=None, timeout=600, env=None):
    """Run git; never raises on a git failure. `data` (bytes) goes to stdin and stdout stays bytes."""
    return subprocess.run(["git", "-C", str(repo), "-c", "core.quotePath=false", *args], input=data, capture_output=True, timeout=timeout,
                          text=data is None, env={**os.environ, **NET, **(env or {})})


def out(repo, *args):
    r = git(repo, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def names(repo, *args):
    """The paths a git listing prints, whatever characters they hold."""
    return [p for p in git(repo, *args, "-z").stdout.split("\0") if p]


def lock_file(repo):
    common = out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        raise RuntimeError(f"{repo} is not a git repository")
    return Path(common) / "datacore-sync.lock"


def held(repo):
    """True while this thread holds the repository's sync lock."""
    return lock_file(repo) in getattr(_HELD, "files", set())


@contextmanager
def lock(repo, wait=120.0):
    """The repository's sync lock, shared by every checkout and worktree of it on this machine. Every syncer
    takes it, and the overnight run holds it while a task runs (requirement 3). Re-entrant in one thread."""
    path, files = lock_file(repo), _HELD.__dict__.setdefault("files", set())
    if path in files:
        yield
        return
    with open(path, "a") as fh:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy(str(repo)) from None
                time.sleep(0.2)
        files.add(path)
        try:
            yield
        finally:
            files.discard(path)
            fcntl.flock(fh, fcntl.LOCK_UN)


def result(repo, state, why="", notes=(), committed=0):
    return {"repo": str(repo), "name": Path(repo).name, "state": state, "why": why, "notes": list(notes),
            "committed": committed}


res = result


def _known_network_error(lower: str) -> str:
    if any(token in lower for token in _ACCESS_DENIED):
        return "access denied"
    if "host key verification failed" in lower:
        return "host key not trusted"
    if any(token in lower for token in _MISSING_REMOTE) or re.search(r"repository '[^']*' not found", lower):
        return "remote repository missing"
    return ""


def _is_remote_refusal(lower: str) -> bool:
    return ("hook" in lower or "failed to push some refs" in lower) and not any(n in lower for n in NETWORK)


def _extract_error_summary(err: str, refused: bool) -> str:
    lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
    fallback = lines[-1] if lines else ""
    said = next((line for line in lines if line.startswith(("fatal:", "error:"))), fallback)
    raw = " ".join(lines[-3:]) if refused else said
    return re.sub(r"(://)[^/@\s]*@", r"\1***@", raw)[:200]


def network_reason(err):
    lower = (err or "").lower()
    known = _known_network_error(lower)
    if known:
        return known
    refused = _is_remote_refusal(lower)
    said = _extract_error_summary(err, refused)
    return ("refused: " if refused else "offline: ") + said  # only a positive refusal is one (reviews 1 and 2)


def is_offline(err):
    return network_reason(err).startswith("offline")


def push(repo, branch):
    return git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")


def rejected(err):
    e = (err or "").lower()
    return any(s in e for s in ("rejected", "fetch first", "non-fast-forward", "not an ancestor"))


def network_result(repo, branch, err, notes):
    why = network_reason(err)
    if why.startswith("offline"):
        return result(repo, "offline", why, notes)
    waiting = ahead(repo, branch) or status(repo)
    return result(repo, "blocked" if waiting else "unreachable", why, notes)


def default_branch(repo):
    ref = out(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return ref.split("/", 1)[1] if ref.startswith("origin/") else "main"


def unsafe(repo, branch):
    """Why nothing may be committed, merged or pulled here; '' when it is safe."""
    gd = Path(out(repo, "rev-parse", "--path-format=absolute", "--git-dir"))
    for name, what in (("MERGE_HEAD", "a merge"), ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase"),
                       ("CHERRY_PICK_HEAD", "a cherry-pick"), ("REVERT_HEAD", "a revert")):
        if (gd / name).exists():
            return f"{what} is in progress: finish or abort it by hand"
    head = out(repo, "symbolic-ref", "-q", "--short", "HEAD")
    if not head:
        return "HEAD is detached"
    if head != branch:
        return f"on branch {head}, not {branch}"
    return "unmerged files" if out(repo, "diff", "--name-only", "--diff-filter=U") else ""


def has_head(repo):
    return git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode == 0


def ahead(repo, branch):
    ref = f"origin/{branch}"
    known = git(repo, "rev-parse", "--verify", "-q", ref).returncode == 0
    n = out(repo, "rev-list", "--count", f"{ref}..HEAD" if known else "HEAD")
    return int(n or 0) if has_head(repo) else 0


def behind(repo, branch):
    ref = f"origin/{branch}"
    if git(repo, "rev-parse", "--verify", "-q", ref).returncode != 0 or not has_head(repo):
        return 0
    return int(out(repo, "rev-list", "--count", f"HEAD..{ref}") or 0)


def tree_oid(repo):
    """Return Git's Merkle root tree OID for HEAD (empty string if unborn)."""
    return out(repo, "rev-parse", "HEAD^{tree}") if has_head(repo) else ""


def plan_sync(repo, branch, last_synced_tree_oid=""):
    """Pure 6-state Sync FSM decision with O(1) Merkle tree-OID short-circuit."""
    from algos.sync_fsm import SyncInput, decide_sync

    entries = status(repo)
    conflicted = any(xy in ("UU", "AA", "DD", "AU", "UA", "DU", "UD") for xy, _ in entries)
    inp = SyncInput(
        ahead=ahead(repo, branch),
        behind=behind(repo, branch),
        dirty=bool(entries),
        conflicted=conflicted,
        head_tree_oid=tree_oid(repo),
        last_synced_tree_oid=last_synced_tree_oid,
    )
    return decide_sync(inp)


def status(repo):
    """(xy, path) for every change, untracked files included; a rename gives its new path."""
    fields, rows = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.split("\0"), []
    it = iter(fields)
    for f in it:
        if len(f) > 3:
            rows.append((f[:2], f[3:]))
            if f[0] in "RC":
                next(it, None)
    return rows


def _is_private_composed(p: Path, data: bytes) -> bool:
    if p.name.upper() not in COMPOSED_CONTEXT_NAMES:
        return False
    return b"<!-- AUTO-GENERATED" in data[:4000] and b"Layer: LOCAL" in data


def _hold_file(p: Path) -> str:
    try:  # a file can vanish or be unreadable between the listing and here (reviews 1 and 2)
        if p.stat().st_size >= MAX_BYTES:
            return "too large to share (50 MB or more)"
        data = p.read_bytes()
    except OSError as exc:
        return f"cannot be read here ({exc.strerror})"
    if _is_private_composed(p, data):
        return "private (composed local layer)"
    if re.search(rb"^<{7}( |$)", data, re.M) and re.search(rb"^>{7}( |$)", data, re.M):
        return "conflict markers"
    return ""


def _is_submodule_path(repo, path: str, p: Path) -> bool:
    return path.endswith("/") or (p / ".git").exists() or out(repo, "ls-files", "-s", "--", path).startswith("160000")


def hold(repo, xy, path):
    """Why this change is never committed by the sync; '' to commit it."""
    p = Path(repo) / path
    if "D" in xy and not p.exists():
        return "a deletion"
    if "U" in xy or xy in ("AA", "DD"):
        return "unmerged"
    if ".local." in p.name:
        return "private (local layer)"
    if _is_submodule_path(repo, path, p):
        return "a submodule pointer"
    return _hold_file(p) if p.is_file() else ""


def stage(repo, path):
    """Stage one path. A ledger or log file: only its whole lines, and only when it grew; the file stays."""
    if not WHOLE_LINES.match(path):
        return "" if git(repo, "add", "--", path).returncode == 0 else "could not be staged"
    sha = grown(repo, path, "HEAD")
    if not sha:
        return "an existing line was changed"
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{sha},{path}")  # always: the index may be stale
    return ""


def grown(repo, path, against):
    """The stored object of `path`'s whole lines here, or '' when they do not extend `against`'s copy."""
    data = (Path(repo) / path).read_bytes()
    whole = data[: data.rfind(b"\n") + 1]
    if not whole.startswith(git(repo, "show", f"{against}:{path}", data=b"").stdout):
        return ""
    return git(repo, "hash-object", "-w", "--stdin", data=whole).stdout.decode().strip()


def unstage(repo, paths):
    if has_head(repo):
        git(repo, "restore", "--staged", "--", *paths)
    else:
        git(repo, "rm", "-q", "-r", "--cached", "--", *paths)


def _stage_safe_changes(repo) -> list[str]:
    notes = []
    for xy, path in status(repo):
        why = hold(repo, xy, path) or stage(repo, path)
        if why:
            notes.append(f"{path}: {why}, not committed")
            if xy[0] not in " ?":
                unstage(repo, [path])  # held back means held back, staged or not; the file itself is untouched
    return notes


def _commit_paths_individually(repo, staged: list[str], msg: list[str]) -> tuple[int, list[str]]:
    unstage(repo, staged)  # the hook refused: one path at a time, so only the refused files stay out
    done, notes = 0, []
    for path in staged:
        stage(repo, path)
        c = git(repo, "commit", *msg)
        if c.returncode:
            unstage(repo, [path])
            said = next((line for line in (c.stderr + c.stdout).splitlines() if line.strip()), "no reason given")
            notes.append(f"{path}: refused by the commit hook ({said.strip()[:160]}), not committed")
        done += c.returncode == 0
    return done, notes


def commit_work(repo):
    """Commit every safe change. (files committed, notes). A refused commit is retried path by path."""
    notes = _stage_safe_changes(repo)
    staged = names(repo, "diff", "--cached", "--name-only", "--no-renames")
    if not staged:
        return 0, notes
    msg = ["-q", "-m", "sync: commit this machine's work before merging"]
    if git(repo, "commit", *msg).returncode == 0:
        return len(staged), notes
    done, hook_notes = _commit_paths_individually(repo, staged, msg)
    return done, notes + hook_notes


def blob(repo, spec):
    return git(repo, "show", spec, data=b"").stdout


def _last_tree_path(repo):
    gd = out(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    return Path(gd) / "datacore-last-synced-tree" if gd else None


def _read_last_tree(repo):
    p = _last_tree_path(repo)
    try:
        return p.read_text(encoding="utf-8").strip() if p and p.is_file() else ""
    except OSError:
        return ""


def _save_last_tree(repo):
    p = _last_tree_path(repo)
    oid = tree_oid(repo)
    if p is not None and oid:
        with suppress(OSError):
            p.write_text(oid + "\n", encoding="utf-8")


def ledger_module():
    if str(LIB) not in sys.path:
        sys.path.append(str(LIB))
    import taskledger
    return taskledger


def own_writer():
    try:
        return ledger_module().writer_here()
    except Exception:  # noqa: BLE001 -- no declared writer: only files the remote already has go out
        return ""


def file_conflict_task(repo, title, key):
    """One task per conflict, through the task ledger's door; a key already open adds nothing."""
    try:
        ledger_mod = ledger_module()
    except ImportError:
        return
    if ledger_mod.switched(repo):
        due = (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat()
        ledger_mod.Ledger(repo, ledger_mod.writer_here()).ensure(title, f"conflict:{key}", deadline=due)


def resolve_ledger_files(repo, paths):
    """DIP-0034 §6: the published copy wins; this writer's own unpublished events are added again after it."""
    ledger_mod = ledger_module()
    me = ledger_mod.writer_here()
    for p in paths:
        theirs, ours = ledger_mod.at_rev(repo, "MERGE_HEAD", p), ledger_mod.at_rev(repo, "HEAD", p)
        if ledger_mod.writer_of(p) == me:
            ledger_mod.reappend(repo, me, theirs, ours)
        else:
            (Path(repo) / p).write_text(theirs or "")
        git(repo, "add", "--", p)


def registry(root):
    p = Path(root) / ".datacore" / "registry" / "repositories.yaml"
    if not p.exists():
        return {}
    import yaml
    return (yaml.safe_load(p.read_text()) or {}).get("repositories") or {}


def _registry_key(path: Path, root: Path) -> str:
    if path == root:
        return "<root>"
    return str(path.relative_to(root)) if root in path.parents else path.name


def _entry_by_origin_name(path: Path, reg: dict):
    origin_url = out(path, "remote", "get-url", "origin").rstrip("/")
    name = re.sub(r"\.git$", "", origin_url.split("/")[-1])
    if not name:
        return None
    for entry in reg.values():
        if isinstance(entry, dict) and entry.get("repo") == name:
            return entry
    return None


def category(path, root, reg):
    path, root = Path(path), Path(root)
    entry = reg.get(_registry_key(path, root))
    if not entry:  # folder names differ by machine; the remote's name does not
        entry = _entry_by_origin_name(path, reg)
    if not entry and path.parent == root and (path / ".datacore" / "config.yaml").exists():
        entry = {"category": "knowledge"}  # a space registers itself by its marker
    return entry.get("category") if isinstance(entry, dict) else None


def repositories(root, also=()):
    root, reg = Path(root), registry(root)
    places = [root, *sorted(p for p in root.glob("*") if not p.name.startswith(".")),
              *sorted(root.glob(".datacore/modules/*")), *map(Path, also)]
    return [(p, category(p, root, reg)) for p in places
            if not p.is_symlink() and p.is_dir() and (p / ".git").exists()]


def state_dir():
    return Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")


def off_here():  # this machine's own off switch, written when its daily comparison finds an unexplained difference
    return state_dir() / "gitsync-off"


def switched(repo, root=None, cat=None):
    """True when `repo` syncs through this door on this machine: a space (or an agent's own repository) by its
    own marker, a code repository by the root's; never while this machine's off switch exists. The one place
    the switch is read."""
    repo, root = Path(repo), Path(root or os.environ.get("DATACORE_ROOT") or Path.home() / "Data")
    cat = cat or (category(repo, root, registry(root)) if (repo / ".git").exists() else None)
    if not cat:
        return False
    owner = root if cat == "code" else repo
    try:
        return (owner / MARKER).read_text().strip() == "gitsync" and not off_here().exists()
    except OSError:
        return False


def by_hand(repo, root=None):
    """True when the nearest marker, the repository's own or that of a folder it sits in below the Data root, says
    `manual`: a person syncs it, no scheduled sync contacts its remote (owner, 15 December 2026: a space whose
    server is reachable only from a network agents may not use). The root's own marker is for code repositories."""
    root = Path(root or os.environ.get("DATACORE_ROOT") or Path.home() / "Data").absolute()
    here = Path(repo).absolute()
    for place in (here, *(p for p in here.parents if root in p.parents)):
        with suppress(OSError):
            return (place / MARKER).read_text().strip().lower() == "manual"
    return False


def check_repo(repo, category):
    """Read-only: can this checkout take updates, and what exists only here."""
    branch = default_branch(repo)
    why = unsafe(repo, branch) or ("something is staged" if out(repo, "diff", "--cached", "--name-only") else "")
    return {"repo": str(repo), "category": category, "branch": out(repo, "symbolic-ref", "-q", "--short", "HEAD"),
            "can_update": not why, "why": why, "uncommitted": len(status(repo)),
            "unpushed": int(out(repo, "rev-list", "--count", "--branches", "--not", "--remotes") or 0)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sync.py", description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("run", "check", "switched"))
    ap.add_argument("path", nargs="?")
    ap.add_argument("--root", default=os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
    ap.add_argument("--repo", action="append", default=[])
    ap.add_argument("--also", action="append", default=[])
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--person", action="store_true", help="a person's machine: side branches are notes")
    a = ap.parse_args(argv)
    if a.command == "switched":
        return 0 if a.path and switched(Path(a.path).expanduser(), a.root) else 1
    if a.command == "check":
        for path, cat in repositories(a.root, a.also):
            print(json.dumps(check_repo(path, cat)))
        return 0
    return run(a.root, a.repo, a.also, online=not a.offline, person=a.person)


if __name__ == "__main__":
    import gitsync as _self
    raise SystemExit(_self.main())
