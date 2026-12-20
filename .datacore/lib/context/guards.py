"""Write guards, privacy checks, and git-ignore maintenance for composed context."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Optional

GENERATED_HEADER = "<!-- AUTO-GENERATED: Do not edit directly -->"

LAYERS = [
    ("base", "PUBLIC"),
    ("space", "SPACE"),
    ("team", "TEAM"),
    ("local", "PRIVATE"),
]

VALIDATED_LAYERS = ("PUBLIC",)
UNTRACKED_ONLY_LEVELS = ("PRIVATE",)
NOT_PUBLIC_LEVELS = ("SPACE", "TEAM")

PUBLIC_REPO_DENYLIST: Optional[Path] = None

_GITHUB_PREFIX = re.compile(r"^(git@github\.com:|https://github\.com/|ssh://git@github\.com/)")

PRIVATE_PATTERNS = [
    (r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", "email address"),
    (r"\b\d{3}[-.]?\d{3}[-.]?\d{4}\b", "phone number"),
    (r'(?i)(api[_-]?key|password|secret|token)\s*[:=]\s*["\']?[A-Za-z0-9]+', "potential secret"),
    (r"\$[\d,]+\.\d{2}", "dollar amount"),
]


def _git_run(directory: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True)


def _worktree_ignore_status(output_file: Path) -> tuple[str, str | None]:
    """Return (status, detail) where status in {'outside', 'ignored', 'tracked', 'oserror', 'revparse_err', 'ignore_err'}."""
    directory = output_file.parent
    try:
        inside = _git_run(directory, "rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            if "not a git repository" in inside.stderr or inside.returncode == 0:
                return "outside", None
            return "revparse_err", None
        ignored = _git_run(directory, "check-ignore", "-q", "--", output_file.name)
    except OSError as exc:
        return "oserror", str(exc)
    if ignored.returncode == 0:
        return "ignored", None
    if ignored.returncode == 1:
        return "tracked", None
    return "ignore_err", str(ignored.returncode)


def _ensure_composed_ignored(output_file: Path) -> None:
    """Register a newly written composed output in its directory's .gitignore."""
    directory, name = output_file.parent, output_file.name
    try:
        if _git_run(directory, "rev-parse", "--git-dir").returncode != 0:
            return
        if _git_run(directory, "ls-files", "--error-unmatch", name).returncode == 0:
            return
        if _git_run(directory, "check-ignore", "-q", name).returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        return
    ignore_file = directory / ".gitignore"
    lines = ignore_file.read_text().splitlines() if ignore_file.exists() else []
    if any(line.strip() == name for line in lines):
        return
    if not lines:
        lines = [
            "# Composed context output (DIP-0002) -- generated, never authored.",
            "# Maintained by context_merge.py. Edit the .base.md layer instead.",
        ]
    lines.append(name)
    ignore_file.write_text("\n".join(lines) + "\n")


def _twin_would_be_tracked(twin: Path) -> str | None:
    """Why a harness twin (AGENTS.md, GEMINI.md) must not be written here, or None."""
    status, detail = _worktree_ignore_status(twin)
    if status in ("outside", "ignored"):
        return None
    if status == "oserror":
        return f"git unavailable ({detail})"
    return f"git would track it; add {twin.name} to .gitignore next to CLAUDE.md"


def output_untracked_refusal(output_file: Path) -> str | None:
    """None when ``output_file`` may hold PRIVATE content, else the reason not to."""
    status, detail = _worktree_ignore_status(output_file)
    if status in ("outside", "ignored"):
        return None
    if status == "oserror":
        return (
            f"REFUSED: {output_file} not written: git unavailable ({detail}); "
            "it would contain the PRIVATE layer"
        )
    if status == "revparse_err":
        return (
            f"REFUSED: {output_file} not written: cannot tell whether git "
            "would track it (git rev-parse failed)"
        )
    if status == "tracked":
        return (
            f"REFUSED: {output_file} not written: it would contain the PRIVATE "
            "layer and git does not ignore it (add it to .gitignore, and "
            "`git rm --cached` it if tracked)"
        )
    return f"REFUSED: {output_file} not written: git check-ignore failed (exit {detail})"


