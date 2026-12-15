"""Claude Code harness adapter backed by HarnessKernel.

Outputs exact Claude Code hook JSON schemas for `PreToolUse` and `SessionStart`.
"""
from __future__ import annotations

from typing import Any

from .base import BaseAdapter


class ClaudeCodeAdapter(BaseAdapter):
    """Datacore governance adapter for Claude Code hooks (`PreToolUse`, `SessionStart`)."""

    harness_name = "claude"

    def pre_tool_use(self, payload: Any, *, record: bool = True) -> dict[str, Any] | None:
        """Evaluate a Claude Code `PreToolUse` hook payload.

        Returns `None` when allowed, or Claude Code's `hookSpecificOutput` deny
        object when refused or paused.
        """
        if not isinstance(payload, dict):
            return self._deny("invalid Claude PreToolUse payload")
        tool_name = payload.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return self._deny("Claude PreToolUse payload missing tool_name")
        tool_input = payload.get("tool_input") or {}
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

        result = self._evaluate(tool_name, tool_input, record=record, cwd=cwd)
        if result.blocked:
            return self._deny(result.reason)
        return None

    def session_start(self) -> dict[str, Any]:
        """Return a Claude Code `SessionStart` hook JSON payload with principal context."""
        info = self.kernel.resolve_principal()
        context = (
            f"Datacore identity: actor={info.actor}, principal={info.principal}, "
            f"writer={info.writer_id} (source={info.source})."
        )
        self.kernel.emit_receipt(
            "session.start",
            info.principal,
            "SessionStart",
            "allow",
            {"harness": self.harness_name, "actor": info.actor},
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            },
            "identity": info.to_dict(),
        }

    # Exact Claude Code hook event aliases
    PreToolUse = pre_tool_use
    SessionStart = session_start

    @staticmethod
    def _deny(reason: str) -> dict[str, Any]:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
