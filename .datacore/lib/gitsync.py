#!/usr/bin/env python3
"""The one door for git sync: every repository this machine holds, one at a time (DIP-0051).

    gitsync.py run      [--root DIR] [--repo NAME ...] [--also PATH ...] [--offline] [--person]
    gitsync.py check    [--root DIR] [--also PATH ...]
    gitsync.py switched PATH [--root DIR]     exit 0 when PATH syncs through this door on this machine

Spaces and agents' own repositories: commit what is safe, fetch, merge (never rebase), push, retry a lost
race. Code repositories: take updates only, when safe; never commit or push. One lock per repository per
machine, in its git folder; the operating system releases it when the process dies.
"""
import argparse, fcntl, hashlib, json, os, re, shlex, shutil, socket, subprocess, sys, tempfile, threading, time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_BYTES = 50 * 1024 * 1024        # never shared (GitHub refuses 100 MB; one 100 MB file blocked every push)
ATTEMPTS = 3                        # a lost push race is retried this often
LOSS_FILES, LOSS_LINES, LOSS_KEEP = 10, 50, 0.2
LEDGER = re.compile(r"^ledger/[^/]+\.jsonl$")
WHOLE_LINES = re.compile(r"^(ledger/[^/]+|log/.+)\.jsonl$")
NET = {"GIT_SSH_COMMAND": "ssh -o ConnectTimeout=5 -o BatchMode=yes", "GIT_TERMINAL_PROMPT": "0",
       "GIT_LITERAL_PATHSPECS": "1"}  # a file named [a].md is that file, not a pattern
CALM = {"synced", "current", "busy"}  # every other state is reported, once
FAILURE_STATES = frozenset({"blocked", "offline", "unreachable", "refused"})
COMPOSED_CONTEXT_NAMES = frozenset({"CLAUDE.md", "AGENTS.md", "GEMINI.md"})
NETWORK = ("could not resolve", "timed out", "connection refused", "network is", "no route to host", "host is down",
           "connection reset", "connection closed", "temporary failure", "could not connect", "unable to access",
           "hung up", "early eof", "rpc failed", "undefined error")
ALERT_AGAIN = timedelta(hours=24)   # a refusal that lasts is alerted again once a day (owner, 13 December)
LIB = Path(os.path.abspath(__file__)).parent  # the core library this file lives in
if str(LIB) not in sys.path:
    sys.path.append(str(LIB))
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


def network_reason(err):
    e = (err or "").lower()
    if "permission denied" in e or "authentication failed" in e or "error: 403" in e or "error: 401" in e:
        return "access denied"
    if "host key verification failed" in e:
        return "host key not trusted"
    if "repository not found" in e or re.search(r"repository '[^']*' not found", e) \
            or "does not appear to be a git repository" in e:
        return "remote repository missing"
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    said = next((l for l in lines if l.startswith(("fatal:", "error:"))), lines[-1] if lines else "")
    refused = ("hook" in e or "failed to push some refs" in e) and not any(n in e for n in NETWORK)
    said = re.sub(r"(://)[^/@\s]*@", r"\1***@", " ".join(lines[-3:]) if refused else said)[:200]
    return ("refused: " if refused else "offline: ") + said  # only a positive refusal is one (reviews 1 and 2)


def is_offline(err):
    return network_reason(err).startswith("offline")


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
    if p.name not in COMPOSED_CONTEXT_NAMES:
        return False
    head = data[:4000]
    return b"<!-- AUTO-GENERATED" in head and b"Layer: LOCAL" in head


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


def hold(repo, xy, path):
    """Why this change is never committed by the sync; '' to commit it."""
    p = Path(repo) / path
    if "D" in xy and not p.exists():
        return "a deletion"
    if "U" in xy or xy in ("AA", "DD"):
        return "unmerged"
    if ".local." in p.name:
        return "private (local layer)"
    if path.endswith("/") or (p / ".git").exists() or out(repo, "ls-files", "-s", "--", path).startswith("160000"):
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


def commit_work(repo):
    """Commit every safe change. (files committed, notes). A refused commit is retried path by path."""
    notes = []
    for xy, path in status(repo):
        why = hold(repo, xy, path) or stage(repo, path)
        if why:
            notes.append(f"{path}: {why}, not committed")
            if xy[0] not in " ?":
                unstage(repo, [path])  # held back means held back, staged or not; the file itself is untouched
    staged = names(repo, "diff", "--cached", "--name-only", "--no-renames")
    if not staged:
        return 0, notes
    msg = ["-q", "-m", "sync: commit this machine's work before merging"]
    if git(repo, "commit", *msg).returncode == 0:
        return len(staged), notes
    unstage(repo, staged)  # the hook refused: one path at a time, so only the refused files stay out
    done = 0
    for path in staged:
        stage(repo, path)
        c = git(repo, "commit", *msg)
        if c.returncode:
            unstage(repo, [path])
            said = next((l for l in (c.stderr + c.stdout).splitlines() if l.strip()), "no reason given")
            notes.append(f"{path}: refused by the commit hook ({said.strip()[:160]}), not committed")
        done += c.returncode == 0
    return done, notes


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


def _conflict_side_text(val):
    cleaned = " ".join(str(val or "").splitlines()).strip()
    return cleaned[:80] if cleaned else "deleted"


