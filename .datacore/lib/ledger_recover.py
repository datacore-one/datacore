"""Append-only ledger history verification and recovery across Git refs and reflogs (LED-2, LED-9)."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

import taskledger as L


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _is_clock_warning(msg: str) -> bool:
    return ": invalid clock " in msg or ": future clock " in msg


def _valid_complete(text: str | None, writer: str) -> str | None:
    if not text:
        return None
    clean = L.complete(text)
    if not clean:
        return None
    _evs, probs = L.parse(clean, writer)
    structural = [p for p in probs if not _is_clock_warning(p)]
    return clean if not structural else None


def _is_ancestor(repo: Path, rev: str, target: str) -> bool:
    return L.git(repo, "merge-base", "--is-ancestor", rev, target, check=False).returncode == 0


def _remote_main_rev(repo: Path) -> str | None:
    branch = L._out(repo, "rev-parse", "--abbrev-ref", "HEAD") or "main"
    ref = f"refs/remotes/origin/{branch}"
    return L._out(repo, "rev-parse", "--verify", "-q", ref)


def _raw_tips(repo: Path, online: bool) -> list[str]:
    if online and L._out(repo, "remote", "get-url", "origin"):
        L.git(repo, "fetch", "-q", "origin", check=False)
    refs = (L._out(repo, "for-each-ref", "--format=%(objectname)", "refs/heads", "refs/tags", "refs/remotes") or "").splitlines()
    reflog = (L._out(repo, "reflog", "--format=%H", "-n", "50") or "").splitlines()
    return [r.strip() for r in refs + reflog if r.strip()]


def _candidate_tips(repo: Path, online: bool) -> tuple[list[str], str | None]:
    raw = _raw_tips(repo, online)
    head = L._out(repo, "rev-parse", "--verify", "-q", "HEAD")
    remote_main = _remote_main_rev(repo)
    skip = {r for r in (head, remote_main) if r}
    tips = [r for r in dict.fromkeys(raw) if r not in skip and not (head and _is_ancestor(repo, r, head))]
    if remote_main and head and _is_ancestor(repo, remote_main, head):
        remote_main = None
    return tips, remote_main


def _collect_ledger_paths(repo: Path, tips: list[str]) -> list[str]:
    paths = {f"{L.DIR}/{p.name}" for p in (repo / L.DIR).glob("*.jsonl")}
    for rev in (["HEAD"] if L.has(repo, "HEAD") else []) + tips:
        out = L._out(repo, "ls-tree", "--name-only", rev, L.DIR + "/") or ""
        paths.update(p for p in out.split() if p.endswith(".jsonl"))
    return sorted(paths)


def _reconcile_copies(path: str, copies: set[str]) -> tuple[str | None, str | None]:
    if not copies:
        return None, None
    ordered = sorted(copies, key=len, reverse=True)
    longest = ordered[0]
    for other in ordered[1:]:
        if not longest.startswith(other):
            return None, f"{path}: forked/divergent writer history detected; existing history preserved"
    return longest, None


def _disk_needs_remote(disk_valid: str | None, head_valid: str | None) -> tuple[bool, bool]:
    damaged = head_valid is not None and (disk_valid is None or not disk_valid.startswith(head_valid))
    local_uncommitted = (not damaged) and disk_valid is not None and disk_valid != head_valid
    return damaged, damaged or local_uncommitted


def _collect_valid_copies(
    repo: Path, path: str, writer: str, disk_raw: str | None, tips: list[str], remote_main: str | None
) -> set[str]:
    head_raw = L.at_rev(repo, "HEAD", path) if L.has(repo, "HEAD") else None
    disk_valid, head_valid = _valid_complete(disk_raw, writer), _valid_complete(head_raw, writer)
    damaged, include_remote = _disk_needs_remote(disk_valid, head_valid)
    copies = {c for c in (None if damaged else disk_valid, head_valid) if c}
    revs = tips + ([remote_main] if remote_main and include_remote else [])
    for rev in revs:
        cand = _valid_complete(L.at_rev(repo, rev, path), writer)
        if cand:
            copies.add(cand)
    return copies


def _recover_one(repo: Path, path: str, tips: list[str], remote_main: str | None) -> tuple[bool, str | None]:
    disk_file = repo / path
    with L._locked(disk_file):
        disk_raw = disk_file.read_text(encoding="utf-8") if disk_file.exists() else None
        copies = _collect_valid_copies(repo, path, L.writer_of(path), disk_raw, tips, remote_main)
        best, fork_err = _reconcile_copies(path, copies)
        if fork_err or best is None or disk_raw == best:
            return False, fork_err
        _atomic_write_text(disk_file, best)
        return True, None


def recover_history(repo: str | Path, *, online: bool = False) -> tuple[list[str], list[str]]:
    """Restore missing/damaged ledger files and extend short prefixes without overwriting forks."""
    root = Path(repo)
    if not L.is_work_tree(root):
        return [], []
    tips, remote_main = _candidate_tips(root, online)
    recovered, forks = [], []
    for path in _collect_ledger_paths(root, tips):
        did_recover, fork_err = _recover_one(root, path, tips, remote_main)
        if did_recover:
            recovered.append(path)
        if fork_err:
            forks.append(fork_err)
    return recovered, forks


def check_committed_history(repo: str | Path) -> list[str]:
    """Flag committed ledger files that were deleted, truncated, or rewritten in the working tree."""
    root = Path(repo)
    if not L.is_work_tree(root) or not L.has(root, "HEAD"):
        return []
    problems = []
    for path, head_text in L.tree(root, "HEAD").items():
        if not head_text:
            continue
        expected = L.complete(head_text)
        disk_file = root / path
        if not disk_file.exists():
            problems.append(f"{path}: accepted history missing from working tree")
            continue
        disk_text = disk_file.read_text(encoding="utf-8")
        if not L.complete(disk_text).startswith(expected):
            problems.append(f"{path}: accepted history truncated or rewritten in working tree")
    return problems
