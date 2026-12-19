#!/usr/bin/env python3
"""Antigravity hook bridge: run Datacore's guards on Antigravity's tool calls.

Datacore's guards are Claude Code hooks. They read Claude's payload shape
(`tool_name` "Bash" / "Write" / "Edit", `tool_input.command`, `file_path`,
`content`, `new_string`, `edits`) and block by exiting 2 with the reason on
stderr.

Antigravity sends camelCase protojson payloads on stdin:

    {
      "hookEventName": "PreToolUse",
      "cwd": "/path/to/workspace",
      "workspacePaths": ["/path/to/workspace"],
      "conversationId": "...",
      "transcriptPath": "...",
      "toolCall": {
        "id": "toolu_01",
        "name": "run_command",
        "args": {"CommandLine": "npm test"}
      }
    }

This bridge translates each Antigravity event into the Claude shape, runs the
real guard scripts unchanged, and turns a block into Antigravity's
`{"decision": "deny", "reason": "..."}`.

It never emits an allow: saying nothing leaves Antigravity's own sandbox and
approval flow in charge. Failures fail open, except for shell commands, where
the host guard is contractual: a shell event this bridge cannot evaluate is
denied, as the guard itself does.

Registered by install.py in the datacore Antigravity plugin's root `hooks.json`
for `PreToolUse`.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lib"   # <root>/.datacore/lib
GUARDS = {
    "write": [LIB / "hooks" / "org_date_prewrite.py"],
    "shell": [LIB / "hooks" / "restricted_hosts_guard.py"],
}
SHELL_TOOLS = {"run_command", "Bash", "Shell", "run_terminal_cmd", "terminal"}
WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "Write",
    "Edit",
    "MultiEdit",
}
PATH_KEYS = ("Path", "TargetFile", "file_path", "path", "target_file", "file", "filePath")
TEXT_KEYS = (
    "Content",
    "CodeContent",
    "Replacement",
    "ReplacementContent",
    "content",
    "contents",
    "new_string",
    "text",
)
CMD_KEYS = ("CommandLine", "command", "cmd")


def _extract_edits(args: dict) -> list[dict] | None:
    """Normalise Antigravity multi-edit arrays into Claude's `[{new_string}]` shape."""
    for key, text_key in (
        ("Edits", "Replacement"),
        ("ReplacementChunks", "ReplacementContent"),
        ("edits", "new_string"),
    ):
        raw = args.get(key)
        if not isinstance(raw, list):
            continue
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            text = (
                item.get(text_key)
                or item.get("new_string")
                or item.get("Replacement")
                or item.get("ReplacementContent")
                or ""
            )
            if isinstance(text, str):
                out.append({"new_string": text})
        return out
    return None


def normalize(payload: dict) -> tuple[str, dict] | None:
    """Return `(kind, Claude-shaped payload)` for an event a guard cares about, else None."""
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tool = str(tool_call.get("name") or "")
        args = tool_call.get("args")
    else:
        tool = str(payload.get("tool_name") or "")
        args = payload.get("tool_input")

    if not isinstance(args, dict):
        args = {}

    cwd = (
        args.get("Cwd")
        or args.get("working_directory")
        or payload.get("cwd")
        or next(iter(payload.get("workspacePaths") or []), None)
    )

    if tool in SHELL_TOOLS:
        command = next((args[k] for k in CMD_KEYS if isinstance(args.get(k), str)), None)
        if not isinstance(command, str):
            raise ValueError("shell tool call without a command string")
        return "shell", {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}

    if tool in WRITE_TOOLS:
        path = next((args[k] for k in PATH_KEYS if isinstance(args.get(k), str)), "")
        claude_input: dict = {"file_path": path}
        edits = _extract_edits(args)
        if edits is not None:
            claude_input["edits"] = edits
        else:
            claude_input["content"] = next(
                (args[k] for k in TEXT_KEYS if isinstance(args.get(k), str)), ""
            )
        return "write", {"tool_name": "Write", "tool_input": claude_input, "cwd": cwd}

    return None


def run_guards(kind: str, claude_payload: dict) -> str | None:
    """Return the first guard's block reason, or None if every guard allows."""
    for guard in GUARDS[kind]:
        result = subprocess.run(
            [sys.executable, str(guard)],
            input=json.dumps(claude_payload),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode == 2:
            return (result.stderr or result.stdout or f"blocked by {guard.name}").strip()
    return None


STATE = LIB.parent / "state"


def audit(payload: dict, kind: str | None, decision: str) -> None:
    """One line per event: which event, tool, kind, and decision. Never command or file content."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tool_call = payload.get("toolCall")
        tool = tool_call.get("name") if isinstance(tool_call, dict) else payload.get("tool_name")
        with open(STATE / "antigravity-hook.log", "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "event": payload.get("hookEventName") or payload.get("hook_event_name"),
                        "tool": tool,
                        "kind": kind,
                        "decision": decision,
                    }
                )
                + "\n"
            )
    except OSError:
        pass


def deny(reason: str) -> None:
    print(json.dumps({"decision": "deny", "reason": reason}))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        found = normalize(payload)
    except ValueError as exc:
        audit(payload, "shell", "deny")
        deny(
            f"Could not evaluate this shell command ({exc}); "
            "Datacore's host guard refuses what it cannot check."
        )
        return 0
    if found is None:
        audit(payload, None, "ignore")
        return 0
    kind, claude_payload = found
    try:
        reason = run_guards(kind, claude_payload)
    except Exception as exc:  # noqa: BLE001 — see module docstring on failure behaviour
        if kind == "shell":
            audit(payload, kind, "deny")
            deny(f"Datacore's host guard could not run ({exc}); refusing rather than allowing unchecked.")
        else:
            audit(payload, kind, "error-allow")
        return 0
    audit(payload, kind, "deny" if reason else "allow")
    if reason:
        deny(reason)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — a crash must not block unrelated work
        sys.exit(0)
