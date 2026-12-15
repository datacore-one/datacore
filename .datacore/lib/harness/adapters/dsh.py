"""Native DeepSeek Harness (DSH) adapter backed by HarnessKernel.

Can be used in-process via `DshAdapter` or invoked as a fail-closed CLI bridge
by `dsh_plugin/index.mjs`:

    python3 -m harness.adapters.dsh < event.json
"""
from __future__ import annotations

import json
import sys
from typing import Any

from ..kernel import HarnessKernel
from .base import BaseAdapter


def _block(reason: str, receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"block": True, "blockReason": reason}
    if receipt is not None:
        out["receipt"] = receipt
    return out


class DshAdapter(BaseAdapter):
    """Datacore governance adapter for DeepSeek Harness (DSH)."""

    harness_name = "dsh"

    def on_session_start(self) -> dict[str, Any]:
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
        """Evaluate a DSH `before_tool_call` event payload (fail closed)."""
        if not isinstance(event, dict):
            return _block("invalid DSH tool-call event")
        tool_name = event.get("tool_name") or event.get("toolName") or event.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _block("DSH tool-call event missing tool name")
        tool_input = (
            event.get("tool_input")
            if "tool_input" in event
            else event.get("input")
            if "input" in event
            else event.get("params")
            if "params" in event
            else event.get("arguments")
        )
        if tool_input is None:
            tool_input = {}
        derived_paths = event.get("derivedPaths") if isinstance(event.get("derivedPaths"), list) else None
        tool_kind = event.get("toolKind") if isinstance(event.get("toolKind"), str) else None
        cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None

        result = self._evaluate(
            tool_name,
            tool_input,
            record=record,
            derived_paths=derived_paths,
            tool_kind=tool_kind,
            cwd=cwd,
        )
        if result.blocked:
            return _block(result.reason, result.receipt)
        return {"block": False, "receipt": result.receipt}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `dsh_plugin/index.mjs`: reads JSON on stdin, writes one JSON decision."""
    import argparse

    parser = argparse.ArgumentParser(prog="harness.adapters.dsh", add_help=False)
    parser.add_argument("--policy", dest="policy_path", default=None)
    parser.add_argument("--no-record", action="store_true", default=False)
    try:
        args, _ = parser.parse_known_args(argv)
        raw = sys.stdin.read()
        event = json.loads(raw)
    except (ValueError, OSError, SystemExit):
        print(json.dumps(_block("invalid DSH tool-policy JSON request")))
        return 0
    try:
        kernel = HarnessKernel(
            harness_name="dsh",
            policy_path=args.policy_path,
        )
        adapter = DshAdapter(kernel)
        decision = adapter.before_tool_call(event, record=not args.no_record)
        out = {"block": bool(decision.get("block", True))}
        if out["block"]:
            out["blockReason"] = str(decision.get("blockReason") or "refused by Datacore tool policy")
        print(json.dumps(out))
    except Exception as exc:  # noqa: BLE001 — fail closed
        print(json.dumps(_block(f"Datacore DSH policy unavailable ({type(exc).__name__}); call refused")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
