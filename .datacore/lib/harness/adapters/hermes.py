"""Thin Hermes harness adapter backed by HarnessKernel."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .base import BaseAdapter

MARK_START = "<!-- datacore:principal (generated — edits are overwritten) -->"
MARK_END = "<!-- /datacore:principal -->"
_BLOCK_RE = re.compile(re.escape(MARK_START) + r".*?" + re.escape(MARK_END), re.S)


class HermesAdapter(BaseAdapter):
    """Datacore governance adapter for the Hermes agent runtime."""

    harness_name = "hermes"

    def on_session_start(self, *, memory_file: Path | str | None = None) -> dict[str, Any]:
        """Resolve principal identity and optionally refresh Hermes's injected identity block."""
        info = self.kernel.resolve_principal()
        block = (
            f"{MARK_START}\n"
            f"- Actor: `{info.actor}`\n"
            f"- Principal: `{info.principal}`\n"
            f"- Writer: `{info.writer_id}`\n"
            f"- Source: `{info.source}`\n"
            f"{MARK_END}"
        )
        if memory_file is not None:
            path = Path(memory_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
            if _BLOCK_RE.search(existing):
                updated = _BLOCK_RE.sub(block, existing, count=1)
            else:
                sep = "\n\n" if existing.strip() else ""
                updated = existing.rstrip() + sep + block + "\n"
            path.write_text(updated, encoding="utf-8")
        receipt = self.kernel.emit_receipt(
            "session.start",
            info.principal,
            "on_session_start",
            "allow",
            {"harness": self.harness_name, "actor": info.actor},
        )
        return {"ok": True, "identity": info.to_dict(), "context_block": block, "receipt": receipt}

    def pre_tool_call(
        self,
        tool_name: str,
        tool_input: Any = None,
        *,
        record: bool = True,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate a Hermes tool call (e.g. `terminal`, `write_file`, `patch`, `Bash`)."""
        result = self._evaluate(tool_name, tool_input or {}, record=record, cwd=cwd)
        if result.blocked:
            return {
                "allow": False,
                "block": True,
                "reason": result.reason,
                "effects": result.effects,
                "receipt": result.receipt,
            }
        return {
            "allow": True,
            "block": False,
            "reason": result.reason,
            "receipt": result.receipt,
        }

    def pre_llm_call(
        self,
        *,
        spent_usd: float | None = None,
        ceiling_usd: float | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Enforce budget ceiling and return principal context before an LLM request."""
        spent = spent_usd if spent_usd is not None else self.kernel.budget_spent_usd
        ceiling = ceiling_usd if ceiling_usd is not None else self.kernel.budget_ceiling_usd
        if spent is not None and ceiling is not None:
            budget = self.kernel.check_budget(spent, ceiling)
            if budget.blocked:
                return {
                    "allow": False,
                    "block": True,
                    "reason": budget.reason,
                    "budget": budget.to_dict(),
                    "receipt": budget.receipt,
                }
        info = self.kernel.resolve_principal()
        return {
            "allow": True,
            "block": False,
            "identity": info.to_dict(),
            "message_count": len(messages) if isinstance(messages, list) else 0,
        }
