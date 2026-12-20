"""Semantic org/inbox merge, conflict settlement, and live-checkout adoption for gitsync."""
import hashlib
import sys
from contextlib import suppress
from pathlib import Path

from gitsync_ops import facade as _gs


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
    gs = _gs()
    p = gs.git(repo, "ls-tree", rev, "--", path)
    if p.returncode != 0 or not p.stdout.strip():
        return None, None, None
    header = p.stdout.splitlines()[0].split("\t", 1)[0].split()
    if len(header) < 3 or header[1] != "blob":
        return None, None, None
    return header[0], header[2], gs.blob(repo, header[2])


def _write_tree_updates(repo, tree, updates) -> str | None:
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        idx = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if gs.git(repo, "read-tree", tree, env=idx).returncode != 0:
            return None
        if gs.git(repo, "update-index", "-z", "--index-info", data="".join(updates).encode(), env=idx).returncode != 0:
            return None
        wt = gs.git(repo, "write-tree", env=idx)
        return wt.stdout.strip() if wt.returncode == 0 and wt.stdout.strip() else None


def _co_modified_org_files(repo, base, theirs):
    gs = _gs()
    if not base:
        return []
    ours_org = {p for p in gs.names(repo, "diff", "--name-only", base, "HEAD") if p.endswith(".org") and Path(p).name != "inbox.org"}
    theirs_org = {p for p in gs.names(repo, "diff", "--name-only", base, theirs) if p.endswith(".org") and Path(p).name != "inbox.org"}
    return sorted(ours_org & theirs_org)


def _record_org_conflict(repo, path, how, o_oid, t_oid, theirs, file_task) -> str:
    gs = _gs()
    if how.startswith("kept this host's copy"):
        short_t = gs.out(repo, "rev-parse", "--short", theirs)
        how = (f"the other side was dropped, this machine's copy kept; theirs is in history at "
               f"{short_t}: check it and file a follow-up")
    key = hashlib.sha256(f"{path}{o_oid}{t_oid}".encode()).hexdigest()[:12]
    file_task(repo, f"Check the sync conflict settled in {Path(repo).name}/{path} ({how})", key)
    return f"{path}: conflict settled ({how})"


def _load_regular_org_blobs(repo, base, theirs, path):
    gs = _gs()
    _, _, b_blob = gs._org_entry(repo, base, path)
    o_mode, o_oid, o_blob = gs._org_entry(repo, "HEAD", path)
    t_mode, t_oid, t_blob = gs._org_entry(repo, theirs, path)
    regular = ("100644", "100755")
    if o_blob is None or t_blob is None or o_mode not in regular or t_mode not in regular:
        return None
    b_bytes = b_blob if b_blob is not None else b""
    if any(b"\0" in x for x in (b_bytes, o_blob, t_blob)):
        return None
    return o_mode, o_oid, t_oid, b_bytes, o_blob, t_blob


def _merge_one_org_blob(repo, base, theirs, path, file_task):
    gs = _gs()
    loaded = gs._load_regular_org_blobs(repo, base, theirs, path)
    if loaded is None:
        return "", "", "", False
    o_mode, o_oid, t_oid, b_bytes, o_blob, t_blob = loaded
    with suppress(ImportError, UnicodeDecodeError):
        merged, how, person = gs._settle_org(repo, b_bytes, o_blob, t_blob, theirs_ref=theirs)
        if person and file_task is None:
            return "", "", "", True
        ho = gs.git(repo, "hash-object", "-w", "--stdin", data=merged)
        sha = ho.stdout.decode().strip() if ho.returncode == 0 else ""
        if not sha:
            return "", "", "", False
        note = gs._record_org_conflict(repo, path, how, o_oid, t_oid, theirs, file_task) if person else ""
        return o_mode, sha, note, False
    return "", "", "", False


def _merge_org_into_tree(repo, base, theirs, tree, org_paths, file_task):
    """Apply semantic Org AST merges for co-modified .org files even when line-based git merge succeeded (SYN-14)."""
    gs = _gs()
    notes, updates = [], []
    for path in org_paths:
        mode, sha, note, refused = gs._merge_one_org_blob(repo, base, theirs, path, file_task)
        if refused:
            return None, ["the update would conflict with local commits"]
        if sha:
            updates.append(f"{mode} {sha}\t{path}\0")
        if note:
            notes.append(note)
    if not updates:
        return tree, notes
    new_tree = gs._write_tree_updates(repo, tree, updates)
    return (new_tree, notes) if new_tree else (None, ["failed to update merged git tree for org files"])


