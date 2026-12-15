"""Shared base class for thin Datacore harness adapters."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..kernel import GovernanceError, HarnessKernel, PolicyResult


class BaseAdapter:
    """Thin base adapter delegating all governance logic to `HarnessKernel`."""

    harness_name: str = "generic"

    def __init__(self, kernel: HarnessKernel | None = None, **kernel_kwargs: Any) -> None:
        if kernel is not None:
            self.kernel = kernel
        else:
            kernel_kwargs.setdefault("harness_name", self.harness_name)
            self.kernel = HarnessKernel(**kernel_kwargs)

    def whoami(self) -> dict[str, Any]:
        """Return the resolved DIP-0044 principal record."""
        return self.kernel.resolve_principal().to_dict()

    def check_budget(self, spent_usd: float, ceiling_usd: float) -> dict[str, Any]:
        """Check monthly spending against ceiling."""
        return self.kernel.check_budget(spent_usd, ceiling_usd).to_dict()

    def delegate(
        self,
        space_dir: Path | str,
        title: str,
        *,
        state: str = "TODO",
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Create a task in the canonical taskledger, refusing impersonation."""
        try:
            return self.kernel.ledger_create_task(space_dir, title, state=state, actor=actor, **fields)
        except GovernanceError as exc:
            return {"ok": False, "blocked": True, "error": type(exc).__name__, "reason": str(exc)}

    def claim(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Claim a task in the canonical taskledger."""
        try:
            return self.kernel.ledger_claim_task(space_dir, task_id, actor=actor)
        except GovernanceError as exc:
            return {"ok": False, "blocked": True, "error": type(exc).__name__, "reason": str(exc)}

    def review(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Move a task to REVIEW in the canonical taskledger."""
        try:
            return self.kernel.ledger_set_review(space_dir, task_id, actor=actor, **fields)
        except GovernanceError as exc:
            return {"ok": False, "blocked": True, "error": type(exc).__name__, "reason": str(exc)}

    def close(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        state: str = "DONE",
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Close a task in the canonical taskledger (enforces no agent self-close)."""
        try:
            return self.kernel.ledger_close_task(space_dir, task_id, state=state, actor=actor, **fields)
        except GovernanceError as exc:
            return {"ok": False, "blocked": True, "error": type(exc).__name__, "reason": str(exc)}

    def ledger_check(self, space_dir: Path | str) -> dict[str, Any]:
        """Run canonical taskledger integrity and replay checks."""
        return self.kernel.ledger_check(space_dir)

    def _evaluate(
        self,
        tool_name: str,
        tool_input: Any,
        *,
        record: bool = True,
        derived_paths: list[str] | None = None,
        tool_kind: str | None = None,
        cwd: str | None = None,
    ) -> PolicyResult:
        return self.kernel.evaluate_tool(
            tool_name,
            tool_input,
            harness=self.harness_name,
            record=record,
            derived_paths=derived_paths,
            tool_kind=tool_kind,
            cwd=cwd,
        )
