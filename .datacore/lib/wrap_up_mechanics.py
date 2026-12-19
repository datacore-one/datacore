#!/usr/bin/env python3
"""
wrap_up_mechanics.py — the deterministic half of /wrap-up, as one script.

A measured wrap-up ran 338 tool calls, 218 of them ad-hoc Bash: ps pipelines,
git status across eight repos, ls of journal paths, grep for artifacts. None of
that needs a language model. It needs a program, run three times, returning JSON.

WHAT MOVED HERE (spec sections it replaces):
  preflight : §12 orphan cleanup, §12.5 nightshift archival, §14 context-sync
              check, §10 artifact scan, plus the session archive
  meta      : §9 session meta-analysis counters, read from the archived meta.json
  finalize  : §13 push, across root, spaces and subproject repos
  worktrees : §8b remove this session's own clean, pushed worktrees
  audit     : §16 completion verification and §18 self-audit
  report    : §10 consolidated report, RENDERED from data (wrap_up_report.py)
              — the model supplies judgement as JSON; the layout is code

WHAT DELIBERATELY DID NOT MOVE: anything requiring judgement — the session
summary, the continuation decision, task-completion matching. The consolidated
report's CONTENT is judgement; its LAYOUT is not, and is rendered by `report`. A script that guessed at those would be confidently wrong, which is
worse than slow.

Every subcommand prints JSON on stdout and is safe to re-run. `preflight`
kills processes, so it honours --dry-run.

Usage:
  python3 .datacore/lib/wrap_up_mechanics.py files --add PATH [PATH ...]   (non-Claude harnesses)
  python3 .datacore/lib/wrap_up_mechanics.py preflight [--dry-run]
  python3 .datacore/lib/wrap_up_mechanics.py meta
  python3 .datacore/lib/wrap_up_mechanics.py finalize [--dry-run]
  python3 .datacore/lib/wrap_up_mechanics.py worktrees [--dry-run]
  python3 .datacore/lib/wrap_up_mechanics.py audit [--final]
  python3 .datacore/lib/wrap_up_mechanics.py report --input narrative.json [--journal]

Each step also saves its JSON under .datacore/state/wrap_up/<session>/ so
`report` renders from what the steps measured instead of from the model's
retelling. <session> is CLAUDE_CODE_SESSION_ID, else DATACORE_SESSION_ID, else
CODEX_THREAD_ID, else `nosession-<date>` for harnesses that expose no id.

ANY HARNESS. Only Claude Code leaves a transcript Datacore archives. Elsewhere the
session's files come from `files --add` (the agent knows what it wrote), commits use
those explicit paths, and a check that needs the transcript reads "not applicable
here" (status n/a) — never a failure, and never counted as a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

DATACORE_ROOT = Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data"))
LIB = Path(__file__).resolve().parent
ARCHIVE_DIR = DATACORE_ROOT / ".datacore" / "state" / "sessions" / "archive"
STEP_STATE_DIR = DATACORE_ROOT / ".datacore" / "state" / "wrap_up"


#: Where each harness puts its session id. Codex sets CODEX_THREAD_ID in every
#: shell it runs (observed in Codex 0.159, 2026-09-30); any other harness sets
#: DATACORE_SESSION_ID, or files under `nosession-<date>`.
SESSION_ID_VARS = (
    "CLAUDE_CODE_SESSION_ID",
    "DATACORE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
)

#: What `session_files` says when the harness cannot tell which files are this
#: session's: no Claude transcript, and none recorded with `files --add`. Checks
#: that depend on the list read "not applicable here" for it, never "fail".
NO_FILE_LIST = ("cannot tell which files are this session's: this harness keeps no "
                "transcript Datacore can read, and none were recorded — record them with "
                "`wrap_up_mechanics.py files --add <path>...`")


def session_key() -> str:
    """The id this wrap-up is filed under, in any harness."""
    for var in SESSION_ID_VARS:
        sid = os.environ.get(var, "").strip()
        if sid:
            return sid
    return f"nosession-{date.today().isoformat()}"


def in_claude_code() -> bool:
    """True when running inside a Claude Code session."""
    return bool(os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip())


def _find_session_transcript(sid: str | None = None) -> Path | None:
    """Locate a Claude Code or Antigravity transcript for `sid`, if any."""
    sid = sid or session_key()
    if not sid or sid.startswith("nosession-"):
        return None
    if str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))
    try:
        import session_archive
    except Exception:
        return None
    return session_archive.find_transcript(sid)


def has_archivable_transcript(sid: str | None = None) -> bool:
    """True when the active harness leaves a transcript Datacore can archive."""
    return in_claude_code() or _find_session_transcript(sid) is not None


def detect_harness() -> str:
    if in_claude_code():
        return "claude-code"
    tr = _find_session_transcript()
    if tr is not None:
        if str(LIB) not in sys.path:
            sys.path.insert(0, str(LIB))
        try:
            import session_archive
            if session_archive.is_antigravity_transcript(tr):
                return "antigravity"
        except Exception:
            pass
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
        return "antigravity"
    return "other"


def files_manifest() -> Path:
    return STEP_STATE_DIR / session_key() / "files.json"


def recorded_files() -> list[str]:
    """Absolute paths the harness itself said this session wrote (`files --add`)."""
    f = files_manifest()
    try:
        return [str(p) for p in json.loads(f.read_text())] if f.exists() else []
    except (OSError, ValueError):
        return []


def cmd_files(add: list[str]) -> dict:
    """Record the files this session wrote, for harnesses with no Claude transcript.

    The agent knows what it changed; Claude Code's list comes from its transcript
    instead. Relative paths are taken from the install root, else the current
    directory. Appends, never replaces, so it can be called once per step.
    """
    have = recorded_files()
    for p in add or []:
        path = Path(p).expanduser()
        if not path.is_absolute():
            cand = DATACORE_ROOT / path
            path = cand if cand.exists() or not (Path.cwd() / path).exists() else Path.cwd() / path
        s = str(path)
        if s not in have:
            have.append(s)
    if add:
        f = files_manifest()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(have, indent=1))
    return {"step": "files", "session": session_key(), "files": have, "count": len(have)}


def save_step(result: dict) -> None:
    d = STEP_STATE_DIR / session_key()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{result.get('step', 'unknown')}.json").write_text(json.dumps(result, indent=2, default=str))


def load_steps() -> dict:
    d = STEP_STATE_DIR / session_key()
    steps = {}
    for name in ("preflight", "meta", "finalize", "audit"):
        f = d / f"{name}.json"
        if f.exists():
            try:
                steps[name] = json.loads(f.read_text())
            except ValueError:
                steps[name] = {"error": f"{f.name} unreadable"}
    sid = session_key()
    hits = list(ARCHIVE_DIR.glob(f"*/{sid}/meta.json"))
    if hits:
        try:
            steps["archive_meta"] = json.loads(hits[0].read_text())
        except ValueError:
            pass
    return steps


def personal_journal() -> Path:
    today = date.today().isoformat()
    for p in (DATACORE_ROOT / "0-personal" / "notes" / "journals" / f"{today}.md",
              DATACORE_ROOT / "0-personal" / "journal" / f"{today}.md"):
        if p.exists():
            return p
    notes = DATACORE_ROOT / "0-personal" / "notes" / "journals"
    return (notes if notes.is_dir() else DATACORE_ROOT / "0-personal" / "journal") / f"{today}.md"

# Dev servers Claude starts for preview and never cleans up.
DEV_SERVER_RE = re.compile(
    r"\bvite\b|\bbun run (dev|server)\b|\bnext dev\b|\bnpm run dev\b"
    r"|\bnpm exec vite\b|webpack-dev-server|node_modules/\.bin/",
)
# One-shot hook/CLI workers. These should live seconds. 24 immortal
# `plur hook-inject` orphans on a degraded network once drove a 16GB machine to
# 17.4GB swap (2026-07-06, plur-ai/plur#504) — the dev-server-only pattern in
# the old §12 looked straight past them.
HOOK_WORKER_RE = re.compile(r"plur hook-|hook-inject|hook-observe|@plur-ai/cli")
# Live MCP servers belong to active sessions and must survive.
MCP_RE = re.compile(r"datacore-mcp|exa-mcp|plur-mcp|mcp-server")


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 120,
         strip: bool = True) -> tuple[int, str, str]:
    """Run a command. `strip=False` for output whose leading whitespace matters.

    git's `status --porcelain` encodes the index state in column 1 and the
    worktree state in column 2, so an unstaged modification begins with a
    SPACE. Stripping stdout eats it on the first line only, which shifted a
    fixed-width parse by one character and silently misfiled exactly one file
    per repo as another session's work — leaving it uncommitted.
    """
    try:
        r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                           text=True, timeout=timeout)
        out, err = (r.stdout or ""), (r.stderr or "")
        return r.returncode, (out.strip() if strip else out), err.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError:
        return 127, "", f"not found: {cmd[0]}"
    except Exception as e:
        return 1, "", f"{type(e).__name__}: {e}"


def git_status_entries(repo: Path, *paths: str) -> list[tuple[str, str]]:
    """(status, repo-relative path) for everything dirty, from NUL-separated porcelain.

    `-z` rather than line-splitting: it does not quote paths containing spaces
    or non-ASCII, and cannot be confused by a filename with a newline in it. A
    rename entry is followed by its origin path, which must be consumed rather
    than read as another file.

    THE ONLY CORRECT PARSE IN THIS FILE. Three separate call sites previously
    did `line[3:]` over stripped output and each dropped a character from the
    first entry.
    """
    # `-uall` is not optional. Without it porcelain collapses an entire untracked
    # DIRECTORY into one `??` line for the directory itself and never names the
    # files inside (ENG-2026-0714-008). A session that creates a new folder of
    # files would then match none of them against `files_modified`, and every one
    # would be misreported as "invisible to git" instead of "new, commit me".
    from git_inventory import changes
    entries = []
    for change in changes(repo, *paths):
        entries.append((change.status, change.path))
        if change.source is not None and 'R' in change.status:
            entries.append(('D ', change.source))
    return entries


def git_dirty(repo: Path) -> set[str]:
    return {p for _, p in git_status_entries(repo)}


def _etime_seconds(etime: str) -> int:
    """ps etime is [[dd-]hh:]mm:ss — parse it rather than string-matching."""
    days = 0
    if "-" in etime:
        d, etime = etime.split("-", 1)
        days = int(d)
    parts = [int(x) for x in etime.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts[-3:]
    return days * 86400 + h * 3600 + m * 60 + s


# --------------------------------------------------------------------------
# preflight
# --------------------------------------------------------------------------

def scan_processes() -> dict:
    """Classify stray processes into kill / flag / preserve. Never guesses."""
    rc, out, _ = _run(["ps", "-eo", "pid,ppid,etime,command"])
    kill, flag = [], []
    if rc != 0:
        return {"error": "ps failed", "kill": [], "flag": []}

    rows = []
    for line in out.splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, etime, cmd = parts
        try:
            rows.append((int(pid), int(ppid), _etime_seconds(etime), cmd))
        except ValueError:
            continue
    parent = {p: pp for p, pp, _, _ in rows}
    command = {p: c for p, _, _, c in rows}

    def ancestors(pid: int) -> list[int]:
        chain, seen = [], set()
        while pid in parent and pid not in seen and pid > 1:
            seen.add(pid)
            pid = parent[pid]
            chain.append(pid)
        return chain

    # This session's own CLI: the nearest `claude` ancestor of this process.
    # Two sessions on one machine share everything above their CLI, so a
    # common ancestor alone proves nothing (2026-10-18: another session's
    # vitest runs were killed as "this session's").
    own_cli = next((a for a in ancestors(os.getpid())
                    if re.search(r"(^|/)claude(\s|$)", command.get(a, ""))), None)

    for pid_i, ppid_i, age, cmd in rows:
        if pid_i == os.getpid() or MCP_RE.search(cmd):
            continue

        rec = {"pid": pid_i, "ppid": ppid_i, "age_s": age, "command": cmd[:160]}
        if DEV_SERVER_RE.search(cmd):
            if ppid_i == 1:
                rec["reason"] = "orphaned dev server"
                kill.append(rec)
            elif own_cli is not None and own_cli in ancestors(pid_i):
                # Under this session's own CLI, which is ending anyway.
                rec["reason"] = "dev server"
                kill.append(rec)
            else:
                rec["reason"] = "dev server of another live session — left running"
                flag.append(rec)
        elif ppid_i == 1 and HOOK_WORKER_RE.search(cmd):
            rec["reason"] = "orphaned hook/CLI worker"
            kill.append(rec)
        elif ppid_i == 1 and " node" in f" {cmd}" and age > 3600:
            # Flag, never kill: cannot prove from here that it is a leak.
            rec["reason"] = "unexplained ppid=1 node process >1h — review"
            flag.append(rec)
    return {"kill": kill, "flag": flag}


def kill_processes(procs: list[dict], dry_run: bool) -> list[dict]:
    out = []
    for p in procs:
        if dry_run:
            out.append({**p, "killed": False, "dry_run": True})
            continue
        try:
            os.kill(p["pid"], signal.SIGTERM)
            out.append({**p, "killed": True})
        except ProcessLookupError:
            out.append({**p, "killed": False, "error": "already gone"})
        except PermissionError:
            out.append({**p, "killed": False, "error": "permission denied"})
    return out


def spaces() -> list[Path]:
    return sorted(p for p in DATACORE_ROOT.glob("[0-9]*-*") if p.is_dir())


def repo_status() -> list[dict]:
    """Every git repo in the installation, and whether it is clean and pushed."""
    repos = [DATACORE_ROOT] + [s for s in spaces() if (s / ".git").exists()]
    repos += [p.parent for p in DATACORE_ROOT.glob("[0-9]*-*/2-projects/*/.git")]
    repos += [p.parent for p in DATACORE_ROOT.glob(".datacore/dips/.git")]
    seen, out = set(), []
    for r in repos:
        key = str(r.resolve())
        if key in seen or not (r / ".git").exists():
            continue
        seen.add(key)
        _, dirty, _ = _run(["git", "status", "--porcelain"], cwd=r, timeout=30)
        _, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=r, timeout=30)
        rc, ahead, _ = _run(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=r, timeout=30)
        out.append({
            "repo": str(r.relative_to(DATACORE_ROOT)) if r != DATACORE_ROOT else ".",
            "branch": branch,
            "dirty_files": len([l for l in dirty.splitlines() if l.strip()]),
            "unpushed_commits": int(ahead) if rc == 0 and ahead.isdigit() else None,
            "has_upstream": rc == 0,
        })
    return out


def artifact_scan() -> dict:
    """§10 — files created/changed today across the installation, from git.

    Reads git rather than mtime: mtime catches every generated file and cache
    write, and the point is knowledge artifacts, not churn.
    """
    created, modified = [], []
    for code, path in git_status_entries(DATACORE_ROOT):
        (created if "?" in code or "A" in code else modified).append(path)
    docs = [p for p in created + modified if p.endswith((".md", ".org", ".yaml"))]
    return {
        "created": sorted(created)[:80],
        "modified": sorted(modified)[:80],
        "knowledge_docs": sorted(docs)[:80],
        "created_count": len(created),
        "modified_count": len(modified),
    }


def context_sync_check() -> dict:
    """§14 — did agents/commands/modules change, so CLAUDE.md tables are stale?"""
    changed = [p for _, p in git_status_entries(
        DATACORE_ROOT, ".datacore/agents", ".datacore/commands",
        ".datacore/modules", ".datacore/registry")]
    return {
        "registry_changed": bool(changed),
        "changed_paths": changed[:40],
        "action": ("rebuild context: python3 .datacore/lib/context_merge.py rebuild --path ."
                   if changed else "no agent/command registry changes — context in sync"),
    }


def cmd_preflight(dry_run: bool) -> dict:
    procs = scan_processes()
    killed = kill_processes(procs.get("kill", []), dry_run)

    # --data-dir: the archival script defaults to ~/Data, not this install.
    rc, arch_out, arch_err = _run(
        [sys.executable, str(LIB / "nightshift_archival.py"), "--all-spaces",
         "--data-dir", str(DATACORE_ROOT)] + (["--dry-run"] if dry_run else []), timeout=180)
    archival = {"ok": rc == 0, "output": (arch_out or arch_err)[-600:]}
    if rc == 127:
        archival["note"] = "nightshift_archival.py missing — reported, not skipped"

    rc, sess_out, sess_err = _run(
        [sys.executable, str(LIB / "session_archive.py"), "--json"], timeout=300)
    try:
        archive = json.loads(sess_out) if rc == 0 else {"status": "error", "error": sess_err}
    except json.JSONDecodeError:
        archive = {"status": "error", "error": (sess_out or sess_err)[:300]}

    return {
        "step": "preflight",
        "processes": {"killed": killed, "flagged": procs.get("flag", [])},
        "nightshift_archival": archival,
        "session_archive": archive,
        "context_sync": context_sync_check(),
        "artifacts": artifact_scan(),
        "repos": repo_status(),
    }


# --------------------------------------------------------------------------
# worktrees  (§8b)
# --------------------------------------------------------------------------

def worktree_rows() -> list[dict]:
    """Every linked worktree of the root, the spaces and the modules, once each.

    `mine` is this session's: its path carries the session id (scratch
    checkouts live under the session's own directory), or it holds a file this
    session wrote. Nothing else is this session's to remove -- the runner
    checkout and other sessions' worktrees look exactly as clean and pushed.
    """
    repos = [DATACORE_ROOT] + [s for s in spaces() if (s / ".git").exists()]
    repos += [p.parent for p in DATACORE_ROOT.glob(".datacore/modules/*/.git")]
    sid = session_key()
    wrote, _err = session_files()
    # Resolved ONCE: a long session wrote ~2,000 files, and resolving each of
    # them again for every worktree of every module took minutes.
    wrote = [os.path.realpath(f if os.path.isabs(f) else DATACORE_ROOT / f) for f in wrote]
    seen, rows = set(), []
    for repo in repos:
        rc, out, _ = _run(["git", "worktree", "list", "--porcelain"], cwd=repo, timeout=30)
        if rc != 0:
            continue
        blocks = [b for b in out.split("\n\n") if b.strip()]
        for block in blocks[1:]:            # the first is the main checkout
            fields = dict((l.split(" ", 1) + [""])[:2] for l in block.splitlines())
            path = Path(fields.get("worktree", ""))
            key = str(path.resolve()) if path.exists() else str(path)
            if not fields.get("worktree") or key in seen:
                continue
            seen.add(key)
            inside = any(f.startswith(key + os.sep) for f in wrote)
            rows.append({"repo": str(repo), "path": str(path),
                         "branch": fields.get("branch", "").replace("refs/heads/", "") or "(detached)",
                         "locked": "locked" in fields, "missing": "prunable" in fields or not path.exists(),
                         "mine": (sid and sid in str(path)) or inside})
    return rows


def cmd_worktrees(dry_run: bool) -> dict:
    """Remove this session's own worktrees that lose nothing by going.

    Removed only when clean (no change, no untracked file) and HEAD is on a
    remote, with `git worktree remove` -- which itself refuses a dirty or
    locked tree. Everything of this session's that stays is reported with its
    reason; other sessions' worktrees are listed and never touched.
    """
    removed, kept, others = [], [], []
    for row in worktree_rows():
        path = row["path"]
        if not row["mine"]:
            others.append({"path": path, "branch": row["branch"]})
            continue
        if row["missing"]:
            kept.append({**row, "reason": "directory is gone; `git worktree prune` in its repository clears the entry"})
            continue
        if row["locked"]:
            kept.append({**row, "reason": "locked"})
            continue
        _, dirty, _ = _run(["git", "status", "--porcelain"], cwd=Path(path), timeout=30)
        if dirty.strip():
            kept.append({**row, "reason": f"uncommitted changes ({len(dirty.splitlines())} path(s))"})
            continue
        _, remotes, _ = _run(["git", "branch", "-r", "--contains", "HEAD"], cwd=Path(path), timeout=30)
        if not remotes.strip():
            kept.append({**row, "reason": "HEAD is not on any remote: push it, or remove it by hand"})
            continue
        if dry_run:
            removed.append(row)
            continue
        rc, _, err = _run(["git", "worktree", "remove", path], cwd=Path(row["repo"]), timeout=60)
        if rc == 0:
            removed.append(row)
        else:
            kept.append({**row, "reason": f"git worktree remove refused: {err.strip()[:200]}"})
    return {"step": "worktrees", "dry_run": dry_run, "removed": removed,
            "kept": kept, "others": others}


# --------------------------------------------------------------------------
# meta  (§9)
# --------------------------------------------------------------------------

def cmd_meta() -> dict:
    """Session meta-analysis counters, read from the archive rather than recounted.

    §9 used to ask the model to tally corrections, artifacts and token cost from
    memory of a conversation it had partly compacted away. These come from the
    transcript, so they are right even when the session was long.
    """
    sid = session_key()
    hits = list(ARCHIVE_DIR.glob(f"*/{sid}/meta.json"))
    meta_path = hits[0] if hits else None
    if not meta_path:
        if not has_archivable_transcript(sid):
            return {"step": "meta", "not_applicable": True,
                    "error": "not applicable here — this harness keeps no transcript "
                             "Datacore can count from"}
        return {"step": "meta", "error": "session not archived yet — run preflight first"}

    m = json.loads(meta_path.read_text())
    t, st = m.get("tokens", {}), m.get("subagent_tokens", {})
    billable = (t.get("input_tokens", 0) + t.get("cache_creation_input_tokens", 0)
                + t.get("output_tokens", 0))
    return {
        "step": "meta",
        "session_id": m["session_id"],
        "date": m["date"],
        "turns": m.get("turns"),
        "user_turns": m.get("user_turns"),
        # The §10 narrative's `phases` must cover every one of these days.
        "owner_days": m.get("owner_days"),
        "compactions": m.get("compactions"),
        "tool_calls": m.get("tool_call_total"),
        "tool_breakdown": dict(list((m.get("tool_calls") or {}).items())[:10]),
        "agents_spawned": m.get("agents_spawned"),
        "output_tokens": t.get("output_tokens", 0),
        "subagent_output_tokens": st.get("output_tokens", 0),
        "billable_tokens": billable,
        "files_modified": m.get("files_modified", []),
        "spaces_touched": m.get("spaces_touched", []),
        "archive_path": str(meta_path.parent),
    }


# --------------------------------------------------------------------------
# finalize  (§13)
# --------------------------------------------------------------------------

def session_files() -> tuple[list[str], str | None]:
    """Absolute paths this session wrote.

    Two sources, either enough: the archived transcript's `files_modified` (Claude
    Code: main thread and subagents), and the list the harness recorded itself
    with `files --add` (every other harness, which has no transcript here). When
    neither exists the answer is NO_FILE_LIST outside Claude Code — "cannot tell",
    which the audit reports as not applicable — and still an error inside it,
    where the transcript exists and a missing archive is a real failure.
    """
    recorded = recorded_files()
    sid = session_key()
    hits = list(ARCHIVE_DIR.glob(f"*/{sid}/meta.json"))
    if hits:
        try:
            raw = json.loads(hits[0].read_text()).get("files_modified", [])
        except (OSError, ValueError) as e:
            return [], f"unreadable meta: {e}"
        mine = [_anchor(f) for f in raw]
        return mine + [f for f in recorded if f not in mine], None
    if recorded:
        return recorded, None
    if has_archivable_transcript(sid):
        return [], "session not archived — run preflight first"
    return [], NO_FILE_LIST


def _anchor(f: str) -> str:
    """Promote a relative write-target to the absolute path it names.

    A session that edits through `cd ~/Data && sed -i ... .datacore/lib/x.py`
    archives the target as written — relative. Every consumer here buckets by
    absolute prefix, so such an entry matches no repo and lands in
    `unversioned`: reported as "no push will ever carry this" about a file
    sitting tracked and dirty in the root repo, which is precisely backwards.
    Only promote when the path resolves to something that exists; a relative
    entry that does not is left alone, so nothing that used to be reported
    stops being reported.
    """
    if os.path.isabs(f):
        return f
    cand = DATACORE_ROOT / f
    return str(cand) if cand.exists() else f


def _default_branch_ok(repo: Path) -> tuple[bool, str]:
    """Refuse to push from a non-default branch.

    `./sync` learned this the expensive way: the warning fired correctly for two
    months while 610 commits piled up on a feature branch in 5-plur — 52
    zettels, every weekly content calendar since mid-June — all pushed, none on
    main, none visible to anyone. A warning nobody reads is not a guard.
    """
    _, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, timeout=30)
    if branch in ("main", "master"):
        return True, branch
    if os.environ.get("DATACORE_SYNC_ALLOW_BRANCH") == "1":
        return True, branch
    return False, branch


def finalize_session_scope(dry_run: bool, allow_journal_shrink: bool = False) -> dict:
    """Commit and push ONLY what this session touched.

    `./sync push` stages everything with `git add --ignore-removal .` and
    commits it as "Sync: <date>". Correct for a single-session day, wrong the
    moment two sessions are open: one session's wrap-up sweeps up the other's
    half-finished work and pushes it. Scoping to the archived `files_modified`
    fixes that — and the files another session touched are REPORTED, never
    silently dropped, because "I left 4 files behind" and "there was nothing to
    do" must not look the same.
    """
    mine, err = session_files()
    if err:
        return {"scope": "session", "error": err, "pushes": [],
                "note": "refusing to guess which files are this session's"}

    # Bucket the session's files by the repo that owns them.
    repos = [DATACORE_ROOT] + [s for s in spaces() if (s / ".git").exists()]
    project_repos = [p.parent for p in DATACORE_ROOT.glob("[0-9]*-*/2-projects/*/.git")]
    by_repo: dict[Path, list[str]] = {}
    in_project: list[str] = []
    unversioned: list[str] = []
    for f in mine:
        fp = Path(f)
        if any(str(fp).startswith(str(pr) + os.sep) for pr in project_repos):
            in_project.append(f)          # code repos are never auto-committed
            continue
        owner = max((r for r in repos if str(fp).startswith(str(r) + os.sep)),
                    key=lambda r: len(str(r)), default=None)
        if owner:
            by_repo.setdefault(owner, []).append(f)
        else:
            # Touched by this session but owned by no repo — outside ~/Data, or
            # inside it but unreachable to git (`.claude/` is behind a symlink,
            # so `git ls-files` reports "beyond a symbolic link"). No scope will
            # ever push these. Silence here is how a launchd plist or a hook
            # config change survives only on one machine.
            unversioned.append(f)

    results = []
    for repo, files in sorted(by_repo.items(), key=lambda kv: str(kv[0])):
        dirty = git_dirty(repo)
        rel_mine = {str(Path(f).relative_to(repo)) for f in files}
        staged = sorted(rel_mine & dirty)
        others = sorted(dirty - rel_mine)

        # A session file that is not dirty is EITHER already committed OR
        # invisible to git — ignored, or behind a symlink (`.claude/` reports
        # "beyond a symbolic link"). Those two look identical here and must not.
        # Without this check the invisible ones fell out of every bucket and
        # were reported nowhere, which is the precise failure this scoping
        # exists to prevent.
        quiet = sorted(rel_mine - dirty)
        already_committed: list[str] = []
        if quiet:
            _, tracked_out, _ = _run(["git", "ls-files", "-z", "--"] + quiet,
                                     cwd=repo, timeout=60, strip=False)
            tracked = {p for p in tracked_out.split("\0") if p}
            invisible = [str(repo / q) for q in quiet if q not in tracked]
            if invisible:
                unversioned.extend(invisible)
            # Tracked and clean = committed already, quite possibly by something
            # OTHER than this session. `ledger_transport.py` autosaves with
            # `git add -A` before every converge and the converge pushes, so a
            # scheduled job can publish this session's in-progress tree without
            # anyone running a command. Counting these is what makes the buckets
            # sum to the session's file count instead of quietly falling short.
            already_committed = [q for q in quiet if q in tracked]

        entry = {
            "repo": str(repo.relative_to(DATACORE_ROOT)) if repo != DATACORE_ROOT else ".",
            "session_files_staged": staged,
            "left_for_other_sessions": others,
            "already_committed": already_committed,
        }
        from gitsync import by_hand
        if by_hand(repo):
            entry.update(ok=None, note="synced by hand (.datacore/sync-phase says manual): "
                                       "not committed or pushed here; a person syncs it")
            results.append(entry)
            continue
        if not staged:
            entry["ok"] = None
            # DO NOT ASSERT ATTRIBUTION FROM AN EMPTY SET. When the session's
            # file list is empty — which happens whenever its edits went through
            # Bash rather than Edit/Write — every dirty file looks like somebody
            # else's, and "nothing of this session's is dirty here" is emitted
            # with total confidence while being exactly wrong. Observed
            # 2026-09-21: this session's own journal and inbox were reported as
            # left_for_other_sessions, minutes after it wrote them.
            #
            # A phrasing that reads as correct is worse than silence, because a
            # reader has no reason to doubt it.
            if not mine and others:
                entry["note"] = (
                    f"cannot determine which of {len(others)} dirty file(s) belong to "
                    "this session — its file list is empty. Commit by hand after "
                    "checking `git diff --numstat`."
                )
                entry["attribution"] = "unknown"
            else:
                entry["note"] = (f"nothing of this session's is dirty here "
                                 f"({len(others)} other file(s) untouched)")
            results.append(entry)
            continue

        ok_branch, branch = _default_branch_ok(repo)
        entry["branch"] = branch
        if not ok_branch:
            entry["ok"] = False
            entry["note"] = (f"REFUSED — HEAD is on '{branch}', not the default branch. "
                             "Anything pushed from here lands where no one reads it. "
                             "Merge to main, open a PR, or set DATACORE_SYNC_ALLOW_BRANCH=1.")
            results.append(entry)
            continue

        # A push carries every earlier unpushed commit on the branch — that is
        # git, not a choice. Say so rather than implying the push was scoped.
        _, ahead, _ = _run(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=repo, timeout=30)
        entry["preexisting_unpushed_commits"] = int(ahead) if ahead.isdigit() else 0

        # REFUSE TO COMMIT A JOURNAL THAT LOST A SECTION. Checked before the
        # commit, not after: once it is pushed the damage is on the shared
        # remote and every other machine pulls it.
        lost_here = [] if allow_journal_shrink else journal_damage_in_worktree(repo, staged)
        if lost_here:
            entry["ok"] = False
            entry["note"] = ("REFUSED — a journal in this commit would LOSE content: "
                             + "; ".join(lost_here)
                             + ". A journal is append-only: your entry is an addition, and "
                             "no other session's section may disappear. If a writer subagent "
                             "is still running, wait for it — /wrap-up §8 must not run "
                             "until §5's coordinator has returned. To recover the file: "
                             "git checkout -- <path>. To commit anyway, having diffed it "
                             "yourself: finalize --allow-journal-shrink.")
            results.append(entry)
            continue

        if dry_run:
            entry["ok"] = None
            entry["note"] = "dry run — would stage, commit and push the listed files only"
            results.append(entry)
            continue

        # Never stage a path that is gone from disk. `git add` on a missing file
        # stages a DELETION — the shape of the 2026-07-24 git_fleet_sync incident,
        # where committing every porcelain entry propagated 110 files' deletion
        # fleet-wide under a message that counted them as landed work. Edit/Write
        # paths normally exist, but a later `rm` in the same session would turn a
        # scoped push into a scoped delete.
        vanished = [f for f in staged if not (repo / f).exists()]
        if vanished:
            staged = [f for f in staged if f not in vanished]
            entry["deleted_not_staged"] = vanished
            entry["deletion_note"] = ("these were edited then removed this session — "
                                      "NOT staged; delete them deliberately if intended")
            entry["session_files_staged"] = staged
        if not staged:
            entry["ok"] = None
            entry["note"] = "only deletions remained — nothing staged"
            results.append(entry)
            continue

        rc, _, add_err = _run(["git", "add", "--"] + staged, cwd=repo, timeout=120)
        if rc != 0:
            entry.update(ok=False, note=f"git add failed: {add_err[:200]}")
            results.append(entry)
            continue

        msg = f"Session {date.today().isoformat()}: {len(staged)} file(s)"
        rc, _, c_err = _run(["git", "commit", "-m", msg], cwd=repo, timeout=120)
        if rc != 0:
            # A rejected commit followed by a "successful" push is the exact
            # failure ./sync's safety check 3 exists to stop.
            entry.update(ok=False,
                         note=f"COMMIT REJECTED (likely a pre-commit hook) — nothing "
                              f"staged was saved or pushed: {c_err[:200]}")
            results.append(entry)
            continue

        rc, p_out, p_err = _run(["git", "push"], cwd=repo, timeout=300)
        entry["ok"] = rc == 0
        entry["output"] = (p_out or p_err)[-300:]
        if rc != 0:
            entry["note"] = "commit saved locally; push failed — /tomorrow retries"
        results.append(entry)

    return {
        "scope": "session",
        "session_file_count": len(mine),
        "pushes": results,
        "skipped_project_repos": in_project,
        "project_repo_note": ("code repos are never auto-committed — commit and push "
                              "these yourself or open a PR" if in_project else None),
        "unversioned": unversioned,
        "unversioned_note": ("outside any git repo (or unreachable to git) — these "
                             "changes exist on this machine only and no push will "
                             "carry them" if unversioned else None),
    }


def journal_damage_in_worktree(repo: Path, rel_paths: list[str]) -> list[str]:
    """Journal paths whose pending change DELETES a section heading.

    Same signal as `journal_sections_lost`, asked one step earlier: before the
    commit rather than after it. A journal is append-only by convention, so a
    heading that is removed and not re-added means a whole section stopped
    existing -- someone else's session entry, usually.

    This is the guard for the 2026-09-08 loss. The main session ran
    `git add <journal> && git commit && git push` while a writer subagent was
    still working, staging a mid-write tree without ever diffing it. Nothing
    between the write and the remote asked what was in the file.
    """
    journals = [r for r in rel_paths
                if "/journal/" in f"/{r}" or "/notes/journals/" in f"/{r}"]
    lost: list[str] = []
    for rel in journals:
        rc, diff, _ = _run(["git", "diff", "HEAD", "--unified=0", "--", rel],
                           cwd=repo, timeout=60, strip=False)
        if rc != 0 or not diff:
            continue
        _, before, _ = _run(["git", "show", f"HEAD:{rel}"], cwd=repo, timeout=60, strip=False)
        try:
            after = (repo / rel).read_text()
        except OSError:
            after = ""
        gone = headings_lost(before, after)
        if gone:
            lost.append(f"{rel}: {len(gone)} heading(s) removed — {'; '.join(gone[:3])}")
            continue

        # SHRINKING IS DAMAGE TOO. A heading check alone misses a write caught
        # mid-file that drops body lines while leaving every heading standing:
        # measured 2026-09-08, a journal going 0 insertions / 4 deletions with
        # all headings intact passed the heading check untouched. Journals are
        # append-only by convention, so a net loss of lines is not an ordinary
        # edit -- it is either a mid-write commit or a rewrite, and both want a
        # human to look before they reach the shared remote.
        rc3, stat, _ = _run(["git", "diff", "HEAD", "--numstat", "--", rel],
                            cwd=repo, timeout=60)
        if rc3 == 0 and stat:
            parts = stat.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                ins, dele = int(parts[0]), int(parts[1])
                if dele > ins:
                    lost.append(f"{rel}: net loss of {dele - ins} line(s) "
                                f"(+{ins}/-{dele}) with no heading removed")
    return lost


def cmd_finalize(dry_run: bool, scope: str = "session",
                 allow_journal_shrink: bool = False) -> dict:
    if scope == "session":
        out = finalize_session_scope(dry_run, allow_journal_shrink)
    else:
        # `./sync push` is retired (datacore#21/#28/#31/#39): the transport
        # converges every registered knowledge repo and fast-forwards code
        # repos, and it never commits a code repo for you.
        results = []
        if dry_run:
            results.append({"target": "ledger_transport sync", "ok": None, "dry_run": True})
        else:
            sys.path.insert(0, str(LIB))
            from ledger_transport import HUMAN_NEEDED, sync_outcomes
            for name, cat, outcome in sync_outcomes(DATACORE_ROOT):
                results.append({"target": name, "category": cat, "outcome": outcome,
                                "ok": outcome not in HUMAN_NEEDED})
        out = {"scope": "all", "pushes": results}

    # Index the journal to the knowledge DB (old §11). Path was wrong in the
    # spec for an unknown length of time — `~/.datacore/lib/` does not exist.
    rc, jo, je = _run([sys.executable, str(LIB / "journal_parser.py"),
                       "--sync", "--space", "personal"], timeout=180)
    out["journal_index"] = {"ok": rc == 0, "output": (jo or je)[-400:]}

    out["step"] = "finalize"
    out["repos_after"] = repo_status()
    return out


# --------------------------------------------------------------------------
# audit  (§16 + §18)
# --------------------------------------------------------------------------

def session_scope_rows(mine: list[str], repos: list[dict]) -> tuple[dict, str]:
    """Score this session's files; describe everything else.

    `mine` are absolute paths from the session archive; `repos` is
    repo_status(). A session file counts against the session when it is
    still dirty in its repo, or when the repo that owns it has unpushed
    commits. Project repos are never auto-committed, so a session file
    inside one is reported, not scored. Repos this session did not touch
    are described in the second value and never fail the audit."""
    status = {r["repo"]: r for r in repos}
    project_repos = [p.parent for p in DATACORE_ROOT.glob("[0-9]*-*/2-projects/*/.git")]
    owners = [DATACORE_ROOT] + [s for s in spaces() if (s / ".git").exists()]
    by_repo: dict[str, set[str]] = {}
    in_project: list[str] = []
    for f in mine:
        fp = Path(f)
        if any(str(fp).startswith(str(pr) + os.sep) for pr in project_repos):
            in_project.append(str(fp))
            continue
        owner = max((r for r in owners if str(fp).startswith(str(r) + os.sep)),
                    key=lambda r: len(str(r)), default=None)
        if owner is None:
            continue                       # unversioned: finalize reports these
        name = str(owner.relative_to(DATACORE_ROOT)) if owner != DATACORE_ROOT else "."
        by_repo.setdefault(name, set()).add(str(fp.relative_to(owner)))
    uncommitted, unpushed = [], []
    from gitsync import by_hand
    for name, rel in sorted(by_repo.items()):
        repo = DATACORE_ROOT if name == "." else DATACORE_ROOT / name
        if by_hand(repo):
            continue  # finalize left it for a person (synced by hand): not scored
        left = sorted(rel & git_dirty(repo))
        if left:
            uncommitted.append(f"{name}: {left[:3]}")
        if status.get(name, {}).get("unpushed_commits"):
            unpushed.append(f"{name}: {status[name]['unpushed_commits']} commit(s)")
    ok = not uncommitted and not unpushed
    if ok:
        detail = (f"{len(by_repo)} repo(s) this session touched are clean and pushed"
                  + (f"; {len(in_project)} file(s) in project repos left to their owner" if in_project else ""))
    else:
        detail = "; ".join((["uncommitted " + ", ".join(uncommitted)] if uncommitted else [])
                           + (["unpushed " + ", ".join(unpushed)] if unpushed else []))
    other_dirty = [r["repo"] for r in repos if r["dirty_files"] and r["repo"] not in by_repo]
    other_unpushed = [r["repo"] for r in repos if r["unpushed_commits"] and r["repo"] not in by_repo]
    others = ("nothing dirty or unpushed outside this session's repos" if not (other_dirty or other_unpushed)
              else f"dirty: {other_dirty}; unpushed: {other_unpushed} — other sessions or project checkouts, not scored")
    return {"ok": ok, "detail": detail}, others


def journal_sections_lost() -> list[str]:
    """Today's commits that DELETED a section heading from a journal.

    WHY THIS EXISTS. On 2026-09-08 a wrap-up committed and pushed a journal
    that had lost 269 lines -- four unrelated sessions' entries -- and this
    audit still passed 6/6. Every check it had asks whether a commit exists
    and reached the remote. None asks what the commit CONTAINED, so a
    destructive commit is indistinguishable from a correct one.

    Journals are append-only by convention: a session adds its own entry and
    leaves every other session's alone. So the signal is not "lines were
    removed" -- a reformat or a typo fix removes lines -- it is "a `## ` or
    `### ` heading was removed", which means a whole section stopped existing.
    That keeps the check quiet on ordinary edits and loud on the one thing
    that actually destroys someone else's work.

    Reports rather than judges intent: a deliberate repair also deletes
    headings, and the point is that a human looks.
    """
    today = date.today().isoformat()
    paths = [f"*journal/{today}.md", f"*notes/journals/{today}.md"]
    out: list[str] = []
    repos = [DATACORE_ROOT] + [s_ for s_ in spaces() if (s_ / ".git").exists()]
    for repo in repos:
        rc, shas, _ = _run(["git", "log", "--no-merges", "--since=midnight", "--format=%H", "--"]
                           + paths, cwd=repo)
        if rc != 0 or not shas:
            continue
        for sha in shas.splitlines():
            sha = sha.strip()
            if not sha:
                continue
            rc2, names, _ = _run(["git", "show", "--name-only", "--format=", sha, "--"] + paths,
                                 cwd=repo)
            if rc2 != 0:
                continue
            lost: list[str] = []
            for rel in [n for n in names.splitlines() if n.strip()]:
                _, before, _ = _run(["git", "show", f"{sha}^:{rel}"], cwd=repo, strip=False)
                _, after, _ = _run(["git", "show", f"{sha}:{rel}"], cwd=repo, strip=False)
                lost += headings_lost(before, after)
            if lost:
                out.append(f"{repo.name} {sha[:8]} removed "
                           f"{len(lost)} heading(s): {'; '.join(lost[:3])}")
    return out


#: Blocks whose owner replaces them whole, subsections included. The /today
#: briefing is ONE `## Daily Briefing` section that is "replaced in-place with
#: fresh content" (commands/today.md), and a stub briefing's parts (Facts,
#: Actionable Mail) differ from a full one's (Good Morning, The World). Flagging
#: those as lost scored a routine re-brief as destroyed work (2026-09-30).
REGENERATED_BLOCKS = ("## Daily Briefing",)


def headings_lost(before: str, after: str) -> list[str]:
    """Headings in `before` that are gone from `after`: a section stopped existing.

    Removed AND still present elsewhere is a rewrite in place, not a loss. A
    subsection of a REGENERATED_BLOCKS block that is itself still there is that
    block's owner rewriting it, not a loss either; losing the block itself is.
    """
    kept = {ln.strip() for ln in after.splitlines() if ln.startswith("#")}
    lost, parent = [], None
    for ln in before.splitlines():
        if not ln.startswith("#"):
            continue
        h = ln.strip()
        if h.startswith("## ") or h.startswith("# "):
            parent = h
        if h in kept:
            continue
        if parent in REGENERATED_BLOCKS and parent != h and parent in kept:
            continue
        lost.append(h)
    return lost


def cmd_audit(final: bool = False) -> dict:
    today = date.today().isoformat()
    checks = []

    def check(name, ok, detail="", na=False):
        """`na`: this check cannot be judged in this harness. It is reported as
        'not applicable here' with its reason — neither a failure nor a pass."""
        if na:
            checks.append({"check": name, "pass": None, "status": "n/a",
                           "detail": f"not applicable here — {detail}"})
        else:
            checks.append({"check": name, "pass": bool(ok),
                           "status": "pass" if ok else "fail", "detail": detail})

    personal = DATACORE_ROOT / "0-personal" / "journal" / f"{today}.md"
    alt = DATACORE_ROOT / "0-personal" / "notes" / "journals" / f"{today}.md"
    check("personal journal written", personal.exists() or alt.exists(),
          str(personal if personal.exists() else alt))

    space_journals = [str(p.relative_to(DATACORE_ROOT))
                      for s in spaces()
                      for p in [s / "journal" / f"{today}.md"] if p.exists()]
    # Every space this session wrote to needs today's entry (DAY-8). Until
    # 2026-09-27 this check passed unconditionally.
    mine, err = session_files()
    worked = set()
    for f in mine:
        try:
            top = Path(f).resolve().relative_to(DATACORE_ROOT.resolve()).parts[:1]
        except ValueError:
            continue
        if top and re.match(r"^\d+-", top[0]) and (DATACORE_ROOT / top[0]).is_dir():
            worked.add(top[0])
    unjournalled = sorted(
        s for s in worked
        if not any((DATACORE_ROOT / s / d / f"{today}.md").exists() for d in ("journal", "notes/journals")))
    cannot_tell = err == NO_FILE_LIST
    if cannot_tell:
        check("space journals", None, f"{err}; {len(space_journals)} written: {space_journals}",
              na=True)
    elif err:
        check("space journals", False, f"cannot tell which spaces this session worked in: {err}")
    else:
        check("space journals", not unjournalled,
              f"no journal entry today in {', '.join(unjournalled)}" if unjournalled
              else f"{len(space_journals)} written: {space_journals}")

    sid = session_key()
    archived = bool(list(ARCHIVE_DIR.glob(f"*/{sid}/meta.json")))
    if archived or has_archivable_transcript(sid):
        check("session archived", archived,
              "learning sweep will pick it up" if archived else "run preflight")
    else:
        # Only Claude Code and Antigravity transcripts are archived; elsewhere
        # there is nothing to copy. Not a pass: the nightly learning sweep will
        # not see this session.
        check("session archived", None, "this harness keeps no transcript Datacore can "
              "archive, so the nightly learning sweep will not see this session", na=True)

    # SESSION SCOPE, like finalize. "All repos pushed" and "no uncommitted
    # work" used to count every repo under the root, so a wrap-up that had
    # committed and pushed everything it touched still scored 4/6 whenever
    # another session, or the owner's own project checkout, was dirty. The
    # audit asserts what this session was responsible for; what belongs to
    # other sessions is reported, never scored (2026-09-07).
    mine, err = session_files()
    repos = repo_status()
    own, others = session_scope_rows(mine, repos)
    if cannot_tell:
        check("session work committed and pushed", None, err, na=True)
    elif err:
        check("session work committed and pushed", False, err)
    else:
        check("session work committed and pushed", own["ok"], own["detail"])
    check("other sessions' work left alone", True, others)

    lost = journal_sections_lost()
    check("no journal section destroyed today", not lost,
          "; ".join(lost) if lost else "today's journal commits only added sections")

    # SESSION SCOPE here too. A registry file another session is editing is that
    # session's to rebuild context for; scoring it here failed a Codex wrap-up
    # (2026-09-30) for a change it never made. Reported, not scored.
    cs = context_sync_check()
    changed = cs.get("changed_paths") or []
    if not cs.get("registry_changed"):
        check("context in sync", True, cs.get("action", ""))
    else:
        mine_rel = set()
        for f in mine:
            try:
                mine_rel.add(str(Path(f).resolve().relative_to(DATACORE_ROOT.resolve())))
            except ValueError:
                pass
        own_changes = [p for p in changed if p in mine_rel]
        other_changes = [p for p in changed if p not in mine_rel]
        if own_changes:
            check("context in sync", False, f"{cs['action']} (this session changed {own_changes})")
        elif err or not mine:
            check("context in sync", None, f"cannot tell whose registry change this is "
                  f"({changed}); if it is this session's: {cs['action']}", na=True)
        else:
            check("context in sync", True, f"this session changed no registry file; "
                  f"other sessions' registry changes, not scored: {other_changes}")

    left = [r for r in worktree_rows() if r["mine"] and not r["missing"]]
    check("session worktrees removed", not left,
          "left: " + ", ".join(r["path"] for r in left) + " (run `wrap_up_mechanics.py worktrees`)"
          if left else "this session has no worktree left")

    if final:
        # Run after `report --journal`. These are file checks, so they hold in
        # any harness — the PreToolUse hook that enforces the same thing exists
        # only in Claude Code.
        from wrap_up_report import MARKER
        jp = personal_journal()
        text = jp.read_text() if jp.exists() else ""
        check("consolidated report in journal", MARKER.format(sid=session_key()) in text,
              str(jp) if jp.exists() else "journal missing")
        for sec in ("Wrap-up Checklist Audit", "Token Cost", "Session Meta-Analysis"):
            check(f"journal has '{sec}'", sec in text, str(jp))

    na = [c for c in checks if c["status"] == "n/a"]
    return {
        "step": "audit",
        "date": today,
        "harness": detect_harness(),
        "checks": checks,
        "passed": sum(1 for c in checks if c["status"] == "pass"),
        # `total` counts the checks that apply here; the rest are listed, not hidden.
        "total": len(checks) - len(na),
        "failed": [c for c in checks if c["status"] == "fail"],
        "not_applicable": na,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("step", choices=["files", "preflight", "meta", "finalize", "worktrees",
                                    "audit", "report"])
    ap.add_argument("--add", nargs="+", metavar="PATH",
                    help="files only: record paths this session wrote (harnesses with no "
                         "Claude transcript); without it, list what is recorded")
    ap.add_argument("--final", action="store_true",
                    help="audit only: also assert the rendered report and checklist reached "
                         "today's journal (run after `report --journal`)")
    ap.add_argument("--input", help="report only: narrative JSON file, or - for stdin")
    ap.add_argument("--journal", action="store_true",
                    help="report only: also append the journal form to today's personal journal")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-journal-shrink", action="store_true",
                    help="finalize only: commit a journal that loses lines or a section "
                         "anyway. The refusal exists because /wrap-up §8 can run while a "
                         "journal writer is mid-file; pass this only after diffing the "
                         "file yourself and confirming the loss is intended.")
    ap.add_argument("--scope", choices=["session", "all"], default="session",
                    help="finalize only: 'session' commits just this session's files "
                         "(default); 'all' delegates to ./sync push, which stages "
                         "everything dirty including other sessions' work")
    args = ap.parse_args()

    if args.step == "report":
        return cmd_report(args.input, args.journal)
    if args.step == "files":
        print(json.dumps(cmd_files(args.add or []), indent=2))
        return 0
    if args.step == "preflight":
        result = cmd_preflight(args.dry_run)
    elif args.step == "meta":
        result = cmd_meta()
    elif args.step == "finalize":
        result = cmd_finalize(args.dry_run, args.scope, args.allow_journal_shrink)
    elif args.step == "worktrees":
        result = cmd_worktrees(args.dry_run)
    else:
        result = cmd_audit(args.final)

    save_step(result)
    print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_report(input_path: str | None, journal: bool) -> int:
    """Print the §10 report exactly as the template, from saved steps + narrative JSON.

    Prints the report text (not JSON) on stdout; journal status on stderr.
    Exit 2 when the narrative is missing required fields — named, never padded.
    """
    from wrap_up_report import MARKER, ReportInputError, render, render_journal

    if not input_path:
        print("report needs --input <narrative.json> (or - for stdin)", file=sys.stderr)
        return 2
    raw = sys.stdin.read() if input_path == "-" else Path(input_path).read_text()
    try:
        narrative = json.loads(raw)
    except ValueError as e:
        print(f"narrative JSON unreadable: {e}", file=sys.stderr)
        return 2
    mech = load_steps()
    try:
        text = render(narrative, mech)
    except ReportInputError as e:
        print(f"REFUSED — narrative missing: {e}", file=sys.stderr)
        return 2
    print(text, end="")

    if journal:
        sid = session_key()
        jp = personal_journal()
        existing = jp.read_text() if jp.exists() else ""
        if MARKER.format(sid=sid) in existing:
            print(f"journal: report for {sid} already in {jp} — not appended twice", file=sys.stderr)
            return 0
        jp.parent.mkdir(parents=True, exist_ok=True)
        with jp.open("a") as fh:
            fh.write(("\n" if existing and not existing.endswith("\n") else "") + "\n"
                     + render_journal(narrative, mech, sid))
        print(f"journal: appended to {jp}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