def _settle_org(repo, base, ours, theirs, theirs_ref="MERGE_HEAD"):
    """3-way semantic Org AST merge via algos.org_tree_merge (SYN-14)."""
    gs = _gs()
    if str(gs.LIB) not in sys.path:
        sys.path.append(str(gs.LIB))
    from algos.org_tree_merge import merge_org_trees
    o_txt, t_txt = ours.decode(), theirs.decode()
    if gs._has_duplicate_ids(t_txt) or gs._has_duplicate_ids(o_txt):
        return ours, "kept this host's copy", True
    merged_text, conflicts = merge_org_trees(base.decode(), o_txt, t_txt)
    if not conflicts:
        return merged_text.encode(), "merged org tree by :ID:", False
    details = "; ".join(
        f"{c.node_id}.{c.field}: ours={gs._conflict_side_text(c.ours)!r} vs theirs={gs._conflict_side_text(c.theirs)!r}"
        for c in conflicts[:3]
    )
    refs = f" [ours={gs.out(repo, 'rev-parse', 'HEAD')} theirs={gs.out(repo, 'rev-parse', theirs_ref)}]"
    return merged_text.encode(), f"org merge conflict ({details}){refs}", True


def _is_semantic_org(path: str, binary: bool) -> bool:
    return not binary and path.endswith(".org") and Path(path).name != "inbox.org"


def _conflict_stages(repo, path) -> dict[int, str]:
    stages: dict[int, str] = {}
    for line in _gs().out(repo, "ls-files", "-u", "--", path).splitlines():
        meta = line.split("\t")[0].split()
        stages[int(meta[2])] = meta[1]
    return stages


def _union_merge_bytes(repo, ours: bytes, base: bytes, theirs: bytes) -> bytes:
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        files = [Path(tmp) / name for name in ("ours", "base", "theirs")]
        for file_path, content in zip(files, (ours, base, theirs)):
            file_path.write_bytes(content)
        return gs.git(repo, "merge-file", "-p", "--union", *map(str, files), data=b"").stdout


def _try_special_merge(repo, path: str, base: bytes, ours: bytes, theirs: bytes, binary: bool):
    gs = _gs()
    if Path(path).name == "inbox.org" and not binary:  # requirement 4: never bring back a processed entry
        with suppress(UnicodeDecodeError):
            local = ours.decode()
            if _inbox_has_duplicate_ids(local):
                return ours, "kept this host's copy; duplicate inbox IDs require review", True
            merged_inbox = gs.inbox_merge(base.decode(), local, theirs.decode())
            if merged_inbox is not None:
                return merged_inbox.encode(), "the published inbox plus this machine's new entries", False
    if gs._is_semantic_org(path, binary):
        with suppress(ImportError, UnicodeDecodeError):
            return gs._settle_org(repo, base, ours, theirs)
    return None, "", True


def _settle_both_sides(repo, path: str, stages: dict[int, str]) -> tuple[bytes, str, bool]:
    gs = _gs()
    ours, theirs = gs.blob(repo, stages[2]), gs.blob(repo, stages[3])
    base = gs.blob(repo, stages[1]) if 1 in stages else b""
    binary = any(b"\0" in x for x in (ours, theirs, base))
    if binary or path.endswith(".json"):  # joined, it would not be JSON any more
        return ours, "kept this host's copy", True
    merged, how, person = _try_special_merge(repo, path, base, ours, theirs, binary)
    if merged is not None:
        return merged, how, person
    return _union_merge_bytes(repo, ours, base, theirs), "both sides kept", not gs.WHOLE_LINES.match(path)


def _format_kept_host_how(repo, how: str) -> str:
    prefix = "kept this host's copy"
    if not how.startswith(prefix):
        return how
    short_ref = _gs().out(repo, "rev-parse", "--short", "MERGE_HEAD")
    return (f"the other side was dropped, this machine's copy kept; theirs is in history at "
            f"{short_ref}: check it and file a follow-up{how[len(prefix):]}")