def _has_duplicate_ids(text: str) -> bool:
    seen: set[str] = set()
    in_props = False
    for line in text.splitlines():
        s = line.strip()
        if s == ":PROPERTIES:":
            in_props = True
        elif s == ":END:":
            in_props = False
        elif in_props and s.startswith(":ID:"):
            val = s[4:].strip()
            if val in seen:
                return True
            if val:
                seen.add(val)
    return False


def _org_entry(repo, rev, path) -> tuple[str | None, str | None, bytes | None]:
    """Return (mode, oid, content) for a git tree entry, or (None, None, None) if absent."""
    p = git(repo, "ls-tree", rev, "--", path)
    if p.returncode != 0 or not p.stdout.strip():
        return None, None, None
    header = p.stdout.splitlines()[0].split("\t", 1)[0].split()
    if len(header) < 3 or header[1] != "blob":
        return None, None, None
    return header[0], header[2], blob(repo, header[2])


def _write_tree_updates(repo, tree, updates) -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        idx = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if git(repo, "read-tree", tree, env=idx).returncode != 0:
            return None
        if git(repo, "update-index", "-z", "--index-info", data="".join(updates).encode(), env=idx).returncode != 0:
            return None
        wt = git(repo, "write-tree", env=idx)
        return wt.stdout.strip() if wt.returncode == 0 and wt.stdout.strip() else None


def _co_modified_org_files(repo, base, theirs):
    if not base:
        return []
    ours_org = {p for p in names(repo, "diff", "--name-only", base, "HEAD") if p.endswith(".org") and Path(p).name != "inbox.org"}
    theirs_org = {p for p in names(repo, "diff", "--name-only", base, theirs) if p.endswith(".org") and Path(p).name != "inbox.org"}
    return sorted(ours_org & theirs_org)


def _record_org_conflict(repo, path, how, o_oid, t_oid, theirs, file_task) -> str:
    if how.startswith("kept this host's copy"):
        short_t = out(repo, "rev-parse", "--short", theirs)
        how = (f"the other side was dropped, this machine's copy kept; theirs is in history at "
               f"{short_t}: check it and file a follow-up")
    key = hashlib.sha256(f"{path}{o_oid}{t_oid}".encode()).hexdigest()[:12]
    file_task(repo, f"Check the sync conflict settled in {Path(repo).name}/{path} ({how})", key)
    return f"{path}: conflict settled ({how})"


def _load_regular_org_blobs(repo, base, theirs, path):
    _, _, b_blob = _org_entry(repo, base, path)
    o_mode, o_oid, o_blob = _org_entry(repo, "HEAD", path)
    t_mode, t_oid, t_blob = _org_entry(repo, theirs, path)
    regular = ("100644", "100755")
    if o_blob is None or t_blob is None or o_mode not in regular or t_mode not in regular:
        return None
    b_bytes = b_blob if b_blob is not None else b""
    if any(b"\0" in x for x in (b_bytes, o_blob, t_blob)):
        return None
    return o_mode, o_oid, t_oid, b_bytes, o_blob, t_blob


def _merge_one_org_blob(repo, base, theirs, path, file_task):
    loaded = _load_regular_org_blobs(repo, base, theirs, path)
    if loaded is None:
        return "", "", "", False
    o_mode, o_oid, t_oid, b_bytes, o_blob, t_blob = loaded
    with suppress(ImportError, UnicodeDecodeError):
        merged, how, person = _settle_org(repo, b_bytes, o_blob, t_blob, theirs_ref=theirs)
        if person and file_task is None:
            return "", "", "", True
        ho = git(repo, "hash-object", "-w", "--stdin", data=merged)
        sha = ho.stdout.decode().strip() if ho.returncode == 0 else ""
        if not sha:
            return "", "", "", False
        note = _record_org_conflict(repo, path, how, o_oid, t_oid, theirs, file_task) if person else ""
        return o_mode, sha, note, False
    return "", "", "", False


def _merge_org_into_tree(repo, base, theirs, tree, org_paths, file_task):
    """Apply semantic Org AST merges for co-modified .org files even when line-based git merge succeeded (SYN-14)."""
    notes, updates = [], []
    for path in org_paths:
        mode, sha, note, refused = _merge_one_org_blob(repo, base, theirs, path, file_task)
        if refused:
            return None, ["the update would conflict with local commits"]
        if sha:
            updates.append(f"{mode} {sha}\t{path}\0")
        if note:
            notes.append(note)
    if not updates:
        return tree, notes
    new_tree = _write_tree_updates(repo, tree, updates)
    return (new_tree, notes) if new_tree else (None, ["failed to update merged git tree for org files"])


def _settle_org(repo, base, ours, theirs, theirs_ref="MERGE_HEAD"):
    """3-way semantic Org AST merge via algos.org_tree_merge (SYN-14)."""
    if str(LIB) not in sys.path:
        sys.path.append(str(LIB))
    from algos.org_tree_merge import merge_org_trees
    o_txt, t_txt = ours.decode(), theirs.decode()
    if _has_duplicate_ids(t_txt) or _has_duplicate_ids(o_txt):
        return ours, "kept this host's copy", True
    merged_text, conflicts = merge_org_trees(base.decode(), o_txt, t_txt)
    if not conflicts:
        return merged_text.encode(), "merged org tree by :ID:", False
    details = "; ".join(
        f"{c.node_id}.{c.field}: ours={_conflict_side_text(c.ours)!r} vs theirs={_conflict_side_text(c.theirs)!r}"
        for c in conflicts[:3]
    )
    refs = f" [ours={out(repo, 'rev-parse', 'HEAD')} theirs={out(repo, 'rev-parse', theirs_ref)}]"
    return merged_text.encode(), f"org merge conflict ({details}){refs}", True


