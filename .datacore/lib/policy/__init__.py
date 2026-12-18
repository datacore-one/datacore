"""Unified fail-closed ABAC Guardrail & Policy Engine for Datacore Core."""
from __future__ import annotations

from .loader import PolicyLoadError, load_all
from .policy_engine import Action, Decision, Rule, evaluate
from .shell_ast import ShellCommand, ShellParseError, extract_commands, extract_network_targets

__all__ = [
    "Action",
    "Decision",
    "PolicyLoadError",
    "Rule",
    "ShellCommand",
    "ShellParseError",
    "evaluate",
    "extract_commands",
    "extract_network_targets",
    "load_all",
]