def settle(repo, path, file_task):
    """Settle one conflicted path in place (owner, 30 September): org by task id, text joined, the
    surviving edit where one side deleted, this machine's copy for a binary. One task when a person is needed."""
    gs = _gs()
    stages = _conflict_stages(repo, path)
    if 2 in stages and 3 in stages:
        merged, how, person = _settle_both_sides(repo, path, stages)
    elif 1 in stages and (2 in stages or 3 in stages):
        merged, how, person = gs.blob(repo, stages.get(2) or stages[3]), "kept the surviving edit", True
    else:
        raise RuntimeError(f"{path}: one side added or moved it; a person must settle it")
    (Path(repo) / path).write_bytes(merged)
    gs.git(repo, "add", "--", path)
    how = _format_kept_host_how(repo, how)  # owner, 6 December: drop the other side, and say where it is
    if person:
        key = hashlib.sha256(f"{path}{stages.get(2)}{stages.get(3)}".encode()).hexdigest()[:12]
        file_task(repo, f"Check the sync conflict settled in {{repo}}/{path} ({how})", key)
    return f"{path}: conflict settled ({how})"


def _new_inbox_entries(ours_entries, base_blocks: set[str], published_keys: set[str]) -> list[str]:
    added = []
    for entry_id, blk in ours_entries:
        if blk in base_blocks:
            continue
        if (entry_id or blk) in published_keys:
            continue
        added.append(blk if blk.endswith("\n") else blk + "\n")
    return added


def _inbox_has_duplicate_ids(text: str) -> bool:
    """Use the inbox splitter's IDs, including those outside property drawers."""
    from org_union_merge import split
    ids = [ident for ident, _ in split(text)[1] if ident is not None]
    return len(ids) != len(set(ids))


def inbox_merge(base, ours, theirs):
    """When this machine only added inbox entries, the published inbox plus those entries; else None (owner,
    13 December: a processed entry, removed on the other side, never comes back). Entries are split and keyed
    on :ID: by the org merge's own splitter. PRECONDITION: callers validate that named entries in `ours`
    have unique IDs. The no-resurrection guarantee does not cover duplicate local IDs; this low-level
    function deliberately does not validate or change malformed input (owner decision S1)."""
    gs = _gs()
    if str(gs.LIB) not in sys.path:
        sys.path.append(str(gs.LIB))
    from org_union_merge import split
    (pre_b, b_entries), (pre_o, o_entries) = split(base), split(ours)
    base_blocks = {blk for _, blk in b_entries}
    if pre_o != pre_b or not base_blocks <= {blk for _, blk in o_entries}:
        return None
    published = {entry_id or blk for entry_id, blk in split(theirs)[1]}
    added = _new_inbox_entries(o_entries, base_blocks, published)
    sep = "\n" if theirs and not theirs.endswith("\n") else ""
    return theirs + sep + "".join(added)


def _resolve_merge_conflicts(repo, conflicted, file_task, resolve_ledger, notes) -> None:
    gs = _gs()
    ledger = [p for p in conflicted if gs.LEDGER.match(p)]
    if ledger:
        resolve_ledger(repo, ledger)
        notes.append(f"{', '.join(ledger)}: settled by the task ledger's rule")
    notes += [gs.settle(repo, p, file_task) for p in conflicted if p not in ledger]
    if gs.out(repo, "diff", "--name-only", "--diff-filter=U"):
        raise RuntimeError("files are still unmerged")
    c = gs.git(repo, "commit", "-q", "--no-edit")
    if c.returncode:
        raise RuntimeError("the merge commit was refused: " + (c.stderr or c.stdout).strip()[:200])


def _abort_merge_if_active(repo) -> None:
    gs = _gs()
    if Path(gs.out(repo, "rev-parse", "--path-format=absolute", "--git-dir"), "MERGE_HEAD").exists():
        gs.git(repo, "merge", "--abort")


def merge(repo, branch, file_task, resolve_ledger):
    """Merge origin's branch in a checkout nobody writes in. (ok, notes); on failure nothing is half-merged."""
    gs = _gs()
    m = gs.git(repo, "merge", "-q", "--no-edit", f"origin/{branch}")
    if m.returncode == 0:
        return True, []
    conflicted = gs.names(repo, "diff", "--name-only", "--diff-filter=U")
    notes = []
    try:
        if not conflicted:
            raise RuntimeError("git refused the merge: " + " ".join((m.stderr or m.stdout).split())[:300])
        _resolve_merge_conflicts(repo, conflicted, file_task, resolve_ledger, notes)
        return True, notes
    except Exception as exc:  # noqa: BLE001 -- any failure leaves the local commit as it was
        _abort_merge_if_active(repo)
        return False, notes + [f"merge not made, waiting for a person: {exc}"]


