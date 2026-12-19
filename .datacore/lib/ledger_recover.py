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


def _valid_complete(text: str | None, writer: str) -> str | None:
    if not text:
        return None
    clean = L.complete(text)
    if not clean:
        return None
    _evs, probs = L.parse(clean, writer)
    return clean if not probs else None


def _candidate_commits(repo: Path, online: bool) -> list[str]:
    if online and L._out(repo, "remote", "get-url", "origin"):
        L.git(repo, "fetch", "-q", "origin", check=False)
    out = L._out(repo, "rev-list", "--all", "--reflog", "--", L.DIR) or ""
    return [c for c in out.splitlines() if c.strip()]


def _collect_ledger_paths(repo: Path, commits: list[str]) -> list[str]:
    paths = {f"{L.DIR}/{p.name}" for p in (repo / L.DIR).glob("*.jsonl")}
    for rev in (["HEAD"] if L.has(repo, "HEAD") else []) + commits:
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


def _collect_valid_copies(repo: Path, path: str, writer: str, disk_raw: str | None, commits: list[str]) -> set[str]:
    head_raw = L.at_rev(repo, "HEAD", path) if L.has(repo, "HEAD") else None
    disk_valid = _valid_complete(disk_raw, writer)
    head_valid = _valid_complete(head_raw, writer)
    damaged = head_valid is not None and (disk_valid is None or not disk_valid.startswith(head_valid))
    copies = {c for c in (None if damaged else disk_valid, head_valid) if c}
    for rev in commits:
        cand = _valid_complete(L.at_rev(repo, rev, path), writer)
        if cand:
            copies.add(cand)
    return copies


def _recover_one(repo: Path, path: str, commits: list[str]) -> tuple[bool, str | None]:
    disk_file = repo / path
    disk_raw = disk_file.read_text(encoding="utf-8") if disk_file.exists() else None
    copies = _collect_valid_copies(repo, path, L.writer_of(path), disk_raw, commits)
    best, fork_err = _reconcile_copies(path, copies)
    if fork_err:
        return False, fork_err
    if best is None or disk_raw == best:
        return False, None
    _atomic_write_text(disk_file, best)
    return True, None


def recover_history(repo: str | Path, *, online: bool = False) -> tuple[list[str], list[str]]:
    """Restore missing/damaged ledger files and extend short prefixes without overwriting forks."""
    root = Path(repo)
    if not L.is_work_tree(root):
        return [], []
    commits = _candidate_commits(root, online)
    recovered, forks = [], []
    for path in _collect_ledger_paths(root, commits):
        did_recover, fork_err = _recover_one(root, path, commits)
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
