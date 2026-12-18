"""Pure functional ABAC policy engine (zero I/O; fail-closed DENY > ASK > ALLOW)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import shell_ast

EFFECT_RANK = {"DENY": 3, "ASK": 2, "ALLOW": 1}
_SPACE_RE = re.compile(r"^\d+-[A-Za-z0-9_-]+$")
_GIT_ARG_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


@dataclass(frozen=True)
class Rule:
    id: str
    source: str
    layer: str = "guardrail"  # guardrail | git_ci | capability
    effect: str = "DENY"      # DENY | ASK | ALLOW
    tools: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    path_globs: tuple[str, ...] = ()
    restricted_hosts: tuple[str, ...] = ()
    require_env: dict[str, str] = field(default_factory=dict)
    git_subcommands: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()
    enforce_space_isolation: bool = False
    reason: str = ""


@dataclass(frozen=True)
class Action:
    tool: str
    actor: str = "human"
    path: str = ""
    command: str = ""
    env: dict[str, str] = field(default_factory=dict)
    git_branch: str = ""
    data_root: str = ""
    session_root: str = ""
    cwd: str = ""


@dataclass(frozen=True)
class Decision:
    effect: str
    rule_id: str
    source: str
    layer: str
    reason: str


_GLOB_TOKEN_RE = re.compile(r"\*\*/|\*\*|\*|\?|.")
_GLOB_MAP = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


@lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    regex = _GLOB_TOKEN_RE.sub(lambda m: _GLOB_MAP.get(m.group(0), re.escape(m.group(0))), pattern)
    return re.compile("^" + regex + "$")


def _resolve_target(path_str: str, base_dir: str) -> Path:
    p = Path(path_str)
    if not p.is_absolute() and base_dir:
        p = Path(base_dir) / p
    return p.resolve()


def _space_of(target: Path, data_root_str: str) -> str | None:
    if not data_root_str:
        return None
    root = Path(data_root_str).resolve()
    if not target.is_relative_to(root):
        return None
    rel = target.relative_to(root).parts
    return rel[0] if (rel and _SPACE_RE.match(rel[0])) else None


def _matches_path(action: Action, globs: tuple[str, ...]) -> bool:
    if not globs:
        return True
    if not action.path:
        return False
    norm = _resolve_target(action.path, action.cwd or action.session_root).as_posix()
    return any(_compile_glob(g).match(norm) for g in globs)


def _git_subcommand(args: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if (args[i] in _GIT_ARG_FLAGS and i + 1 < len(args)) else 1
    return (args[i], args[i + 1 :]) if i < len(args) else ("", ())


def _refspec_targets_branch(rest: tuple[str, ...], branches: tuple[str, ...]) -> bool:
    for tok in rest:
        if tok.startswith("-"):
            continue
        dst = tok.split(":", 1)[-1].removeprefix("refs/heads/")
        if dst in branches:
            return True
    return False


def _matches_git(cmds: list[shell_ast.ShellCommand], action: Action, rule: Rule) -> bool:
    if not rule.git_subcommands:
        return True
    for cmd in cmds:
        if cmd.executable != "git":
            continue
        sub, rest = _git_subcommand(cmd.args)
        if sub not in rule.git_subcommands:
            continue
        if not rule.branches or action.git_branch in rule.branches:
            return True
        if sub == "push" and _refspec_targets_branch(rest, rule.branches):
            return True
    return False


def _matches_space_isolation(action: Action, rule: Rule) -> bool:
    if not rule.enforce_space_isolation:
        return True
    if not action.session_root or not action.data_root or not action.path:
        return False
    session_space = _space_of(Path(action.session_root).resolve(), action.data_root)
    if not session_space:
        return False
    target = _resolve_target(action.path, action.cwd or action.session_root)
    return _space_of(target, action.data_root) != session_space


def _matches_basics(rule: Rule, action: Action) -> bool:
    if rule.layer == "capability":
        return False
    if rule.tools and action.tool not in rule.tools:
        return False
    if rule.actors and action.actor not in rule.actors:
        return False
    return all(action.env.get(k) == v for k, v in rule.require_env.items())


def _rule_matches(rule: Rule, action: Action, cmds: list[shell_ast.ShellCommand], hosts: set[str]) -> bool:
    if not _matches_basics(rule, action):
        return False
    if rule.restricted_hosts and not (hosts & {h.lower() for h in rule.restricted_hosts}):
        return False
    return (
        _matches_path(action, rule.path_globs)
        and _matches_git(cmds, action, rule)
        and _matches_space_isolation(action, rule)
    )


def evaluate(action: Action, rules: list[Rule], default_effect: str = "DENY") -> Decision:
    """Evaluate action against rules with fail-closed precedence DENY > ASK > ALLOW."""
    cmds, hosts = [], set()
    if action.command:
        try:
            cmds = shell_ast.extract_commands(action.command)
        except shell_ast.ShellParseError as exc:
            return Decision("DENY", "core.shell_parse_error", "engine", "guardrail", str(exc))
        hosts = shell_ast.extract_network_targets(cmds)
    matched = [r for r in rules if _rule_matches(r, action, cmds, hosts)]
    if not matched:
        eff = default_effect if default_effect in EFFECT_RANK else "DENY"
        return Decision(eff, f"default.{eff.lower()}", "engine", "guardrail", "No matching rule")
    winner = max(matched, key=lambda r: EFFECT_RANK.get(r.effect, 3))
    return Decision(winner.effect, winner.id, winner.source, winner.layer, winner.reason)