def _merge_in_worktree(repo, branch, file_task, resolve_ledger):
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        w = Path(tmp) / "w"
        gs.git(repo, "worktree", "add", "-q", "--detach", str(w), "HEAD")
        try:
            def _named(_w, title, key):
                return file_task(repo, title.replace("{repo}", Path(repo).name), key)

            ok, notes = gs.merge(w, branch, _named, resolve_ledger)
            return (gs.out(w, "rev-parse", "HEAD") if ok else None), notes
        finally:
            gs.git(repo, "worktree", "remove", "--force", str(w))
            gs.git(repo, "worktree", "prune")


def merged_commit(repo, theirs, file_task=None, resolve_ledger=None, branch="main"):
    """The merge of HEAD and `theirs`, made without touching the live files (finding 1: a merge that git
    refused still rewrote a writer's file). (commit or None, notes). Conflicts are settled in a scratch
    worktree; without file_task a conflict is refused."""
    gs = _gs()
    if gs.git(repo, "merge-base", "--is-ancestor", "HEAD", theirs).returncode == 0:
        return gs.out(repo, "rev-parse", theirs), []
    t = gs.git(repo, "merge-tree", "--write-tree", "HEAD", theirs)
    if t.returncode == 0:
        tree = t.stdout.split()[0]
        base = gs.out(repo, "merge-base", "HEAD", theirs)
        both_org = gs._co_modified_org_files(repo, base, theirs)
        notes = []
        if both_org:
            tree, notes = gs._merge_org_into_tree(repo, base, theirs, tree, both_org, file_task)
            if tree is None:
                return None, notes
        return gs.out(repo, "commit-tree", tree, "-p", "HEAD", "-p", theirs, "-m", f"Merge {theirs}"), notes
    if file_task is None:
        return None, ["the update would conflict with local commits"]
    return _merge_in_worktree(repo, branch, file_task, resolve_ledger)


def joined(repo, now, ours, theirs):
    """Both sides' lines, the published ones first; this machine's copy when they cannot be joined (binary)."""
    gs = _gs()
    with gs.tempfile.TemporaryDirectory() as tmp:
        files = [Path(tmp) / n for n in ("theirs", "ours", "now")]
        for f, d in zip(files, (theirs, ours or b"", now)):
            f.write_bytes(d)
        r = gs.git(repo, "merge-file", "-p", "--union", *map(str, files), data=b"")
    return r.stdout if r.returncode == 0 else now


def live_merge(repo, path, seen, ours, theirs):
    """A writer-changed file: the inbox rule with unique local IDs, else the existing general merge.
    The no-resurrection guarantee applies only to the specialized inbox rule."""
    gs = _gs()
    if Path(path).name == "inbox.org" and None not in (ours, theirs):
        with suppress(UnicodeDecodeError):
            local = seen.decode()
            if not _inbox_has_duplicate_ids(local):
                m = gs.inbox_merge(ours.decode(), local, theirs.decode())
                if m is not None:
                    return m.encode()
    return gs.joined(repo, seen, ours, theirs)


def current(live):
    gs = _gs()
    return gs.os.readlink(live).encode() if live.is_symlink() else live.read_bytes() if live.is_file() else None


def version(repo, commit, path):
    """(mode, object, content as a checkout writes it: filters and LFS applied); content None when no file is there."""
    gs = _gs()
    mode, kind, sha = (gs.out(repo, "ls-tree", commit, "--", path).split() + ["", "", ""])[:3]
    if kind != "blob":
        return (mode, sha, None) if kind == "commit" else ("", "", None)
    r = gs.git(repo, "cat-file", "blob" if mode == "120000" else "--filters", sha if mode == "120000" else f"{commit}:{path}",
               data=b"")
    if r.returncode:
        raise RuntimeError(f"{path}: the new version cannot be read")
    return mode, sha, r.stdout


def _write_swap_target(live: Path, new: Path, mode: str, data: bytes) -> None:
    gs = _gs()
    if mode == "120000":
        gs.os.symlink(data.decode(), new)
        return
    new.write_bytes(data)
    ref = live if live.is_file() and not live.is_symlink() else new
    perm = ref.stat().st_mode & 0o777
    new.chmod(perm | 0o111 if mode == "100755" else perm & ~0o111)