def private_context_reason(path: Path, tracked: bool = False) -> str:
    """Why ``path`` must never be committed by a sync, or '' (SPC-3)."""
    path = Path(path)
    if ".local." in path.name:
        return "private layer (DIP-0002)"
    if path.suffix != ".md" or not path.is_file():
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = fh.read(4000)
    except OSError:
        return ""
    if not head.startswith(GENERATED_HEADER):
        return ""
    if "Layer: LOCAL" in head:
        return "composed context holding the private layer (DIP-0002)"
    return "composed context file (generated, DIP-0002)" if not tracked else ""


def remote_slug(url: str) -> str:
    """Repo identifier for a remote URL (org/name for GitHub URLs)."""
    return re.sub(r"\.git$", "", _GITHUB_PREFIX.sub("", url.strip()))


def _denylist_path(override: Optional[Path] = None) -> Path:
    chosen = override if override is not None else PUBLIC_REPO_DENYLIST
    if chosen is not None:
        return Path(chosen)
    return (
        Path(os.environ.get("DATA_DIR", os.path.expanduser("~/Data")))
        / ".datacore" / "config" / "public-repo-denylist.yaml"
    )


def _load_protected_repos(path: Path) -> tuple[list | None, str | None]:
    try:
        import yaml as _yaml
        policy = _yaml.safe_load(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return None, f"public-repo policy {path} unreadable ({type(exc).__name__})"
    protected = policy.get("protected_repos") if isinstance(policy, dict) else None
    if not isinstance(protected, list):
        return None, f"public-repo policy {path} has no protected_repos list"
    return protected, None


def public_remotes(
    directory: Path,
    denylist: Optional[Path] = None,
) -> tuple[list[str] | None, str | None]:
    """Return (public remote slugs, None), or (None, why it cannot be told)."""
    protected, err = _load_protected_repos(_denylist_path(denylist))
    if err:
        return None, err
    try:
        out = _git_run(directory, "config", "--get-regexp", r"^remote\..*\.url$")
    except OSError as exc:
        return None, f"git unavailable ({exc})"
    if out.returncode not in (0, 1):
        return None, f"git config failed (exit {out.returncode})"
    urls = [line.split(None, 1)[1] for line in out.stdout.splitlines() if " " in line]
    return sorted({remote_slug(u) for u in urls} & {str(p) for p in protected}), None


def _shared_status_refusal(
    output_file: Path, status: str, detail: str | None, shared_str: str
) -> str | None:
    if status == "oserror":
        return f"REFUSED: {output_file} not written: git unavailable ({detail}); it would hold {shared_str}"
    if status == "revparse_err":
        return (
            f"REFUSED: {output_file} not written: cannot tell whether git "
            f"would track it (git rev-parse failed) and it holds {shared_str}"
        )
    if status == "ignore_err":
        return (
            f"REFUSED: {output_file} not written: git check-ignore failed "
            f"(exit {detail}) and it holds {shared_str}"
        )
    return None


def shared_layer_refusal(
    output_file: Path,
    existing_layers: list[Path],
    name: str = "CLAUDE",
    denylist: Optional[Path] = None,
) -> str | None:
    """None when SPACE/TEAM layers may be written to ``output_file``, else refusal reason."""
    levels = dict(LAYERS)
    shared = [
        f.name for f in existing_layers
        if levels.get(f.name[len(name) + 1:-len(".md")]) in NOT_PUBLIC_LEVELS
    ]
    if not shared:
        return None
    shared_str = ", ".join(shared)
    status, detail = _worktree_ignore_status(output_file)
    if status in ("outside", "ignored"):
        return None
    early = _shared_status_refusal(output_file, status, detail, shared_str)
    if early:
        return early
    public, why = public_remotes(output_file.parent, denylist=denylist)
    if why:
        return (
            f"REFUSED: {output_file} not written: cannot tell whether this repo is "
            f"public ({why}); git would track it and it holds {shared_str}"
        )
    if public:
        return (
            f"REFUSED: {output_file} not written: git would track it, the repo has a "
            f"public remote ({', '.join(public)}), and it holds {shared_str} "
            f"(add {output_file.name} to .gitignore, and `git rm --cached` it if tracked)"
        )
    return None
