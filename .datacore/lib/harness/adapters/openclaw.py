"""Full OpenClaw harness adapter backed by HarnessKernel."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..kernel import GovernanceError
from .base import BaseAdapter


class OpenClawAdapter(BaseAdapter):
    """Datacore governance adapter for OpenClaw (and Codex-via-OpenClaw)."""

    harness_name = "openclaw"

    def on_session_start(self) -> dict[str, Any]:
        """Resolve principal identity and emit a session-start evidence receipt."""
        info = self.kernel.resolve_principal()
        receipt = self.kernel.emit_receipt(
            "session.start",
            info.principal,
            "on_session_start",
            "allow",
            {"harness": self.harness_name, "actor": info.actor},
        )
        return {"ok": True, "identity": info.to_dict(), "receipt": receipt}

    def before_tool_call(self, event: Any, *, record: bool = True) -> dict[str, Any]:
        """Evaluate an OpenClaw `before_tool_call` event (`toolName`, `params`, ...)."""
        if not isinstance(event, dict):
            return {"block": True, "blockReason": "invalid tool-policy request"}
        tool_name = event.get("toolName") or event.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return {"block": True, "blockReason": "tool call without a tool name"}
        params = event.get("params") if "params" in event else event.get("tool_input")
        params = dict(params) if isinstance(params, dict) else {}
        derived_paths = event.get("derivedPaths") if isinstance(event.get("derivedPaths"), list) else None
        tool_kind = event.get("toolKind") if isinstance(event.get("toolKind"), str) else None
        cwd = params.get("workdir") or params.get("cwd")
        cwd = cwd if isinstance(cwd, str) else None

        result = self._evaluate(
            tool_name,
            params,
            record=record,
            derived_paths=derived_paths,
            tool_kind=tool_kind,
            cwd=cwd,
        )
        if result.blocked:
            return {"block": True, "blockReason": result.reason, "receipt": result.receipt}
        return {"block": False, "receipt": result.receipt}

    def ledger_append(
        self,
        space_dir: Path | str,
        operation: str,
        *,
        task_id: str | None = None,
        title: str | None = None,
        state: str | None = None,
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Append a canonical taskledger operation (`create`, `claim`, `review`, `close`)."""
        op = (operation or "").strip().lower()
        try:
            if op == "create":
                if not title:
                    return {"ok": False, "blocked": True, "error": "ValueError", "reason": "title is required"}
                return self.kernel.ledger_create_task(
                    space_dir, title, state=state or "TODO", actor=actor, **fields
                )
            if op == "claim":
                if not task_id:
                    return {"ok": False, "blocked": True, "error": "ValueError", "reason": "task_id is required"}
                return self.kernel.ledger_claim_task(space_dir, task_id, actor=actor)
            if op == "review":
                if not task_id:
                    return {"ok": False, "blocked": True, "error": "ValueError", "reason": "task_id is required"}
                return self.kernel.ledger_set_review(space_dir, task_id, actor=actor, **fields)
            if op == "close":
                if not task_id:
                    return {"ok": False, "blocked": True, "error": "ValueError", "reason": "task_id is required"}
                return self.kernel.ledger_close_task(
                    space_dir, task_id, state=state or "DONE", actor=actor, **fields
                )
            return {
                "ok": False,
                "blocked": True,
                "error": "ValueError",
                "reason": f"unsupported ledger operation {operation!r}",
            }
        except GovernanceError as exc:
            return {"ok": False, "blocked": True, "error": type(exc).__name__, "reason": str(exc)}
