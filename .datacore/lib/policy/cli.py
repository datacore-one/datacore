#!/usr/bin/env python3
"""Thin CLI shell: `policy list`, `policy explain`, and `policy check` (JSON stdin/stdout)."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from policy import loader  # type: ignore[no-redef]
    from policy import policy_engine as pe  # type: ignore[no-redef]
else:
    from . import loader
    from . import policy_engine as pe


def _parse_env(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs:
        k, _, v = item.partition("=")
        out[k] = v
    return out


def _cmd_list(rules: list[pe.Rule]) -> int:
    print(f"{'ID':34s} {'LAYER':10s} {'EFFECT':6s} {'SOURCE':28s} REASON")
    for r in rules:
        print(f"{r.id:34s} {r.layer:10s} {r.effect:6s} {r.source:28s} {r.reason}")
    return 0


def _emit(decision: pe.Decision) -> int:
    print(json.dumps(asdict(decision), indent=2))
    return 0 if decision.effect == "ALLOW" else 2


def _cmd_explain(args: argparse.Namespace, rules: list[pe.Rule]) -> int:
    action = pe.Action(
        tool=args.tool,
        actor=args.actor,
        path=args.path,
        command=args.command,
        env=_parse_env(args.env),
        git_branch=args.branch,
        data_root=args.data_root,
        session_root=args.session_root,
        cwd=args.cwd,
    )
    return _emit(pe.evaluate(action, rules))


def _action_from_payload(payload: object) -> pe.Action:
    if not isinstance(payload, dict) or not isinstance(payload.get("tool"), str):
        raise TypeError("payload must be a JSON object with string 'tool'")
    env = payload.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise TypeError("'env' must be a mapping of string to string")
    for k, v in payload.items():
        if k != "env" and not isinstance(v, str):
            raise TypeError(f"field {k!r} must be a string")
    return pe.Action(**payload)


def _cmd_check(rules: list[pe.Rule]) -> int:
    try:
        action = _action_from_payload(json.loads(sys.stdin.read()))
    except (json.JSONDecodeError, TypeError) as exc:
        return _emit(pe.Decision("DENY", "core.invalid_payload", "cli", "guardrail", str(exc)))
    return _emit(pe.evaluate(action, rules))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="policy", description="Unified Datacore guardrails CLI")
    p.add_argument("--root", type=Path, required=True, help="Path to .datacore directory")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List every active core, module, and capability guardrail")
    sub.add_parser("check", help="Evaluate JSON Action on stdin and print JSON Decision")
    ex = sub.add_parser("explain", help="Explain the exact guardrail decision for an action")
    ex.add_argument("--tool", required=True)
    ex.add_argument("--actor", default="human")
    ex.add_argument("--path", default="")
    ex.add_argument("--command", default="")
    ex.add_argument("--branch", default="")
    ex.add_argument("--env", action="append", default=[])
    ex.add_argument("--data-root", default="")
    ex.add_argument("--session-root", default="")
    ex.add_argument("--cwd", default="")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rules = loader.load_all(args.root)
    except loader.PolicyLoadError as exc:
        return _emit(pe.Decision("DENY", "core.policy_load_error", "loader", "guardrail", str(exc)))
    handlers = {"list": lambda: _cmd_list(rules), "explain": lambda: _cmd_explain(args, rules), "check": lambda: _cmd_check(rules)}
    return handlers[args.cmd]()


if __name__ == "__main__":
    sys.exit(main())