def _is_semantic_org(path: str, binary: bool) -> bool:
    return not binary and path.endswith(".org") and Path(path).name != "inbox.org"


def settle(repo, path, file_task):
    """Settle one conflicted path in place (owner, 30 September): org by task id, text joined, the
    surviving edit where one side deleted, this machine's copy for a binary. One task when a person is needed."""
    stages = {}
    for line in out(repo, "ls-files", "-u", "--", path).splitlines():
        meta = line.split("\t")[0].split()
        stages[int(meta[2])] = meta[1]
    person = True
    if 2 in stages and 3 in stages:
        ours, theirs = blob(repo, stages[2]), blob(repo, stages[3])
        base = blob(repo, stages[1]) if 1 in stages else b""
        binary = any(b"\0" in x for x in (ours, theirs, base))
        merged = None
        if Path(path).name == "inbox.org" and not binary:  # requirement 4: never bring back a processed entry
            with suppress(UnicodeDecodeError):
                m = inbox_merge(base.decode(), ours.decode(), theirs.decode())
                if m is not None:
                    merged, how, person = m.encode(), "the published inbox plus this machine's new entries", False
        if merged is None and _is_semantic_org(path, binary):
            with suppress(ImportError, UnicodeDecodeError):
                merged, how, person = _settle_org(repo, base, ours, theirs)
        if binary or path.endswith(".json"):  # joined, it would not be JSON any more
            merged, how = ours, "kept this host's copy"
        elif merged is None:
            with tempfile.TemporaryDirectory() as tmp:
                files = [Path(tmp) / n for n in ("ours", "base", "theirs")]
                for f, d in zip(files, (ours, base, theirs)):
                    f.write_bytes(d)
                merged, how = git(repo, "merge-file", "-p", "--union", *map(str, files), data=b"").stdout, "both sides kept"
                person = person and not WHOLE_LINES.match(path)  # appended lines, both kept: nothing to check
    elif 1 in stages and (2 in stages or 3 in stages):
        merged, how = blob(repo, stages.get(2) or stages[3]), "kept the surviving edit"
    else:
        raise RuntimeError(f"{path}: one side added or moved it; a person must settle it")
    (Path(repo) / path).write_bytes(merged)
    git(repo, "add", "--", path)
    if how.startswith("kept this host's copy"):  # owner, 6 December: drop the other side, and say where it is
        how = (f"the other side was dropped, this machine's copy kept; theirs is in history at "
               f"{out(repo, 'rev-parse', '--short', 'MERGE_HEAD')}: check it and file a follow-up")
    if person:
        key = hashlib.sha256(f"{path}{stages.get(2)}{stages.get(3)}".encode()).hexdigest()[:12]
        file_task(repo, f"Check the sync conflict settled in {{repo}}/{path} ({how})", key)
    return f"{path}: conflict settled ({how})"


def inbox_merge(base, ours, theirs):
    """When this machine only added inbox entries, the published inbox plus those entries; else None (owner,
    13 December: a processed entry, removed on the other side, never comes back). Entries are split and keyed
    on :ID: by the org merge's own splitter."""
    sys.path.append(str(LIB))
    from org_union_merge import split
    (pre_b, b), (pre_o, o) = split(base), split(ours)
    if pre_o != pre_b or not {blk for _, blk in b} <= {blk for _, blk in o}:
        return None
    published = {i or blk for i, blk in split(theirs)[1]}
    added = [blk if blk.endswith("\n") else blk + "\n" for i, blk in o if blk not in {x for _, x in b}
             and (i or blk) not in published]
    return theirs + ("\n" if theirs and not theirs.endswith("\n") else "") + "".join(added)


def merge(repo, branch, file_task, resolve_ledger):
    """Merge origin's branch in a checkout nobody writes in. (ok, notes); on failure nothing is half-merged."""
    m = git(repo, "merge", "-q", "--no-edit", f"origin/{branch}")
    if m.returncode == 0:
        return True, []
    conflicted = names(repo, "diff", "--name-only", "--diff-filter=U")
    notes = []
    try:
        if not conflicted:
            raise RuntimeError("git refused the merge: " + " ".join((m.stderr or m.stdout).split())[:300])
        ledger = [p for p in conflicted if LEDGER.match(p)]
        if ledger:
            resolve_ledger(repo, ledger)
            notes.append(f"{', '.join(ledger)}: settled by the task ledger's rule")
        notes += [settle(repo, p, file_task) for p in conflicted if p not in ledger]
        if out(repo, "diff", "--name-only", "--diff-filter=U"):
            raise RuntimeError("files are still unmerged")
        c = git(repo, "commit", "-q", "--no-edit")
        if c.returncode:
            raise RuntimeError("the merge commit was refused: " + (c.stderr or c.stdout).strip()[:200])
        return True, notes
    except Exception as exc:  # noqa: BLE001 -- any failure leaves the local commit as it was
        if Path(out(repo, "rev-parse", "--path-format=absolute", "--git-dir"), "MERGE_HEAD").exists():
            git(repo, "merge", "--abort")
        return False, notes + [f"merge not made, waiting for a person: {exc}"]


