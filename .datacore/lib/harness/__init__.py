"""Datacore Harness Adapter Layer.

Provides uniform tool-call normalization, principal resolution, anti-impersonation,
canonical task-ledger operations, budget enforcement, and structured evidence
receipts across all supported AI agent harnesses (Claude Code, Hermes, OpenClaw,
DSH, Codex, Cursor, Antigravity, and MCP).
"""
from __future__ import annotations

from .normalize import (
    ACTION_QUALIFIED,
    EDIT_ALIASES,
    EXTRA_RENAMES,
    PATCH_ALIASES,
    READ_ALIASES,
    SHELL_ALIASES,
    WEB_ALIASES,
    WRITE_ALIASES,
    canonical_tool_name,
    normalize_calls,
    normalize_openclaw_event,
    normalize_path,
)
from .kernel import (
    BudgetDecision,
    BudgetExceededError,
    GovernanceError,
    HarnessKernel,
    ImpersonationError,
    LedgerRuleError,
    PolicyResult,
    PrincipalError,
    PrincipalInfo,
)

__all__ = [
    "ACTION_QUALIFIED",
    "BudgetDecision",
    "BudgetExceededError",
    "EDIT_ALIASES",
    "EXTRA_RENAMES",
    "GovernanceError",
    "HarnessKernel",
    "ImpersonationError",
    "LedgerRuleError",
    "PATCH_ALIASES",
    "PolicyResult",
    "PrincipalError",
    "PrincipalInfo",
    "READ_ALIASES",
    "SHELL_ALIASES",
    "WEB_ALIASES",
    "WRITE_ALIASES",
    "canonical_tool_name",
    "normalize_calls",
    "normalize_openclaw_event",
    "normalize_path",
]
