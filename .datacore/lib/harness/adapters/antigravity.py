"""Antigravity harness adapter backed by HarnessKernel.

Normalizes Antigravity tool schemas (`run_command` with `CommandLine`,
`write_file`/`edit_file`/`read_file` with `Path`, `replace_file_content` with
`TargetFile`, `read_url_content` with `Url`, etc.) and evaluates them through
`HarnessKernel`.
"""
from __future__ import annotations

from typing import Any

from .base import BaseAdapter


class AntigravityAdapter(BaseAdapter):
    """Datacore governance adapter for Antigravity (`PreToolUse`, `PreInvocation`)."""

    harness_name = "antigravity"

    def pre_tool_use(self, payload: Any, *, record: bool = True) -> dict[str, Any]:
        """Evaluate an Antigravity `PreToolUse` event."""
        if not isinstance(payload, dict):
            return {"allow": False, "decision": "deny", "reason": "invalid Antigravity PreToolUse payload"}
        tool_name = payload.get("tool_name") or payload.get("tool") or payload.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return {"allow": False, "decision": "deny", "reason": "Antigravity payload missing tool name"}
        tool_input = (
            payload.get("tool_input")
            if "tool_input" in payload
            else payload.get("arguments")
            if "arguments" in payload
            else payload.get("args")
            if "args" in payload
            else payload.get("input")
        )
        if tool_input is None:
            tool_input = {}
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

        result = self._evaluate(tool_name, tool_input, record=record, cwd=cwd)
        if result.blocked:
            return {
                "allow": False,
                "decision": "deny",
                "reason": result.reason,
                "effects": result.effects,
                "canonical_tool": result.canonical_tool,
                "receipt": result.receipt,
            }
        return {
            "allow": True,
            "decision": "allow",
            "reason": result.reason,
            "canonical_tool": result.canonical_tool,
            "receipt": result.receipt,
        }

    def pre_invocation(self, payload: Any, *, record: bool = True) -> dict[str, Any]:
        """Evaluate an Antigravity `PreInvocation` event (budget + tool policy)."""
        if not isinstance(payload, dict):
            return {"allow": False, "decision": "deny", "reason": "invalid Antigravity PreInvocation payload"}
        spent = payload.get("spent_usd")
        ceiling = payload.get("ceiling_usd")
        if spent is not None and ceiling is not None:
            budget = self.kernel.check_budget(spent, ceiling)
            if budget.blocked:
                return {
                    "allow": False,
                    "decision": "deny",
                    "reason": budget.reason,
                    "budget": budget.to_dict(),
                    "receipt": budget.receipt,
                }
        return self.pre_tool_use(payload, record=record)

    # Exact Antigravity hook event aliases
    PreToolUse = pre_tool_use
    PreInvocation = pre_invocation