def merged_commit(repo, theirs, file_task=None, resolve_ledger=None, branch="main"):
    """The merge of HEAD and `theirs`, made without touching the live files (finding 1: a merge that git
    refused still rewrote a writer's file). (commit or None, notes). Conflicts are settled in a scratch
    worktree; without file_task a conflict is refused."""
    if git(repo, "merge-base", "--is-ancestor", "HEAD", theirs).returncode == 0:
        return out(repo, "rev-parse", theirs), []
    t = git(repo, "merge-tree", "--write-tree", "HEAD", theirs)
    if t.returncode == 0:
        tree = t.stdout.split()[0]
        base = out(repo, "merge-base", "HEAD", theirs)
        both_org = _co_modified_org_files(repo, base, theirs)
        notes = []
        if both_org:
            tree, notes = _merge_org_into_tree(repo, base, theirs, tree, both_org, file_task)
            if tree is None:
                return None, notes
        return out(repo, "commit-tree", tree, "-p", "HEAD", "-p", theirs, "-m", f"Merge {theirs}"), notes
    if file_task is None:
        return None, ["the update would conflict with local commits"]
    with tempfile.TemporaryDirectory() as tmp:
        w = Path(tmp) / "w"
        git(repo, "worktree", "add", "-q", "--detach", str(w), "HEAD")
        try:
            named = lambda _w, title, key: file_task(repo, title.replace("{repo}", Path(repo).name), key)
            ok, notes = merge(w, branch, named, resolve_ledger)
            return (out(w, "rev-parse", "HEAD") if ok else None), notes
        finally:
            git(repo, "worktree", "remove", "--force", str(w))
            git(repo, "worktree", "prune")


def joined(repo, now, ours, theirs):
    """Both sides' lines, the published ones first; this machine's copy when they cannot be joined (binary)."""
    with tempfile.TemporaryDirectory() as tmp:
        files = [Path(tmp) / n for n in ("theirs", "ours", "now")]
        for f, d in zip(files, (theirs, ours or b"", now)):
            f.write_bytes(d)
        r = git(repo, "merge-file", "-p", "--union", *map(str, files), data=b"")
    return r.stdout if r.returncode == 0 else now


def live_merge(repo, path, seen, ours, theirs):
    """A file a writer changed during the sync: the inbox rule for an inbox (review 1), else both sides."""
    if Path(path).name == "inbox.org" and None not in (ours, theirs):
        with suppress(UnicodeDecodeError):
            m = inbox_merge(ours.decode(), seen.decode(), theirs.decode())
            if m is not None:
                return m.encode()
    return joined(repo, seen, ours, theirs)


def current(live):
    return os.readlink(live).encode() if live.is_symlink() else live.read_bytes() if live.is_file() else None


def version(repo, commit, path):
    """(mode, object, content as a checkout writes it: filters and LFS applied); content None when no file is there."""
    mode, kind, sha = (out(repo, "ls-tree", commit, "--", path).split() + ["", "", ""])[:3]
    if kind != "blob":
        return (mode, sha, None) if kind == "commit" else ("", "", None)
    r = git(repo, "cat-file", "blob" if mode == "120000" else "--filters", sha if mode == "120000" else f"{commit}:{path}",
            data=b"")
    if r.returncode:
        raise RuntimeError(f"{path}: the new version cannot be read")
    return mode, sha, r.stdout


def swap(live, mode, data, spare):
    """Replace a live file in one step. Its old self stays linked at `spare`, so whatever a writer was still
    putting into it can be carried over (finding 8: rewriting in place always left a moment to lose a line)."""
    if live.is_symlink() or live.is_file():
        os.link(live, spare, follow_symlinks=False)
    if data is None:
        live.unlink(missing_ok=True)
        with suppress(OSError):
            os.removedirs(live.parent)  # as git does: only folders left empty
        return
    live.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        live.rmdir()  # an emptied folder makes way for a file
    new = spare.with_suffix(".new")
    if mode == "120000":
        os.symlink(data.decode(), new)
    else:
        new.write_bytes(data)
        perm = (live if live.is_file() and not live.is_symlink() else new).stat().st_mode & 0o777
        new.chmod(perm | 0o111 if mode == "100755" else perm & ~0o111)
    os.replace(new, live)


def carry_over(moved):
    """Append what writers added to a file's old self after it was read; anything else stays aside, by name."""
    left = []
    for k, (live, spare, seen) in enumerate(moved):
        late = current(spare) if spare.is_symlink() or spare.exists() else seen
        if late != seen and late.startswith(seen) and live.is_file():
            with live.open("ab") as h:
                h.write(late[len(seen):])
            moved[k] = (live, spare, late)
        elif late != seen:
            left.append(f"{live.name}: changed while it was replaced; the writer's version is at {spare}")
    return left


