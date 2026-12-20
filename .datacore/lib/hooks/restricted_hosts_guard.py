#!/usr/bin/env python3
"""Block agent access to hosts that are off-limits to AI.

Thin PreToolUse hook CLI and compatibility facade over
:mod:`hooks.restricted_hosts` (``policy``, ``shell_parser``, ``shell_eval``,
``git_targets``). Exit 2 blocks; exit 0 allows.
"""
# ruff: noqa: E402, F401

from __future__ import annotations

import json
import sys
from pathlib import Path

_HOOKS_DIR = str(Path(__file__).resolve().parent)
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)

try:
    from hooks import restricted_hosts as _rh
except ImportError:
    import restricted_hosts as _rh  # type: ignore[no-redef]

CONFIG = Path(__file__).with_name("restricted_hosts.json")
PRIVATE_CONFIG = Path.home() / ".datacore" / "private" / "customer-denylist.yaml"

DEFAULTS = _rh.DEFAULTS
REMOTE_TOOLS = _rh.REMOTE_TOOLS
GIT_NETWORK_SUBCOMMANDS = _rh.GIT_NETWORK_SUBCOMMANDS
URL_RE = _rh.URL_RE
URL_TOOLS = _rh.URL_TOOLS
SCP_RE = _rh.SCP_RE
SEGMENT_RE = _rh.SEGMENT_RE
WRAPPERS = _rh.WRAPPERS
KEYWORDS = _rh.KEYWORDS
SHELLS = _rh.SHELLS
GIT_OPTS_WITH_ARG = _rh.GIT_OPTS_WITH_ARG
UNKNOWN_DIR = _rh.UNKNOWN_DIR
GIT_CONFIG_ENV = _rh.GIT_CONFIG_ENV
GIT_ROUTE_ENV = _rh.GIT_ROUTE_ENV

Unevaluable = _rh.Unevaluable
_ParseError = _rh._ParseError
_Parser = _rh._Parser
_Ctx = _rh._Ctx
_host_list = _rh._host_list
_matches = _rh._matches
_can_reach_network = _rh._can_reach_network
_tokens = _rh._tokens
_is_assignment = _rh._is_assignment
_invocation = _rh._invocation
_simple_commands = _rh._simple_commands
_heredoc_mode = _rh._heredoc_mode
_mark_heredocs = _rh._mark_heredocs
_split_ops = _rh._split_ops
_lex = _rh._lex
_walk_ast = _rh._walk_ast
_standalone = _rh._standalone
_bound = _rh._bound
_single_quoted = _rh._single_quoted
_clobbered = _rh._clobbered
_expand = _rh._expand
_assign_values = _rh._assign_values
_join = _rh._join
_havoc = _rh._havoc
_eval_list = _rh._eval_list
_eval_and_or = _rh._eval_and_or
_eval_pipeline = _rh._eval_pipeline
_eval_command = _rh._eval_command
_nested = _rh._nested
_nested_in_words = _rh._nested_in_words
_strip_redirects = _rh._strip_redirects
_simple_items = _rh._simple_items
_flat_program = _rh._flat_program
_program = _rh._program
_flatten = _rh._flatten
_invocations = _rh._invocations
_segments = _rh._segments
_resolve_dirs = _rh._resolve_dirs
_git_remote_urls = _rh._git_remote_urls
_value_targets = _rh._value_targets
_config_targets = _rh._config_targets
_explicit_targets = _rh._explicit_targets
_git_subcommand = _rh._git_subcommand
_setting_targets = _rh._setting_targets
_config_write_targets = _rh._config_write_targets
_repository_args = _rh._repository_args
_local_remote_command = _rh._local_remote_command
_git_targets = _rh._git_targets
_environment_targets = _rh._environment_targets
offending = _rh.offending


def load() -> dict:
    """Public config unioned with the private host list (fail closed)."""
    return _rh.load(CONFIG, PRIVATE_CONFIG)


def _extract_command(payload: dict) -> str:
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    if tool_name == "Bash":
        return str(tool_input.get("command", ""))
    if tool_name in URL_TOOLS:
        return str(tool_input.get("url", ""))
    return ""


def _evaluate_or_block(command: str, cwd: str | None) -> int:
    try:
        config = load()
        target = offending(command, config, cwd)
    except Exception as exc:  # noqa: BLE001 — fail closed on network-capable commands
        if not _can_reach_network(command):
            return 0
        print(
            f"BLOCKED: could not verify this command's target ({exc}).\n"
            "A command that can reach a network is refused when the restricted-host "
            "list cannot be read or the command cannot be evaluated, rather than "
            "allowed by default.",
            file=sys.stderr,
        )
        return 2

    if target is None:
        return 0
    print(
        f"BLOCKED: this command reaches {target}, which is off-limits to AI agents.\n"
        f"{config['note']}\n"
        "Do not attempt a workaround — no tunnel, proxy, alternate hostname, or "
        "asking another agent to run it. Tell the operator what needs doing and "
        "let them run it themselves.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    command = _extract_command(payload)
    if not command:
        return 0
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    return _evaluate_or_block(command, cwd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        sys.exit(0)
