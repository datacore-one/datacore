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
    from policy import loader, policy_engine as pe  # type: ignore[no-redef]
else:
    from . import loader, policy_engine as pe


def _parse_env(pairs: list[str]) -> dict[str, str]:
    return {k: v for item in pairs for k, _, v in [item.partition("=")]}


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
        tool=args.tool, actor=args.actor, path=args.path, command=args.command, env=_parse_env(args.env),
        git_branch=args.branch, data_root=args.data_root, session_root=args.session_root, cwd=args.cwd,
    )
    return _emit(pe.evaluate(action, rules))


def _action_from_payload(payload: object) -> pe.Action:
    if not isinstance(payload, dict) or not isinstance(payload.get("tool"), str):
        raise TypeError("payload must be a JSON object with string 'tool'")
    env = payload.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise TypeError("'env' must be a mapping of string to string")
    if any(k != "env" and not isinstance(v, str) for k, v in payload.items()):
        raise TypeError("non-env fields must be strings")
    return pe.Action(**payload)


def _cmd_check(rules: list[pe.Rule]) -> int:
    try:
        action = _action_from_payload(json.loads(sys.stdin.read()))
    except (json.JSONDecodeError, TypeError) as exc:
        return _emit(pe.Decision("DENY", "core.invalid_payload", "cli", "guardrail", str(exc)))
    return _emit(pe.evaluate(action, rules))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="policy", description="Unified Datacore guardrails CLI")
    p.add_argument("--root", type=Path, required=True)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("check")
    ex = sub.add_parser("explain")
    ex.add_argument("--tool", required=True)
    for flag in ("--path", "--command", "--branch", "--data-root", "--session-root", "--cwd"):
        ex.add_argument(flag, default="")
    ex.add_argument("--actor", default="human")
    ex.add_argument("--env", action="append", default=[])
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rules = loader.load_all(args.root)
    except loader.PolicyLoadError as exc:
        return _emit(pe.Decision("DENY", "core.policy_load_error", "loader", "guardrail", str(exc)))
    if args.cmd == "list":
        return _cmd_list(rules)
    return _cmd_explain(args, rules) if args.cmd == "explain" else _cmd_check(rules)


if __name__ == "__main__":
    sys.exit(main())