def adopt(repo, old, new):
    """Move the live checkout from `old` to `new`, keeping every edit a writer made after `old`: a file the
    writer left alone takes the new version; a file it changed gets both sides. Returns what stayed aside."""
    paths = names(repo, "diff", "--name-only", "--no-renames", old, new)
    was, now = ({p: version(repo, c, p) for p in paths} for c in (old, new))
    aside = Path(tempfile.mkdtemp(prefix="sync-aside-", dir=out(repo, "rev-parse", "--absolute-git-dir")))
    moved = []
    for n, path in enumerate(sorted(paths, key=lambda p: now[p][2] is not None)):  # removals make room first
        live, ours, (mode, _, theirs) = Path(repo) / path, was[path][2], now[path]
        seen = current(live)
        if seen != ours and (seen is None or theirs is None):
            continue  # one side removed the file, the other still has it here: the live file stays
        if ours == theirs is None:
            continue  # a submodule pointer: no file to move
        data = theirs if seen in (ours, theirs) else seen if path.endswith(".json") else live_merge(repo, path, seen, ours, theirs)
        swap(live, mode, data, aside / str(n))
        if seen is not None:
            one = [(live, aside / str(n), seen)]
            carry_over(one)
            moved += one
    entries = []  # the index follows HEAD path by path; what someone else staged stays staged (finding 2)
    index = {e.split("\t", 1)[1]: e.split()[1] for e in names(repo, "ls-files", "-s")}
    for path in paths:
        if index.get(path, "") == was[path][1]:
            entries.append(f"{now[path][0]} {now[path][1]}\t{path}\0" if now[path][1] else f"0 {'0' * 40}\t{path}\0")
    if git(repo, "update-ref", "-m", "sync: adopt the merge", "HEAD", new, old).returncode:
        raise RuntimeError("HEAD moved during the sync")
    git(repo, "update-index", "-z", "--index-info", data="".join(sorted(entries, key=lambda e: e[0] != "0")).encode())
    git(repo, "update-index", "-q", "--refresh")
    time.sleep(0.1 if moved else 0)  # a writer that had a file open finishes its write
    left = carry_over(moved)
    if not left:
        shutil.rmtree(aside)
    return left


def incoming_loss(repo, branch):
    """What the incoming change would remove here, or ''. Moves and files already gone here do not count."""
    target = f"origin/{branch}"
    base = out(repo, "merge-base", "HEAD", target)
    if not base:
        return ""
    r = git(repo, "diff", "--name-status", "-M", base, target)
    if r.returncode:
        return "the incoming changes cannot be listed"
    gone, cut = [], []
    for row in r.stdout.splitlines():
        kind, path = row.split("\t")[0], row.split("\t")[-1]
        here = git(repo, "cat-file", "-e", f"HEAD:{path}").returncode == 0
        if kind == "D" and here:
            gone.append(path)
        elif kind == "M" and here:  # what the incoming side did to the file: base against theirs
            old = blob(repo, f"{base}:{path}").count(b"\n")
            new = blob(repo, f"{target}:{path}").count(b"\n")
            if old >= LOSS_LINES and new <= old * LOSS_KEEP:
                cut.append(f"{path} cut from {old} to {new} lines")
    if len(gone) >= LOSS_FILES:
        return f"{len(gone)} files would be deleted here, for example {gone[0]}"
    return cut[0] if cut else ""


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


res = result


def _local_shrink(repo):
    """Return description if any tracked modified file shrank below the loss guard, else ''."""
    for xy, path in status(repo):
        if "M" not in xy:
            continue
        p = Path(repo) / path
        if not p.is_file() or p.is_symlink():
            continue
        old = blob(repo, f"HEAD:{path}").count(b"\n")
        if old < LOSS_LINES:
            continue
        try:
            new = p.read_bytes().count(b"\n")
        except OSError:
            continue
        if new <= old * LOSS_KEEP:
            return f"{path} cut from {old} to {new} lines"
    return ""


def _stranded_local_branches(repo, branch, max_age_s=86400):
    """Return non-default local branches with unpushed commits older than max_age_s."""
    r = git(repo, "for-each-ref", "--format=%(refname:short)\t%(committerdate:unix)", "refs/heads/")
    if r.returncode != 0:
        return []
    now, stranded = time.time(), []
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
        unpushed = int(out(repo, "rev-list", "--count", f"refs/heads/{name}", "--not", "--remotes") or 0)
        if unpushed > 0:
            stranded.append(name)
    return stranded


def _nightshift_lock_busy():
    """Return True if an overnight run currently holds ~/.datacore/state/nightshift-run.lock."""
    lock_path = Path.home() / ".datacore" / "state" / "nightshift-run.lock"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _preflight_space(repo, branch, online):
    from algos.sync_fsm import SyncAction
    decision = plan_sync(repo, branch)
    if decision.action is SyncAction.HOLD_FOR_HUMAN:
        return "blocked", decision.reason, []
    why = unsafe(repo, branch)
    if why:
        return "blocked", why, []
    shrink = _local_shrink(repo)
    if shrink:
        return "blocked", f"local shrink held for a person: {shrink}", []
    if not out(repo, "remote", "get-url", "origin"):
        return "current", "single host: no remote, nothing to do", []
    if str(LIB) not in sys.path:
        sys.path.append(str(LIB))
    import ledger_recover
    fork_notes = ledger_recover.recover_history(repo, online=online)[1]
    if fork_notes:
        return "blocked", fork_notes[0], fork_notes
    return None, "", []


def _plan_after_fetch(repo, branch):
    from algos.sync_fsm import SyncAction
    decision = plan_sync(repo, branch, last_synced_tree_oid=_read_last_tree(repo))
    if decision.action is SyncAction.HOLD_FOR_HUMAN:
        return "blocked", decision.reason
    if decision.action is SyncAction.NOOP:
        _save_last_tree(repo)
        return "noop", decision.reason
    return None, decision.reason


def _push_empty_remote(repo, branch, notes):
    p = push(repo, branch) if has_head(repo) else None  # an empty remote: the first push
    if p is None or p.returncode == 0:
        _save_last_tree(repo)
        return ("synced" if p else "current", "first push" if p else "", notes)
    r = network_result(repo, branch, p.stderr, notes)
    return (r["state"], r["why"], r["notes"])