def swap(live, mode, data, spare):
    """Replace a live file in one step. Its old self stays linked at `spare`, so whatever a writer was still
    putting into it can be carried over (finding 8: rewriting in place always left a moment to lose a line)."""
    gs = _gs()
    if live.is_symlink() or live.is_file():
        gs.os.link(live, spare, follow_symlinks=False)
    if data is None:
        live.unlink(missing_ok=True)
        with suppress(OSError):
            gs.os.removedirs(live.parent)  # as git does: only folders left empty
        return
    live.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        live.rmdir()  # an emptied folder makes way for a file
    new = spare.with_suffix(".new")
    _write_swap_target(live, new, mode, data)
    gs.os.replace(new, live)


def carry_over(moved):
    """Append what writers added to a file's old self after it was read; anything else stays aside, by name."""
    gs = _gs()
    left = []
    for k, (live, spare, seen) in enumerate(moved):
        late = gs.current(spare) if spare.is_symlink() or spare.exists() else seen
        if late != seen and late.startswith(seen) and live.is_file():
            with live.open("ab") as h:
                h.write(late[len(seen):])
            moved[k] = (live, spare, late)
        elif late != seen:
            left.append(f"{live.name}: changed while it was replaced; the writer's version is at {spare}")
    return left


def _adopt_path_data(repo, path, seen, ours, theirs):
    if seen in (ours, theirs):
        return theirs
    if path.endswith(".json"):
        return seen
    return _gs().live_merge(repo, path, seen, ours, theirs)


def _adopt_one_path(repo, path, was_entry, now_entry, spare) -> list:
    gs = _gs()
    live, ours, (mode, _, theirs) = Path(repo) / path, was_entry[2], now_entry
    seen = gs.current(live)
    if seen != ours and (seen is None or theirs is None):
        return []  # one side removed the file, the other still has it here: the live file stays
    if ours == theirs is None:
        return []  # a submodule pointer: no file to move
    data = _adopt_path_data(repo, path, seen, ours, theirs)
    gs.swap(live, mode, data, spare)
    if seen is None:
        return []
    one = [(live, spare, seen)]
    gs.carry_over(one)
    return one


def _compute_index_entries(repo, paths, was, now) -> list[str]:
    gs = _gs()
    entries = []  # the index follows HEAD path by path; what someone else staged stays staged (finding 2)
    index = {e.split("\t", 1)[1]: e.split()[1] for e in gs.names(repo, "ls-files", "-s")}
    for path in paths:
        if index.get(path, "") == was[path][1]:
            entries.append(f"{now[path][0]} {now[path][1]}\t{path}\0" if now[path][1] else f"0 {'0' * 40}\t{path}\0")
    return entries


def adopt(repo, old, new):
    """Move the live checkout from `old` to `new`, keeping every edit a writer made after `old`: a file the
    writer left alone takes the new version; a file it changed gets both sides. Returns what stayed aside."""
    gs = _gs()
    paths = gs.names(repo, "diff", "--name-only", "--no-renames", old, new)
    was = {p: gs.version(repo, old, p) for p in paths}
    now = {p: gs.version(repo, new, p) for p in paths}
    aside = Path(gs.tempfile.mkdtemp(prefix="sync-aside-", dir=gs.out(repo, "rev-parse", "--absolute-git-dir")))
    moved = []
    for n, path in enumerate(sorted(paths, key=lambda p: now[p][2] is not None)):  # removals make room first
        moved += _adopt_one_path(repo, path, was[path], now[path], aside / str(n))
    entries = _compute_index_entries(repo, paths, was, now)
    if gs.git(repo, "update-ref", "-m", "sync: adopt the merge", "HEAD", new, old).returncode:
        raise RuntimeError("HEAD moved during the sync")
    gs.git(repo, "update-index", "-z", "--index-info", data="".join(sorted(entries, key=lambda e: e[0] != "0")).encode())
    gs.git(repo, "update-index", "-q", "--refresh")
    gs.time.sleep(0.1 if moved else 0)  # a writer that had a file open finishes its write
    left = gs.carry_over(moved)
    if not left:
        gs.shutil.rmtree(aside)
    return left
