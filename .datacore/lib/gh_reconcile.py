#!/usr/bin/env python3
"""
gh_reconcile.py — org-vs-GitHub reconciliation.

Scans open tasks (TODO, NEXT, WAITING, REVIEW) in inbox.org and next_actions.org
across all spaces for GitHub PR/issue references. Checks live state via `gh api`.
Marks tasks DONE if the referent is unambiguously closed (issue) or merged (PR),
and CANCELLED if a PR was closed without merging (TSK-4).

False-positive policy
---------------------
Only transitions to DONE when state is provably terminal:
  - pull request : merged_at is NOT None  (merged — a PR closed without merge is
                   CANCELLED, never DONE)
  - issue        : state == "closed" and state_reason is "completed" (or absent,
                   for issues closed before GitHub recorded a reason)
Open, draft, CHANGES_REQUESTED → no change. Never a false DONE.

Every ref must be proven: a ref whose lookup fails is unknown, and an unknown
ref blocks the close exactly as an open one does.  An issue closed "not
planned" or as a duplicate is terminal but not done: DIP-0009 rules "will not
do" is CANCELLED (the ledger dismisses it as `dropped`, never counted as
finished), so a task whose refs are all not-planned or duplicate becomes
CANCELLED, with :CANCEL_REASON: naming the issue.  Done and dropped refs
together prove neither and are left for a human.

The NIGHTSHIFT_OUTPUT archive check (an archived output closes a Review task
DONE) applies only to a task none of whose refs is open or unknown: in
practice, one with no GitHub ref at all.  The model is
DatacoreSpec/Reconcile.lean.

Writes go through org_transaction's serialized writer, and only if the file
still holds the text the decisions were made on: an edit made while the
lookups ran is never overwritten (the next run decides again).

Reference extraction
--------------------
Searched text for each task (conservative to minimise false positives):
  1. Heading title        — bare refs ("PR #NNN"), owner/repo#NNN, full URLs
  2. Tracking properties  — PR, LINK, ISSUE, GITHUB_ISSUE, GITHUB_PR, GITHUB_URL,
                            EPIC, BLOCKER, MERGE, PR_URL, ISSUE_URL
  3. Full GitHub URLs     — also extracted from any property value or body line
     (URLs are unambiguous enough to search everywhere)

Informational properties like CONTEXT, ACCEPTANCE_CRITERIA, BOOTSTRAP, RESULT
are NOT searched for bare refs to prevent accidental closures of tasks that
merely mention a PR for context.

A bare "PR #NNN" / "issue #NNN" is resolved against the space's default repo
only when the task does not itself say which repo NNN belongs to.  If a full
URL of the same kind (anywhere on the task) or an owner/repo#NNN (title,
tracking property) carries the same number, the bare mention is that reference
said short and adds no second lookup.

Config
------
~/.datacore/config/gh-reconcile.yaml  (optional)
Allows overriding the per-space "default GitHub repo" used to resolve bare refs
like "PR #123".  Useful when a space's git remote differs from the repo its
tasks track (e.g. 5-plur space remote is plur-ai/plur-space, but the tasks
track plur-ai/plur).

Usage
-----
    python3 gh_reconcile.py [--data-dir DIR] [--dry-run] [--verbose]
    python3 gh_reconcile.py --verify-patterns   # show what refs would be found
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from org_transaction import RecoveryRequired, serialized, watch_file, write_org_text  # noqa: E402

log = logging.getLogger("gh_reconcile")

# ── States that are candidates for reconciliation ────────────────────────────
# REVIEW is open (DIP-0009 v2.0: TODO, NEXT, WAITING, REVIEW | DONE, ...): a task
# awaiting review of a PR closes when the PR lands (TSK-4).
OPEN_STATES = frozenset({"TODO", "NEXT", "WAITING", "REVIEW", "QUEUED"})

# ── Tracking properties: refs here are treated as "this task IS about the ref"
TRACKING_PROPS = frozenset({
    "PR", "LINK", "ISSUE", "GITHUB_ISSUE", "GITHUB_PR", "GITHUB_URL",
    "EPIC", "BLOCKER", "MERGE", "PR_URL", "ISSUE_URL",
})

# ── File-path properties: value is a path to read for GitHub refs ─────────────
FILE_PATH_PROPS = frozenset({
    "NIGHTSHIFT_OUTPUT",
})

# ── Informational properties: bare refs here are skipped ─────────────────────
SKIP_BARE_PROPS = frozenset({
    "CONTEXT", "ACCEPTANCE_CRITERIA", "BOOTSTRAP", "RESULT", "CANCEL_REASON",
    "DRAFT_NOTES", "STATUS_NOTE", "ACTION", "COMMUNITY_CHECK", "KEY_FILES",
    "TOOLS", "ROLE", "VENTURE", "EFFORT", "CREATED", "CLOSED", "ASSIGNEE",
    "ID", "SPACE", "ASSIGNEE", "NIGHTSHIFT_STATUS", "NIGHTSHIFT_RECONCILED",
    "NIGHTSHIFT_EXECUTOR", "NIGHTSHIFT_STARTED",
})

# ── GitHub URL patterns (unambiguous — always extract regardless of source) ──
RE_GH_PR_URL = re.compile(
    r"https://github\.com/([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+)/pull/(\d+)"
)
RE_GH_ISSUE_URL = re.compile(
    r"https://github\.com/([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+)/issues/(\d+)"
)

# ── Contextual bare-ref patterns (need space-repo to resolve) ────────────────
RE_PR_BARE = re.compile(r"\bPR\s*#(\d+)\b", re.IGNORECASE)
RE_ISSUE_BARE = re.compile(r"\bissue\s*#(\d+)\b", re.IGNORECASE)

# ── owner/repo#NNN  or  reponame#NNN  (e.g. plur-ai/plur#504, plur#842) ─────
RE_REPO_REF = re.compile(
    r"(?<![./])\b"                         # not preceded by . or /
    r"([a-zA-Z][a-zA-Z0-9_-]*"            # owner-or-repo  (no dots — avoids version strings)
    r"(?:/[a-zA-Z][a-zA-Z0-9_-]*)?"       # optional /repo
    r")#(\d+)\b"
)

# ── "REPONAME #NNN" — space before # (e.g. "PLUR #240", "enterprise #389") ───
# The existing RE_REPO_REF requires no space before #; this pattern catches the
# space-separated form used in task titles throughout Datacore.
RE_REPO_SPACE_REF = re.compile(
    r"(?<![./])\b([a-zA-Z][a-zA-Z0-9_-]+)\s+#(\d{2,})\b"
)

# ── Org heading: * or ** + state keyword ─────────────────────────────────────
RE_HEADING = re.compile(
    r"^(\*+)\s+"
    r"(TODO|NEXT|WAITING|QUEUED|WORKING|DONE|REVIEW|FAILED|CANCELLED|DEFERRED|EXECUTING)"
    r"(\s)"
)


# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class GithubRef:
    owner: str
    repo: str
    num: int
    kind: str  # "pr" | "issue" | "unknown"

    @property
    def full_repo(self) -> str:
        return f"{self.owner}/{self.repo}"

    def __hash__(self):
        return hash((self.owner.lower(), self.repo.lower(), self.num, self.kind))

    def __eq__(self, other):
        return (
            self.owner.lower() == other.owner.lower()
            and self.repo.lower() == other.repo.lower()
            and self.num == other.num
            and self.kind == other.kind
        )


@dataclass
class OrgTask:
    heading_line: int          # 0-indexed line index in the file
    state: str
    title: str
    tags: List[str]
    props: Dict[str, str]      # prop name → raw value (stripped)
    prop_block_start: int      # index of :PROPERTIES: line, -1 if absent
    prop_block_end: int        # index of :END: line, -1 if absent
    body_lines: List[str]      # lines after the properties block


# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

def load_config(data_dir: Path) -> Tuple[Dict[str, Tuple[str, str]], Dict[str, Dict[str, Tuple[str, str]]]]:
    """
    Load space→repo mapping from .datacore/config/gh-reconcile.yaml.

    Returns:
        primary  : {space: (owner, repo)}  — primary repo per space
        secondary: {space: {shortname: (owner, repo)}}  — extra repos
                   for resolving "REPONAME #NNN" bare refs (e.g. "enterprise #389")
    A key names the space (``plur``); a legacy numbered key (``5-plur``) is
    kept as written. Look an entry up with for_space(), never by folder name.
    Falls back to git remotes for unconfigured spaces.
    """
    primary: Dict[str, Tuple[str, str]] = {}
    secondary: Dict[str, Dict[str, Tuple[str, str]]] = {}

    # The shipped file is a template; this install's mappings live in the
    # gitignored gh-reconcile.local.yaml beside it, read second so it wins (INS-3).
    for config_path in (data_dir / ".datacore" / "config" / "gh-reconcile.yaml",
                        data_dir / ".datacore" / "config" / "gh-reconcile.local.yaml"):
        if not config_path.exists():
            continue
        try:
            text = config_path.read_text()
            section = None
            cur_space = None
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#") or not stripped:
                    continue
                if stripped == "space_repos:":
                    section = "space_repos"
                    continue
                if stripped == "extra_repos:":
                    section = "extra_repos"
                    cur_space = None
                    continue
                if section == "space_repos":
                    m = re.match(r"^(\S+?):\s+([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", stripped)
                    if m:
                        space_name = m.group(1).strip("'\"")
                        repo_full = m.group(2).strip("'\"")
                        if "/" in repo_full:
                            owner, repo = repo_full.split("/", 1)
                            primary[space_name] = (owner, repo)
                    elif re.match(r"^\S+:", stripped):
                        section = None
                elif section == "extra_repos":
                    # Indented space name
                    space_m = re.match(r"^(\S+?):\s*$", stripped)
                    if space_m:
                        cur_space = space_m.group(1).strip("'\"")
                        secondary.setdefault(cur_space, {})
                        continue
                    # Indented repo entry under a space
                    repo_m = re.match(r"^\s+(\S+?):\s+([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", line)
                    if repo_m and cur_space:
                        short = repo_m.group(1).strip("'\"").lower()
                        repo_full = repo_m.group(2).strip("'\"")
                        if "/" in repo_full:
                            o, r = repo_full.split("/", 1)
                            secondary.setdefault(cur_space, {})[short] = (o, r)
                    elif re.match(r"^\S+:", stripped):
                        section = None
                        cur_space = None
        except Exception as e:
            log.warning(f"Could not read {config_path.name}: {e}")

    return primary, secondary


def for_space(mapping: Dict[str, object], space_dir: Path):
    """The entry of a load_config() mapping for the space in ``space_dir``.

    Keys name the space by NAME (``plur``), never by this host's folder number;
    a legacy key such as ``5-plur`` still matches the folder ``3-plur`` on a host
    that numbers it differently (ENG-2026-08-03-047). An exact folder-name key
    wins, then the last key that names the same space (the local file is read
    last, so it wins over the shipped one)."""
    if space_dir.name in mapping:
        return mapping[space_dir.name]
    from spaces import same_space
    hits = [k for k in mapping if same_space(k, space_dir)]
    return mapping[hits[-1]] if hits else None


# ─────────────────────────────────────────────────────────────────────────────
# Git helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_space_repo_from_remote(space_dir: Path) -> Optional[Tuple[str, str]]:
    """Get (owner, repo) from the git remote of a space directory."""
    r = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=space_dir, capture_output=True, text=True, timeout=10
    )
    if r.returncode != 0:
        return None
    url = r.stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+)/([^/.\s]+?)(?:\.git)?$", url)
    if m:
        return m.group(1), m.group(2)
    return None


def git_pull_ff(space_dir: Path) -> bool:
    """Fetch and fast-forward merge. Returns True on success."""
    r = subprocess.run(
        ["git", "fetch", "origin"],
        cwd=space_dir, capture_output=True, text=True, timeout=60
    )
    if r.returncode != 0:
        log.warning(f"  git fetch failed for {space_dir.name}: {r.stderr.strip()}")
        return False

    r = subprocess.run(
        ["git", "merge", "--ff-only", "origin/main"],
        cwd=space_dir, capture_output=True, text=True, timeout=30
    )
    if r.returncode != 0:
        # Try origin/master as fallback
        r2 = subprocess.run(
            ["git", "merge", "--ff-only", "origin/master"],
            cwd=space_dir, capture_output=True, text=True, timeout=30
        )
        if r2.returncode != 0:
            log.warning(f"  git merge --ff-only failed for {space_dir.name}: {r.stderr.strip()}")
            return False
    return True


def git_commit_push(space_dir: Path, changed_files: List[Path], message: str) -> bool:
    """Stage specific files, commit, and push. Returns True on success."""
    # Stage only the modified org files
    for f in changed_files:
        r = subprocess.run(
            ["git", "add", str(f)],
            cwd=space_dir, capture_output=True, text=True
        )
        if r.returncode != 0:
            log.error(f"  git add failed for {f}: {r.stderr.strip()}")
            return False

    r = subprocess.run(
        ["git", "commit", "-m", message],
        cwd=space_dir, capture_output=True, text=True
    )
    if r.returncode != 0:
        log.error(f"  git commit failed for {space_dir.name}: {r.stderr.strip()}")
        return False

    r = subprocess.run(
        ["git", "push"],
        cwd=space_dir, capture_output=True, text=True, timeout=60
    )
    if r.returncode != 0:
        log.error(f"  git push failed for {space_dir.name}: {r.stderr.strip()}")
        return False

    return True


# ─────────────────────────────────────────────────────────────────────────────
# Org parsing
# ─────────────────────────────────────────────────────────────────────────────

def parse_org_tasks(content: str) -> List[OrgTask]:
    """Parse org content; return all tasks at any level in file order."""
    lines = content.split("\n")
    tasks: List[OrgTask] = []
    i = 0

    while i < len(lines):
        hm = RE_HEADING.match(lines[i])
        if not hm:
            i += 1
            continue

        level = len(hm.group(1))
        state = hm.group(2)

        # Extract title + tags from the rest of the heading line
        rest = lines[i][hm.end():]
        tag_match = re.search(r"\s+(:[:\w]+:)\s*$", rest)
        tags: List[str] = []
        if tag_match:
            raw_tags = tag_match.group(1).strip(":")
            tags = [t for t in raw_tags.split(":") if t]
            title = rest[: tag_match.start()].strip()
        else:
            title = rest.strip()
        # Strip priority cookies like [#A]
        title = re.sub(r"^\s*\[#[A-Z]\]\s*", "", title).strip()

        # Skip SCHEDULED / DEADLINE / CLOSED timestamp lines immediately after heading
        j = i + 1
        while j < len(lines) and re.match(r"^\s*(SCHEDULED|DEADLINE|CLOSED):", lines[j]):
            j += 1

        # Parse :PROPERTIES: drawer
        props: Dict[str, str] = {}
        prop_start = -1
        prop_end = -1
        cur_prop: Optional[str] = None

        if j < len(lines) and lines[j].strip() == ":PROPERTIES:":
            prop_start = j
            j += 1
            while j < len(lines) and lines[j].strip() != ":END:":
                pm = re.match(r"^\s*:(\w+):\s*(.*)$", lines[j])
                if pm:
                    cur_prop = pm.group(1)
                    val = pm.group(2).strip()
                    if val == "|":
                        props[cur_prop] = ""
                    else:
                        props[cur_prop] = val
                        cur_prop = None
                elif cur_prop is not None:
                    # Continuation line of a multiline | property
                    props[cur_prop] = props[cur_prop] + lines[j].rstrip() + "\n"
                j += 1
            if j < len(lines) and lines[j].strip() == ":END:":
                prop_end = j
                j += 1

        # Collect body lines (stop at ANY heading — child tasks are processed
        # independently by the outer loop, not collected as body text).
        body: List[str] = []
        while j < len(lines):
            nl = lines[j]
            if re.match(r"^\*+\s", nl):
                break
            body.append(nl)
            j += 1

        tasks.append(OrgTask(
            heading_line=i,
            state=state,
            title=title,
            tags=tags,
            props=props,
            prop_block_start=prop_start,
            prop_block_end=prop_end,
            body_lines=body,
        ))
        i = j  # advance past the task body

    return tasks


# ─────────────────────────────────────────────────────────────────────────────
# Reference extraction
# ─────────────────────────────────────────────────────────────────────────────

def _extract_urls_from(text: str) -> List[GithubRef]:
    """Extract full GitHub PR/issue URLs from any text (unambiguous)."""
    refs: List[GithubRef] = []
    for m in RE_GH_PR_URL.finditer(text):
        refs.append(GithubRef(m.group(1), m.group(2), int(m.group(3)), "pr"))
    for m in RE_GH_ISSUE_URL.finditer(text):
        refs.append(GithubRef(m.group(1), m.group(2), int(m.group(3)), "issue"))
    return refs


def _extract_bare_refs_from(
    text: str,
    space_owner: Optional[str],
    space_repo: Optional[str],
    extra_repos: Optional[Dict[str, Tuple[str, str]]] = None,
) -> List[GithubRef]:
    """Extract bare refs (PR #N, issue #N, owner/repo#N) from title or tracking props.

    extra_repos maps lowercase short names to (owner, repo) for resolving
    "REPONAME #NNN" style references beyond the primary space repo.
    E.g. {"enterprise": ("plur-ai", "enterprise")} resolves "enterprise #389".
    """
    refs: List[GithubRef] = []
    _extra = extra_repos or {}

    # owner/repo#NNN  or  reponame#NNN  (no space before #)
    for m in RE_REPO_REF.finditer(text):
        ref_repo_str = m.group(1)
        num = int(m.group(2))
        if "/" in ref_repo_str:
            owner_part, repo_part = ref_repo_str.split("/", 1)
            if re.search(r"\d+\.\d+", ref_repo_str):
                continue
            refs.append(GithubRef(owner_part, repo_part, num, "unknown"))
        else:
            lc = ref_repo_str.lower()
            if space_repo and lc == space_repo.lower() and space_owner:
                refs.append(GithubRef(space_owner, space_repo, num, "unknown"))
            elif lc in _extra:
                o, r = _extra[lc]
                refs.append(GithubRef(o, r, num, "unknown"))

    # "REPONAME #NNN" — space before # (e.g. "PLUR #240", "enterprise #389")
    for m in RE_REPO_SPACE_REF.finditer(text):
        word, num_str = m.group(1), m.group(2)
        num = int(num_str)
        lc = word.lower()
        if space_repo and lc == space_repo.lower() and space_owner:
            refs.append(GithubRef(space_owner, space_repo, num, "unknown"))
        elif lc in _extra:
            o, r = _extra[lc]
            refs.append(GithubRef(o, r, num, "unknown"))

    # PR #NNN
    if space_owner and space_repo:
        for m in RE_PR_BARE.finditer(text):
            refs.append(GithubRef(space_owner, space_repo, int(m.group(1)), "pr"))

    # issue #NNN
    if space_owner and space_repo:
        for m in RE_ISSUE_BARE.finditer(text):
            refs.append(GithubRef(space_owner, space_repo, int(m.group(1)), "issue"))

    return refs


def _read_nightshift_output_refs(
    file_path: str,
    space_owner: Optional[str],
    space_repo: Optional[str],
) -> List[GithubRef]:
    """Read a NIGHTSHIFT_OUTPUT file and extract GitHub PR/issue URLs from it.

    This allows Review tasks to be auto-closed even if the output file was
    never explicitly linked with a PR_URL property.  Returns [] if the file
    is inaccessible or contains no GitHub refs.
    """
    try:
        content = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return []
    return _extract_urls_from(content)


# Archive subdirectories (relative to a space root) where nightshift outputs land
# after processing.  Order matters: check most specific first.
_NIGHTSHIFT_ARCHIVE_DIRS = [
    "4-archive/nightshift",           # outbox move (yearly/monthly subdirs)
    "0-inbox/_archive/nightshift-applied",  # route_dev in-place archive
]


def check_nightshift_output_archived(
    file_path: str,
    data_dir: Path,
    output_index: Optional[Dict[str, str]] = None,
) -> Optional[Dict]:
    """
    Check whether a NIGHTSHIFT_OUTPUT file was archived after processing.

    Returns a terminal result dict when the artifact is confirmed archived,
    or None when the file is still in-inbox (not yet processed) or not found
    in any known archive location.

    output_index — optional pre-built {filename: full_path} map for efficiency.
    If absent a live filesystem scan is performed (slow for many tasks).
    """
    orig = Path(file_path)
    if orig.exists():
        # File exists at stored path — check if it's already in an archive location.
        # When the NIGHTSHIFT_OUTPUT property stores the archive path directly (e.g.
        # after the output was archived and the property was written post-move), the
        # file exists but is already done.  If the path is outside any archive dir,
        # it's still in 0-inbox and genuinely pending human review.
        orig_str = str(orig)
        if any(arc in orig_str for arc in _NIGHTSHIFT_ARCHIVE_DIRS):
            return {
                "terminal": True,
                "kind": "nightshift_output",
                "closed_at": None,
                "reason": f"Nightshift output at archive path: {file_path}",
            }
        return None  # Still in 0-inbox — human review is still pending

    stem = orig.name
    found_at: Optional[str] = None

    if output_index is not None:
        found_at = output_index.get(stem)
    else:
        # Fallback: scan all spaces for the file in archive locations
        for space in sorted(data_dir.iterdir()):
            if not (space.is_dir() and space.name and space.name[0].isdigit()):
                continue
            for rel in _NIGHTSHIFT_ARCHIVE_DIRS:
                archive_dir = space / rel
                if not archive_dir.is_dir():
                    continue
                # Files may be nested one level deep (YYYY-MM/ subdirs)
                for candidate in archive_dir.rglob(stem):
                    found_at = str(candidate)
                    break
            if found_at:
                break

    if found_at:
        return {
            "terminal": True,
            "kind": "nightshift_output",
            "closed_at": None,
            "reason": f"Nightshift output archived: {found_at}",
        }
    return None  # Not in any archive — genuinely missing, skip


def build_output_index(data_dir: Path) -> Dict[str, str]:
    """
    Build a {filename: full_path} index of all nightshift output files found
    in archive locations across every space.  Call once per reconcile run.
    """
    index: Dict[str, str] = {}
    for space in sorted(data_dir.iterdir()):
        if not (space.is_dir() and space.name and space.name[0].isdigit()):
            continue
        for rel in _NIGHTSHIFT_ARCHIVE_DIRS:
            archive_dir = space / rel
            if not archive_dir.is_dir():
                continue
            for f in archive_dir.rglob("nightshift-exec-*.md"):
                index.setdefault(f.name, str(f))
    return index


def extract_github_refs(
    task: OrgTask,
    space_owner: Optional[str],
    space_repo: Optional[str],
    extra_repos: Optional[Dict[str, Tuple[str, str]]] = None,
) -> List[GithubRef]:
    """
    Extract all resolvable GitHub refs from a task using conservative rules:
    - Full URLs : everywhere (title + all props + body)
    - Bare refs : title + tracking properties only
    - NIGHTSHIFT_OUTPUT : full file contents searched for GitHub URLs
    """
    seen: Set[GithubRef] = set()
    refs: List[GithubRef] = []

    def add(new_refs: List[GithubRef]) -> None:
        for r in new_refs:
            if r not in seen:
                seen.add(r)
                refs.append(r)

    # ── 1. Full GitHub URLs from EVERYWHERE ───────────────────────────────────
    all_text = task.title + "\n"
    for v in task.props.values():
        all_text += v + "\n"
    all_text += "\n".join(task.body_lines) + "\n"
    url_refs = _extract_urls_from(all_text)
    add(url_refs)

    # ── 2. Bare refs from title, 3. from tracking properties ──────────────────
    bare = _extract_bare_refs_from(task.title, space_owner, space_repo, extra_repos)
    for prop_name, prop_val in task.props.items():
        if prop_name.upper() in TRACKING_PROPS:
            bare.extend(_extract_bare_refs_from(prop_val, space_owner, space_repo, extra_repos))

    # "PR #N" and "issue #N" name no repository, so they come back resolved
    # against the space's default one (kind "pr" / "issue"; a ref that names
    # its repository comes back "unknown"). When the task itself says which
    # repository N belongs to -- a URL of the same kind anywhere on it, or
    # owner/repo#N beside it -- the bare mention is that reference said short.
    # Resolved a second time it is item N of the default repository: an
    # unrelated one, or none at all, and either keeps the task open for good.
    named = url_refs + [r for r in bare if r.kind == "unknown"]
    add([r for r in bare if r.kind == "unknown" or not any(
        n.num == r.num and n.kind in (r.kind, "unknown") for n in named)])

    # ── 4. NIGHTSHIFT_OUTPUT file — read and search for GitHub URLs ────────────
    for prop_name, prop_val in task.props.items():
        if prop_name.upper() in FILE_PATH_PROPS and prop_val.strip():
            add(_read_nightshift_output_refs(prop_val.strip(), space_owner, space_repo))

    return refs


# ─────────────────────────────────────────────────────────────────────────────
# GitHub API calls
# ─────────────────────────────────────────────────────────────────────────────

_api_cache: Dict[str, Optional[Dict]] = {}


def check_github_ref(ref: GithubRef) -> Optional[Dict]:
    """
    Check state of a GitHub PR or issue via `gh api`.

    Returns dict with keys:
      terminal  : bool  — True if definitively merged/closed
      kind      : str   — "pr" or "issue"
      closed_at : str|None
      reason    : str   — human-readable description

    Returns None on auth error or API failure.
    """
    cache_key = f"{ref.owner}/{ref.repo}/{ref.num}/{ref.kind}"
    if cache_key in _api_cache:
        return _api_cache[cache_key]

    result = _check_github_ref_uncached(ref)
    _api_cache[cache_key] = result
    return result


#: Issue close reasons and the org state they prove (DIP-0009). A duplicate
#: is CANCELLED here (decision P6, 2026-09-23): the work is tracked elsewhere,
#: so this task will not be done as written, and the ledger dismisses it as
#: `dropped` rather than counting it finished. The reason names the issue.
_ISSUE_CLOSE_AS = {"completed": "DONE", None: "DONE", "not_planned": "CANCELLED",
                   "duplicate": "CANCELLED"}


def _issue_result(ref: GithubRef, data: Dict) -> Dict:
    closed = data.get("state") == "closed"
    why = data.get("state_reason")
    close_as = _ISSUE_CLOSE_AS.get(why) if closed else None
    if close_as is None:
        reason = (f"Issue {ref.full_repo}#{ref.num} closed as {why}, not provably done"
                  if closed else f"Issue {ref.full_repo}#{ref.num} still open")
    elif why == "duplicate":
        # Decision Q9: name the canonical issue when GitHub recorded one;
        # otherwise (no event, failed lookup) the duplicate itself (P6).
        canonical = canonical_of_duplicate(ref)
        reason = f"Issue {ref.full_repo}#{ref.num} closed as a duplicate"
        if canonical:
            reason += f" of {canonical}"
    elif close_as == "CANCELLED":
        reason = f"Issue {ref.full_repo}#{ref.num} closed as not planned"
    else:
        reason = f"Issue {ref.full_repo}#{ref.num} closed"
    return {
        "terminal": close_as is not None,
        "close_as": close_as,
        "kind": "issue",
        "closed_at": data.get("closed_at"),
        "reason": reason,
    }


#: owner/repo/num -> "owner/repo#n" of the canonical issue, or None.
_duplicate_cache: Dict[str, Optional[str]] = {}

_DUPLICATE_QUERY = (
    "query($owner:String!,$repo:String!,$num:Int!){repository(owner:$owner,name:$repo){"
    "issue(number:$num){timelineItems(last:1,itemTypes:[MARKED_AS_DUPLICATE_EVENT,"
    "UNMARKED_AS_DUPLICATE_EVENT]){nodes{__typename ... on MarkedAsDuplicateEvent{"
    "canonical{... on Issue{number repository{nameWithOwner}} "
    "... on PullRequest{number repository{nameWithOwner}}}}}}}}}"
)
_DUPLICATE_JQ = (
    "[.data.repository.issue.timelineItems.nodes[]?"
    " | select(.__typename == \"MarkedAsDuplicateEvent\") | .canonical"
    " | select(. != null) | {repo: .repository.nameWithOwner, number: .number}][0]"
)


def canonical_of_duplicate(ref: GithubRef) -> Optional[str]:
    """The issue `ref` was closed as a duplicate of, as "owner/repo#n".

    Decision Q9 (2026-09-23). Read from GitHub's MarkedAsDuplicate timeline
    event through `gh api graphql` -- the same CLI and auth as every other
    lookup here -- one call per duplicate, cached like `check_github_ref`.
    None when there is no such event (or the last one was undone by an
    UnmarkedAsDuplicate event) or the call fails; the caller then names the
    duplicate itself. It only words :CANCEL_REASON:; it never changes a verdict.
    """
    key = f"{ref.owner}/{ref.repo}/{ref.num}"
    if key in _duplicate_cache:
        return _duplicate_cache[key]
    found: Optional[str] = None
    try:
        r = subprocess.run(
            ["gh", "api", "graphql",
             "-f", f"query={_DUPLICATE_QUERY}",
             "-f", f"owner={ref.owner}", "-f", f"repo={ref.repo}",
             "-F", f"num={ref.num}",
             "--jq", _DUPLICATE_JQ],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            log.debug(f"gh api graphql duplicate-of {ref.full_repo}#{ref.num} failed: "
                      f"{(r.stderr or '').strip()[:120]}")
        else:
            data = json.loads(r.stdout or "null")
            if isinstance(data, dict) and data.get("repo") and data.get("number"):
                found = f"{data['repo']}#{int(data['number'])}"
    except Exception as e:  # noqa: BLE001 -- the fallback names the duplicate
        log.debug(f"duplicate-of lookup for {ref.full_repo}#{ref.num}: {type(e).__name__}")
    _duplicate_cache[key] = found
    return found


def _check_github_ref_uncached(ref: GithubRef) -> Optional[Dict]:
    try:
        if ref.kind == "pr":
            r = subprocess.run(
                ["gh", "api",
                 f"repos/{ref.owner}/{ref.repo}/pulls/{ref.num}",
                 "--jq", "{state: .state, merged_at: .merged_at, merged: .merged, closed_at: .closed_at}"],
                capture_output=True, text=True, timeout=30
            )
            if r.returncode != 0:
                log.debug(f"gh api pull/{ref.num} failed: {r.stderr.strip()[:120]}")
                return None
            data = json.loads(r.stdout)
            merged = data.get("merged_at") is not None or data.get("merged") is True
            # A PR closed without merging closes its task too (TSK-4, owner
            # promise 2026-09-26): the work will not land as written, so the
            # task is CANCELLED -- never DONE -- and the reason says so.
            abandoned = not merged and data.get("state") == "closed"
            if merged:
                close_as, reason = "DONE", f"PR {ref.full_repo}#{ref.num} merged"
            elif abandoned:
                close_as, reason = "CANCELLED", f"PR {ref.full_repo}#{ref.num} closed without merging"
            else:
                close_as = None
                reason = f"PR {ref.full_repo}#{ref.num} not yet merged (state={data.get('state')})"
            return {
                "terminal": close_as is not None,
                "close_as": close_as,
                "kind": "pr",
                "closed_at": data.get("merged_at") or data.get("closed_at"),
                "reason": reason,
            }

        elif ref.kind == "issue":
            r = subprocess.run(
                ["gh", "api",
                 f"repos/{ref.owner}/{ref.repo}/issues/{ref.num}",
                 "--jq", "{state: .state, closed_at: .closed_at, state_reason: .state_reason, pull_request: .pull_request}"],
                capture_output=True, text=True, timeout=30
            )
            if r.returncode != 0:
                log.debug(f"gh api issue/{ref.num} failed: {r.stderr.strip()[:120]}")
                return None
            data = json.loads(r.stdout)
            if data.get("pull_request"):
                # GitHub issue endpoint covers PRs; re-check as PR for merged_at
                return _check_github_ref_uncached(
                    GithubRef(ref.owner, ref.repo, ref.num, "pr")
                )
            return _issue_result(ref, data)

        else:  # "unknown" — try issues endpoint first (works for both PRs and issues)
            r = subprocess.run(
                ["gh", "api",
                 f"repos/{ref.owner}/{ref.repo}/issues/{ref.num}",
                 "--jq", "{state: .state, closed_at: .closed_at, state_reason: .state_reason, pull_request: .pull_request}"],
                capture_output=True, text=True, timeout=30
            )
            if r.returncode != 0:
                log.debug(f"gh api issues/{ref.num} failed: {r.stderr.strip()[:120]}")
                return None
            data = json.loads(r.stdout)
            if data.get("pull_request"):
                return _check_github_ref_uncached(
                    GithubRef(ref.owner, ref.repo, ref.num, "pr")
                )
            return _issue_result(ref, data)

    except subprocess.TimeoutExpired:
        log.warning(f"Timeout checking {ref.full_repo}#{ref.num}")
        return None
    except json.JSONDecodeError as e:
        log.warning(f"JSON parse error for {ref.full_repo}#{ref.num}: {e}")
        return None
    except Exception as e:
        log.warning(f"Unexpected error checking {ref.full_repo}#{ref.num}: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Org file modification
# ─────────────────────────────────────────────────────────────────────────────

def today_org_ts() -> str:
    today = date.today()
    return f"[{today.strftime('%Y-%m-%d')} {today.strftime('%a')}]"


def mark_task_done(
    lines: List[str],
    task: OrgTask,
    reason: str,
    _closed_at: Optional[str],
    state: str = "DONE",
) -> List[str]:
    """
    Return a new lines list with the task marked `state` (DONE or CANCELLED)
    and reconcile metadata added.
    Safe to call in descending heading_line order (bottom-up) — modifications
    to lower tasks don't affect line indexes of higher ones.
    """
    lines = list(lines)
    ts = today_org_ts()

    # 1. Change state keyword on heading line
    #
    # RE_HEADING's group 3 IS the separator after the keyword, so the
    # replacement must not bring its own as well. It did -- " DONE " + the
    # captured space -- so every task this closed became `* DONE  Title`.
    # Org reads the second space as separator; the vendored orgparse keeps it in
    # the title. In a Phase-1 space that is an authored rename of an item this
    # very run just closed, which the ledger refuses: on 2026-09-17 one 06:50Z
    # pass left 13 headings like that and failed the ingest of 0-personal and
    # 5-plur on every cycle after.
    lines[task.heading_line] = RE_HEADING.sub(
        lambda m: m.group(1) + " " + state + m.group(3),
        lines[task.heading_line],
        count=1,
    )

    # 2. Build new property lines to inject
    new_props: List[str] = []
    if "CLOSED" not in task.props:
        new_props.append(f"  :CLOSED: {ts}")

    # Truncate reason to one clean line for RESULT
    reason_line = reason.replace("\n", " ").strip()
    if len(reason_line) > 160:
        reason_line = reason_line[:157] + "..."
    if state == "CANCELLED" and "CANCEL_REASON" not in task.props:
        new_props.append(f"  :CANCEL_REASON: {reason_line}")
    new_props.append(f"  :RESULT: Auto-closed by gh-reconcile: {reason_line}.")
    new_props.append(f"  :NIGHTSHIFT_RECONCILED: {ts}")

    # 3. Insert into existing drawer or create one
    if task.prop_block_end >= 0:
        insert_at = task.prop_block_end  # insert before :END:
        for offset, prop_line in enumerate(new_props):
            lines.insert(insert_at + offset, prop_line)
    else:
        # No properties drawer — create one right after the heading line
        # (after any SCHEDULED/DEADLINE/CLOSED lines)
        insert_at = task.heading_line + 1
        while insert_at < len(lines) and re.match(
            r"^\s*(SCHEDULED|DEADLINE|CLOSED):", lines[insert_at]
        ):
            insert_at += 1
        block = ["  :PROPERTIES:"] + new_props + ["  :END:"]
        for offset, bl in enumerate(block):
            lines.insert(insert_at + offset, bl)

    return lines


# ─────────────────────────────────────────────────────────────────────────────
# Core reconciliation
# ─────────────────────────────────────────────────────────────────────────────

def reconcile_file(
    org_file: Path,
    space_owner: Optional[str],
    space_repo: Optional[str],
    dry_run: bool,
    extra_repos: Optional[Dict[str, Tuple[str, str]]] = None,
    data_dir: Optional[Path] = None,
    output_index: Optional[Dict[str, str]] = None,
) -> int:
    """
    Reconcile one org file. Returns number of tasks closed.
    Modifies the file in-place if dry_run is False.

    data_dir + output_index enable the NIGHTSHIFT_OUTPUT archive check:
    if the task's output file was moved to the nightshift archive the task
    is marked DONE -- only when none of its GitHub refs is open or unknown
    (decision P5).
    """
    content = org_file.read_text(encoding="utf-8")
    lines = content.split("\n")
    tasks = parse_org_tasks(content)
    open_tasks = [t for t in tasks if t.state in OPEN_STATES]

    if not open_tasks:
        return 0

    log.debug(f"    {org_file.name}: {len(open_tasks)} open task(s) to inspect")

    to_close: List[Tuple[OrgTask, str, Optional[str], str]] = []

    for task in open_tasks:
        # ── Path A: GitHub ref check ──────────────────────────────────────────
        refs = extract_github_refs(task, space_owner, space_repo, extra_repos)
        if refs:
            log.debug(f"      Checking task '{task.title[:70]}' — {len(refs)} ref(s)")

            terminal_refs: List[Tuple[GithubRef, Dict]] = []
            open_refs: List[Tuple[GithubRef, Dict]] = []
            unknown_refs: List[GithubRef] = []

            for ref in refs:
                result = check_github_ref(ref)
                if result is None:
                    # A failed lookup proves nothing: the ref may be open.
                    unknown_refs.append(ref)
                elif result["terminal"]:
                    terminal_refs.append((ref, result))
                else:
                    open_refs.append((ref, result))

            if terminal_refs and (open_refs or unknown_refs):
                log.info(
                    f"      Skipping '{task.title[:60]}' — terminal refs found but "
                    f"also {len(open_refs)} open and {len(unknown_refs)} "
                    f"unverifiable ref(s)"
                )
                continue

            if terminal_refs:
                close_as = {r.get("close_as") or "DONE" for _, r in terminal_refs}
                if len(close_as) != 1:
                    log.info(
                        f"      Skipping '{task.title[:60]}' — refs are part done, "
                        f"part not planned or duplicate; left for a human"
                    )
                    continue
                state = close_as.pop()
                reason = "; ".join(r["reason"] for _, r in terminal_refs)
                closed_at = terminal_refs[0][1].get("closed_at")
                log.info(f"      CLOSE {state}: '{task.title[:70]}' — {reason}")
                to_close.append((task, reason, closed_at, state))
                continue  # No need to check archive path

            # Every ref is open or unknown here (a terminal one would have
            # closed or skipped above). An archived output does not outrank
            # them (decision P5, 2026-09-23): a Review task whose PR is still
            # open stays open until the PR lands.
            log.debug(
                f"      Skipping '{task.title[:60]}' — {len(open_refs)} open and "
                f"{len(unknown_refs)} unverifiable ref(s); archive check not used"
            )
            continue

        # ── Path B: NIGHTSHIFT_OUTPUT archive check ───────────────────────────
        # Close Review: tasks whose output file has been processed and archived,
        # and that track no GitHub ref. Only runs when data_dir is provided (not
        # available in verify-patterns mode).
        if data_dir is None:
            continue
        ns_path = task.props.get("NIGHTSHIFT_OUTPUT", "").strip()
        if not ns_path:
            continue
        archive_result = check_nightshift_output_archived(ns_path, data_dir, output_index)
        if archive_result:
            log.info(
                f"      CLOSE (archived output): '{task.title[:70]}' — "
                f"{archive_result['reason']}"
            )
            to_close.append((task, archive_result["reason"], None, "DONE"))

    if not to_close:
        return 0

    if dry_run:
        log.info(f"    [dry-run] Would close {len(to_close)} task(s) in {org_file.name}")
        return len(to_close)

    # Apply modifications bottom-up to preserve line numbers
    for task, reason, closed_at, state in sorted(
        to_close, key=lambda x: x[0].heading_line, reverse=True
    ):
        lines = mark_task_done(lines, task, reason, closed_at, state)

    try:
        if not _write_if_unchanged(org_file, content, "\n".join(lines)):
            log.warning(
                f"    {org_file.name} changed while GitHub was consulted — "
                f"not overwriting; the next run decides again"
            )
            return 0
    except RecoveryRequired as exc:
        log.warning(f"    {org_file.name} changed during the write — not overwritten ({exc})")
        return 0
    except PermissionError:
        log.warning(f"    Permission denied writing {org_file} — skipping (file may be root-owned)")
        return 0
    log.info(f"    Wrote {org_file.name} ({len(to_close)} task(s) closed)")
    return len(to_close)


@serialized
def _write_if_unchanged(org_file: Path, expected: str, new_text: str) -> bool:
    """Compare-and-swap under the house Org writer's lock.

    `expected` is the text every closure decision was computed from. If the
    file no longer holds it, someone edited it while the lookups ran: writing
    would erase that edit, so nothing is written. write_org_text re-checks the
    digest before its atomic replace and raises RecoveryRequired on a change.
    """
    if watch_file(org_file)["before"] != expected:
        return False
    write_org_text(org_file, new_text)
    return True


def reconcile_all(data_dir: Path, dry_run: bool) -> int:
    """Reconcile all spaces. Returns total tasks closed."""
    # Verify gh auth first — fail loudly, never silently return 0
    r = subprocess.run(
        ["gh", "auth", "status"], capture_output=True, text=True, timeout=15
    )
    if r.returncode != 0:
        log.error("GitHub CLI not authenticated — gh-reconcile cannot run")
        log.error(r.stderr.strip())
        return -1  # Distinct from 0 (no tasks closed)

    primary_config, secondary_config = load_config(data_dir)

    # Pre-build nightshift output index for archive-aware NIGHTSHIFT_OUTPUT checks.
    log.debug("Building nightshift output index...")
    output_index = build_output_index(data_dir)
    log.debug(f"  {len(output_index)} archived nightshift outputs indexed")

    total_closed = 0

    # Discover spaces (e.g. 0-personal, 1-datafund …) — skip archive dirs
    space_dirs = sorted(
        d for d in data_dir.iterdir()
        if d.is_dir()
        and re.match(r"^\d+-", d.name)
        and not d.name.endswith("-archive")
        and not d.name.endswith(".git")
        and (d / "org").is_dir()
    )

    for space_dir in space_dirs:
        org_dir = space_dir / "org"
        org_files = [
            f for f in [org_dir / "inbox.org", org_dir / "next_actions.org"]
            if f.exists()
        ]
        if not org_files:
            continue

        log.info(f"\nSpace: {space_dir.name}")

        # Resolve the space's primary GitHub repo
        configured = for_space(primary_config, space_dir)
        if configured:
            space_owner, space_repo = configured
            log.debug(f"  repo (config): {space_owner}/{space_repo}")
        else:
            remote = get_space_repo_from_remote(space_dir)
            if remote:
                space_owner, space_repo = remote
                log.debug(f"  repo (remote): {space_owner}/{space_repo}")
            else:
                space_owner = space_repo = None
                log.debug("  repo: unknown — bare refs won't resolve")

        extra_repos = for_space(secondary_config, space_dir)

        # Pull before modifying
        if not dry_run and (space_dir / ".git").exists():
            git_pull_ff(space_dir)

        space_closed = 0
        changed_files: List[Path] = []
        # A switched space's next_actions.org is the task ledger's read-only print (phase E): the reconcile runs
        # on a scratch copy, and the difference goes through the task tools' one funnel into the ledger.
        import taskledger  # type: ignore[import]
        switched = taskledger.switched(space_dir)
        scratch: dict = {}
        for org_file in org_files:
            target = org_file
            if switched and org_file.name == "next_actions.org":
                import tempfile
                target = Path(tempfile.mkdtemp(prefix="gh-reconcile-")) / org_file.name
                scratch[org_file] = (target, org_file.read_text())  # the base: the text the copy was taken from
                target.write_text(scratch[org_file][1])
            n = reconcile_file(
                target, space_owner, space_repo, dry_run, extra_repos,
                data_dir=data_dir, output_index=output_index,
            )
            if n > 0:
                space_closed += n
                if org_file in scratch:
                    if not dry_run:
                        import org_readonly  # type: ignore[import]
                        org_readonly.commit_text(space_dir, target.read_text(), base=scratch[org_file][1])
                else:
                    changed_files.append(org_file)

        total_closed += space_closed

        if space_closed > 0 and not dry_run and changed_files:
            # Phase 1 spaces: org/next_actions.org is gitignored (generated from ledger).
            # Persist closures into the ledger via sync_state instead of git commit.
            phase1_marker = space_dir / ".datacore" / "ledger-phase"
            is_phase1 = phase1_marker.exists() and phase1_marker.read_text().strip() == "1"

            if is_phase1:
                try:
                    sys.path.insert(0, str(Path(__file__).resolve().parent))
                    from ledger_ingest_org import sync_state  # type: ignore[import]
                    result = sync_state(space_dir)
                    dismissed = result.get("dismissed", 0)
                    updated = result.get("updated", 0)
                    log.info(f"  Ledger ingest: {dismissed} closed, {updated} updated in {space_dir.name}")
                except Exception as exc:
                    log.warning(f"  Ledger ingest failed for {space_dir.name}: {exc}")
            else:
                today_str = date.today().isoformat()
                msg = (
                    f"nightshift: gh-reconcile {today_str} — "
                    f"{space_closed} task(s) auto-closed"
                )
                if git_commit_push(space_dir, changed_files, msg):
                    log.info(f"  Committed and pushed {space_dir.name}")
                else:
                    log.error(f"  Failed to commit/push {space_dir.name}")

    return total_closed


# ─────────────────────────────────────────────────────────────────────────────
# Verify-patterns mode (dry-run showing ref extraction only, no API calls)
# ─────────────────────────────────────────────────────────────────────────────

def verify_patterns(data_dir: Path) -> None:
    """Print what refs would be extracted per task (no API calls)."""
    primary_config, secondary_config = load_config(data_dir)
    space_dirs = sorted(
        d for d in data_dir.iterdir()
        if d.is_dir()
        and re.match(r"^\d+-", d.name)
        and not d.name.endswith("-archive")
        and (d / "org").is_dir()
    )

    for space_dir in space_dirs:
        space_owner = space_repo = None
        configured = for_space(primary_config, space_dir)
        if configured:
            space_owner, space_repo = configured
        else:
            remote = get_space_repo_from_remote(space_dir)
            if remote:
                space_owner, space_repo = remote
        extra_repos = for_space(secondary_config, space_dir)

        for fname in ["inbox.org", "next_actions.org"]:
            org_file = space_dir / "org" / fname
            if not org_file.exists():
                continue
            tasks = parse_org_tasks(org_file.read_text(encoding="utf-8"))
            open_tasks = [t for t in tasks if t.state in OPEN_STATES]
            for task in open_tasks:
                refs = extract_github_refs(task, space_owner, space_repo, extra_repos)
                if refs:
                    print(
                        f"[{space_dir.name}/{fname}:{task.heading_line+1}] "
                        f"{task.state} {task.title[:60]}"
                    )
                    for ref in refs:
                        print(f"  → {ref.kind:7s} {ref.full_repo}#{ref.num}")


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--data-dir", type=Path,
        default=Path.home() / "Data",
        help="Root data directory (default: ~/Data)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be done without writing files or committing",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--verify-patterns", action="store_true",
        help="Print GitHub refs found per task (no API calls, no file changes)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    if not args.data_dir.exists():
        log.error(f"Data directory not found: {args.data_dir}")
        return 1

    if args.verify_patterns:
        verify_patterns(args.data_dir)
        return 0

    total = reconcile_all(args.data_dir, args.dry_run)
    if total < 0:
        print("\ngh-reconcile: FAILED — GitHub auth unavailable")
        return 1
    suffix = " (dry-run)" if args.dry_run else ""
    print(f"\ngh-reconcile complete: {total} task(s) closed{suffix}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