def _fetch_and_plan(repo, branch, moved, notes):
    f = git(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    if f.returncode and "couldn't find remote ref" in f.stderr.lower():
        return _push_empty_remote(repo, branch, notes)
    if f.returncode:
        r = network_result(repo, branch, f.stderr, notes)
        return (r["state"], r["why"], r["notes"])
    plan_state, plan_why = _plan_after_fetch(repo, branch)
    if plan_state == "blocked":
        return ("blocked", plan_why, notes)
    if plan_state == "noop":
        return ("synced" if moved else "current", "", notes)
    return None


def _check_stranded(repo, branch, outcome):
    if outcome["state"] not in ("synced", "current"):
        return outcome
    stranded = _stranded_local_branches(repo, branch)
    if not stranded:
        return outcome
    return res(repo, "blocked", f"local-only branch not on origin: {', '.join(stranded)}",
               outcome["notes"], committed=outcome["committed"])


def sync_space(repo, file_task, resolve_ledger, online=True):
    n = 0

    def result(*a, **k):  # every outcome says how many files it committed
        return res(*a, committed=n, **k)
    branch = default_branch(repo)
    state, why, pre_notes = _preflight_space(repo, branch, online)
    if state is not None:
        return result(repo, state, why, pre_notes)
    moved, notes = commit_work(repo)
    n = moved
    if not online:
        return result(repo, "offline", "not online", notes)
    for _ in range(ATTEMPTS):
        early = _fetch_and_plan(repo, branch, moved, notes)
        if early is not None:
            return _check_stranded(repo, branch, result(repo, *early))
        loss = incoming_loss(repo, branch)
        if loss:  # requirement 5: the hold says which command clears it
            return result(repo, "blocked", f"incoming loss held for a person: {loss}; after checking, take it with: "
                          f"git -C {shlex.quote(str(repo))} merge origin/{branch} && python3 "
                          f"{shlex.quote(str(LIB / 'gitsync.py'))} run --repo {shlex.quote(str(repo))}", notes)
        if git(repo, "merge-base", "--is-ancestor", f"origin/{branch}", "HEAD").returncode:
            new, more = merged_commit(repo, f"origin/{branch}", file_task, resolve_ledger, branch)
            notes += more
            if not new:
                return result(repo, "blocked", more[-1], notes)
            notes += adopt(repo, out(repo, "rev-parse", "HEAD"), new)
            moved = True
        if not ahead(repo, branch):
            _save_last_tree(repo)
            return _check_stranded(repo, branch, result(repo, "synced" if moved else "current", "", notes))
        p = push(repo, branch)
        if p.returncode == 0:
            _save_last_tree(repo)
            return _check_stranded(repo, branch, result(repo, "synced", "", notes))
        if not rejected(p.stderr):
            return network_result(repo, branch, p.stderr, notes)
    return result(repo, "blocked", f"the push was refused {ATTEMPTS} times", notes)


def own_writer():
    try:
        return ledger_module().writer_here()
    except Exception:  # noqa: BLE001 -- no declared writer: only files the remote already has go out
        return ""


def push_ledger(repo, branch):
    """The task ledger goes out even when the rest is held (requirement 2): one commit on origin's branch with
    every ledger and log file that grew here by whole lines (one writer each, so they cannot conflict). The
    checkout, its index and HEAD are not touched."""
    target = f"origin/{branch}"
    for _ in range(ATTEMPTS):
        if git(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/{target}").returncode \
                or git(repo, "rev-parse", "--verify", "-q", target).returncode:
            return []
        rows, me = [], own_writer()
        for path in sorted({p for p in names(repo, "ls-files")} | {p for _, p in status(repo)}):
            f = Path(repo) / path
            if not WHOLE_LINES.match(path) or f.is_symlink() or not f.is_file():
                continue
            if git(repo, "cat-file", "-e", f"{target}:{path}").returncode and not (
                    me and (path == f"ledger/{me}.jsonl" or path.startswith(f"log/{me}/"))):
                continue  # review 1: a file the remote no longer has comes back only as this machine's own
            sha = grown(repo, path, target)
            if sha and sha != out(repo, "rev-parse", "-q", "--verify", f"{target}:{path}"):
                rows.append(f"100644 {sha}\t{path}\0")
        if not rows:
            return []
        with tempfile.TemporaryDirectory() as tmp:
            idx = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            git(repo, "read-tree", target, env=idx)
            git(repo, "update-index", "-z", "--index-info", data="".join(rows).encode(), env=idx)
            tree = git(repo, "write-tree", env=idx).stdout.strip()
        commit = out(repo, "commit-tree", tree, "-p", target, "-m", "sync: the task ledger, while the rest is held")
        if commit and git(repo, "push", "-q", "origin", f"{commit}:refs/heads/{branch}").returncode == 0:
            return [f"the task ledger was pushed alone ({len(rows)} file(s)); the rest stays here until it clears"]
    return ["the task ledger could not be pushed alone either"]


def compiles(repo, target):
    """The merged code compiles and the hooks validate, tried in a scratch worktree (owner, 6 December)."""
    with tempfile.TemporaryDirectory() as tmp:
        w = Path(tmp) / "w"
        if git(repo, "worktree", "add", "-q", "--detach", str(w), "HEAD").returncode:
            return False
        try:
            ok = git(w, "merge", "-q", "--no-edit", target).returncode == 0
            lib = w / ".datacore" / "lib"
            for cmd in ([[sys.executable, "-m", "compileall", "-q", str(lib)]] if lib.is_dir() else []) + \
                    ([[sys.executable, str(lib / "hooks_composer.py"), "validate"]]
                     if (lib / "hooks_composer.py").exists() else []):
                ok = ok and subprocess.run(cmd, capture_output=True, cwd=w, timeout=600).returncode == 0
            return ok
        finally:
            git(repo, "worktree", "remove", "--force", str(w))
            git(repo, "worktree", "prune")


def only_here(repo):
    """What exists only here in a code repository, for the agent that made it (owner, 6 December)."""
    files = [p for _, p in status(repo)]
    k = int(out(repo, "rev-list", "--count", "--branches", "--not", "--remotes") or 0)
    named = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return ([f"uncommitted here, never committed by the sync: {named}; open a pull request or remove them"]
            if files else []) + ([f"{k} commit(s) here on no remote: push them on a branch for a pull request"]
                                 if k else [])


def take_updates(repo, remote="origin", online=True, check=False):
    """Merge the remote's default branch when it is safe. (state, why, notes). Never commits work or pushes."""
    branch = default_branch(repo)
    why = unsafe(repo, branch) or ("something is staged: the update would sweep it in"
                                    if out(repo, "diff", "--cached", "--name-only") else "")
    if why:
        return "blocked", why, []
    if not out(repo, "remote", "get-url", remote):
        return "current", "single host: no remote, nothing to do", []
    if not online:
        return "offline", "not online", []
    f = git(repo, "fetch", "-q", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
    if f.returncode:
        why = network_reason(f.stderr)
        return ("offline" if why.startswith("offline") else "unreachable"), why, []
    target, notes = f"{remote}/{branch}", only_here(repo) if remote == "origin" else []
    behind = int(out(repo, "rev-list", "--count", f"HEAD..{target}") or 0)
    if not behind:
        return "current", "", notes
    incoming = set(names(repo, "diff", "--name-only", f"HEAD...{target}"))
    taken = lambda p: out(repo, "hash-object", "--", p) == out(repo, "rev-parse", "-q", "--verify", f"{target}:{p}")
    overlap = sorted(p for p in incoming & {p.rstrip("/") for _, p in status(repo)} if not taken(p))  # finding 3
    if overlap:
        return "blocked", f"the update changes uncommitted files: {', '.join(overlap[:3])}", notes
    new, why = merged_commit(repo, target)
    if not new:
        return "blocked", why[0], notes
    if check and not compiles(repo, target):
        return "blocked", "the merged core does not compile or its hooks do not validate", notes
    notes += adopt(repo, out(repo, "rev-parse", "HEAD"), new)
    return "synced", f"took {behind} commit(s)", notes


def ledger_module():
    sys.path.append(str(LIB))
    import taskledger
    return taskledger


def file_conflict_task(repo, title, key):
    """One task per conflict, through the task ledger's door; a key already open adds nothing."""
    try:
        L = ledger_module()
    except ImportError:
        return
    if L.switched(repo):
        due = (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat()
        L.Ledger(repo, L.writer_here()).ensure(title, f"conflict:{key}", deadline=due)


def resolve_ledger_files(repo, paths):
    """DIP-0034 §6: the published copy wins; this writer's own unpublished events are added again after it."""
    L = ledger_module()
    me = L.writer_here()
    for p in paths:
        theirs, ours = L.at_rev(repo, "MERGE_HEAD", p), L.at_rev(repo, "HEAD", p)
        if L.writer_of(p) == me:
            L.reappend(repo, me, theirs, ours)
        else:
            (Path(repo) / p).write_text(theirs or "")
        git(repo, "add", "--", p)


def _sync_code_repo(repo, online):
    if _nightshift_lock_busy():
        return result(repo, "busy", "overnight run is in progress")
    return result(repo, *take_updates(repo, "origin", online))


def sync_repo(repo, category, *, online=True, wait=120.0, file_task=None, resolve_ledger=None):
    """Sync one repository under its lock. A dict: repo, name, state, why, notes."""
    repo = Path(repo)
    if by_hand(repo):
        return result(repo, "by-hand", "synced by hand; no scheduled sync contacts it")
    try:
        with lock(repo, wait):
            if category == "code":
                return _sync_code_repo(repo, online)
            notes = []
            if category == "agent-personal" and out(repo, "remote", "get-url", "upstream"):
                state, why, _ = take_updates(repo, "upstream", online, check=True)
                notes += [f"core update not taken: {why}"] if state in ("blocked", "unreachable") else []
            r = sync_space(repo, file_task or file_conflict_task, resolve_ledger or resolve_ledger_files, online)
            if r["state"] == "blocked" and online and out(repo, "remote", "get-url", "origin"):
                notes += push_ledger(repo, default_branch(repo))  # requirement 2
            r["notes"] = notes + r["notes"]
            return r
    except Busy:
        return result(repo, "busy", "another sync of this repository is running")
    except Exception as exc:  # noqa: BLE001 -- review 1: a crash is this repository's block, never the caller's
        return result(repo, "blocked", f"crashed: {type(exc).__name__}: {exc}"[:240])


def registry(root):
    p = Path(root) / ".datacore" / "registry" / "repositories.yaml"
    if not p.exists():
        return {}
    import yaml
    return (yaml.safe_load(p.read_text()) or {}).get("repositories") or {}


def category(path, root, reg):
    path, root = Path(path), Path(root)
    key = "<root>" if path == root else str(path.relative_to(root)) if root in path.parents else path.name
    entry = reg.get(key)
    if not entry:  # folder names differ by machine; the remote's name does not
        name = re.sub(r"\.git$", "", out(path, "remote", "get-url", "origin").rstrip("/").split("/")[-1])
        entry = next((e for e in reg.values() if isinstance(e, dict) and name and e.get("repo") == name), None)
    if not entry and path.parent == root and (path / ".datacore" / "config.yaml").exists():
        entry = {"category": "knowledge"}  # a space registers itself by its marker
    return entry.get("category") if isinstance(entry, dict) else None


def repositories(root, also=()):
    root, reg = Path(root), registry(root)
    places = [root, *sorted(p for p in root.glob("*") if not p.name.startswith(".")),
              *sorted(root.glob(".datacore/modules/*")), *map(Path, also)]
    return [(p, category(p, root, reg)) for p in places
            if not p.is_symlink() and p.is_dir() and (p / ".git").exists()]


def send_alert(text):
    """Through this machine's alert route ($DATACORE_ALERT_COMMAND, else
    `command:` in ~/.datacore/alerts.yaml, else Telegram)."""
    sys.path.append(str(LIB))  # last, so a copy elsewhere never shadows the live helper
    import alert_route
    return alert_route.send_alert(text)


def report(results, state_dir=None, now=None, partial=False):
    """Each new line printed once. A refusal or a file the hook refused is alerted the first time and again each
    day it lasts, until it clears; an alert not sent is tried on the next run (requirements 1, 5, 6). One status
    line for the job verifier, written atomically. A partial report (a door that synced some repositories
    only) keeps what it knows of the others."""
    now, state_dir = now or datetime.now(timezone.utc), Path(state_dir or globals()["state_dir"]())
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "sync-report.lock", "a") as held_lock:  # review 1: syncs on one machine report at once
        fcntl.flock(held_lock, fcntl.LOCK_EX)
        return _report(results, state_dir, now, partial)


def _write_sync_status(results, state_dir, now):
    counts = {s: sum(r["state"] == s for r in results) for s in sorted({r["state"] for r in results})}
    blocked = [r["name"] for r in results if r["state"] == "blocked"]
    failed = any(r["state"] in FAILURE_STATES for r in results)
    text = f"{'FAIL' if failed else 'OK'} sync {now.strftime('%Y-%m-%dT%H:%M:%SZ')} repos={len(results)} " + \
        " ".join(f"{k}={v}" for k, v in counts.items()) + (f" blocked: {', '.join(blocked)}" if blocked else "")
    tmp = state_dir / "sync-status.txt.tmp"
    tmp.write_text(text + "\n")
    tmp.replace(state_dir / "sync-status.txt")


def _report(results, state_dir, now, partial):
    f = state_dir / "sync-reported.json"  # each line reported, with the time it was last alerted
    try:
        old = dict(json.loads(f.read_text()))
    except (OSError, ValueError, TypeError):
        old = {}
    lines = [f"{r['state'].upper()} {r['name']}: {r['why']}" for r in results if r["state"] not in CALM]
    lines += [f"NOTE {r['name']}: {n}" for r in results for n in r["notes"]]
    here = {r["name"] for r in results}
    seen = {l: t for l, t in old.items() if partial and l.split(" ", 1)[-1].split(":", 1)[0] not in here}
    seen.update({l: old.get(l) for l in lines})
    for line in lines:
        if line not in old:
            print(line)
    due = [l for l in lines if (l.startswith(("BLOCKED ", "REFUSED ")) or "refused by the commit hook" in l)
           and (not seen[l] or now - datetime.fromisoformat(seen[l]) >= ALERT_AGAIN)]
    if due and send_alert(f"Sync on {socket.gethostname().split('.')[0]} needs a person:\n" + "\n".join(due)):
        seen.update(dict.fromkeys(due, now.isoformat()))
    f.with_suffix(".tmp").write_text(json.dumps(seen, indent=1, sort_keys=True))
    f.with_suffix(".tmp").replace(f)
    (state_dir / "sync-attention.txt").write_text("".join(f"{l}\n" for l in sorted(seen)))  # for this machine's agent
    if not partial:
        _write_sync_status(results, state_dir, now)


def run(root, names=(), also=(), online=True, state_dir=None, person=False):
    state_dir = state_dir or globals()["state_dir"]()
    results = []
    try:
        for path, cat in repositories(root, also):
            if names and path.name not in names and str(path) not in names:
                continue
            if cat is None:
                results.append(result(path, "refused", "not in the repository registry; not synced"))
                continue
            try:
                r = sync_repo(path, cat, online=online)
                if person and r["state"] == "blocked" and r["why"].startswith("on branch"):
                    r["state"] = "aside"  # a person's own branch: a note, not a failure (owner, 6 December)
                results.append(r)
            except Exception as exc:  # noqa: BLE001 -- one repository's crash is its own block
                results.append(result(path, "blocked", f"crashed: {type(exc).__name__}: {exc}"[:240]))
    finally:
        report(results, state_dir, partial=bool(names))
    return 1 if any(r["state"] in FAILURE_STATES for r in results) else 0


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
    sys.exit(main())
