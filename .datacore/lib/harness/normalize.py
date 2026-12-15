"""Canonical tool-name and tool-input normalizer across all agent harnesses.

Every runtime names the same underlying capability differently:
  - Shell execution: Bash, bash, exec, exec_command, shell, shell_command,
    run_command, RunCommand, cmd, sh, terminal, execute_command, run_shell
    with `command`, `cmd` (str or argv list), `CommandLine`, `command_line`.
  - File write/edit/read: Write, write, write_file, create_file, Edit, edit,
    edit_file, replace_file_content, multi_replace_file_content, Read, read,
    read_file, view_file with `file_path`, `path`, `Path`, `TargetFile`, etc.
  - Patches: apply_patch, patch -> `patch` plus `Edit` per touched path.
  - Web fetch: WebFetch, web_fetch, fetch, http_request, read_url_content
    with `url`, `Url`, `uri`, `URI`.
  - Action-qualified & MCP tools: message -> openclaw_message.<action>,
    gateway -> openclaw_gateway.<action>, <server>__<tool> -> mcp__<server>__<tool>.

Normalizing every call into one canonical vocabulary before policy
classification closes tool-alias bypass gaps permanently across Claude Code,
Hermes, OpenClaw, DSH, Codex, Cursor, Antigravity, and MCP callers.
"""
from __future__ import annotations

import re
import shlex
from typing import Any

SHELL_ALIASES: frozenset[str] = frozenset({
    "bash",
    "exec",
    "exec_command",
    "shell",
    "shell_command",
    "run_command",
    "runcommand",
    "cmd",
    "sh",
    "terminal",
    "execute_command",
    "run_shell",
})

WRITE_ALIASES: frozenset[str] = frozenset({
    "write",
    "write_file",
    "writefile",
    "create_file",
    "createfile",
})

EDIT_ALIASES: frozenset[str] = frozenset({
    "edit",
    "edit_file",
    "editfile",
    "replace_file_content",
    "multi_replace_file_content",
    "str_replace",
    "str_replace_editor",
})

READ_ALIASES: frozenset[str] = frozenset({
    "read",
    "read_file",
    "readfile",
    "view_file",
    "viewfile",
})

PATCH_ALIASES: frozenset[str] = frozenset({
    "apply_patch",
    "patch",
})

WEB_ALIASES: frozenset[str] = frozenset({
    "web_fetch",
    "webfetch",
    "fetch",
    "http_request",
    "read_url_content",
})

EXTRA_RENAMES: dict[str, str] = {
    "cron": "cronjob",
    "spawn_agent": "delegate_task",
    "browser": "browser_openclaw",
}

#: Action-qualified tools -> default action assumed when none is provided.
ACTION_QUALIFIED: dict[str, str] = {
    "message": "send",
    "gateway": "",
}

_COMMAND_KEYS: tuple[str, ...] = ("command", "cmd", "CommandLine", "command_line", "commandLine")
_PATH_KEYS: tuple[str, ...] = ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "filePath")
_URL_KEYS: tuple[str, ...] = ("url", "Url", "uri", "URI", "endpoint")

_PATCH_FILE_RE = re.compile(
    r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$",
    re.M,
)


def normalize_path(path_value: str, cwd: str | None = None) -> str:
    """Normalize a path so relative paths carry a leading slash (`./rel` or `<cwd>/rel`).

    Keeping a slash before relative paths ensures policy patterns anchored on
    `/.datacore/...` or `/.env` match regardless of whether the harness passed
    an absolute or relative path. Already-absolute, home-prefixed, or `./` / `../`
    paths are returned unchanged (idempotent).
    """
    p = str(path_value)
    if not p or p.startswith(("/", "~", "./", "../")):
        return p
    if cwd and str(cwd).startswith("/"):
        return str(cwd).rstrip("/") + "/" + p
    return "./" + p


def _coerce_command_value(value: Any) -> str | None:
    """Convert a command string or argv list into a shell command string."""
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
        return " ".join(shlex.quote(x) for x in value)
    return None


def _extract_command(params: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return `(command_string, source_key)` from `params`, or `(None, None)`."""
    for key in _COMMAND_KEYS:
        cmd = _coerce_command_value(params.get(key))
        if cmd is not None:
            return cmd, key
    return None, None


def _strip_namespace_prefix(name: str) -> str:
    """Strip optional runtime tool namespace prefixes like `default_api:`."""
    cleaned = name.strip()
    if ":" in cleaned and not cleaned.startswith("mcp__"):
        prefix, rest = cleaned.split(":", 1)
        if prefix.lower() in ("default_api", "builtin", "tool", "tools") and rest:
            return rest.strip()
    return cleaned


def canonical_tool_name(tool_name: str, tool_input: Any = None) -> str:
    """Return the primary canonical tool name for `tool_name`."""
    calls = normalize_calls(tool_name, tool_input, strict_shell=False)
    return calls[0][0] if calls else tool_name


def normalize_calls(
    tool_name: str,
    tool_input: Any = None,
    *,
    harness: str | None = None,
    derived_paths: list[str] | None = None,
    tool_kind: str | None = None,
    cwd: str | None = None,
    strict_shell: bool = False,
) -> list[tuple[str, Any]]:
    """Normalize one harness tool call into one or more canonical `(tool_name, tool_input)` calls.

    Idempotent on already-canonical calls (e.g., `("Bash", {"command": ...})`,
    `("Edit", {"file_path": "/abs/path"})`).

    Raises `ValueError` when `tool_name` is missing/empty, or when `strict_shell=True`
    and a shell tool call carries no readable command (and is not `code_mode_exec`).
    """
    _ = harness  # reserved for future harness-specific disambiguation
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("tool call without a tool name")

    raw_name = _strip_namespace_prefix(tool_name)
    low = raw_name.lower()

    if isinstance(tool_input, dict):
        params: dict[str, Any] = dict(tool_input)
        was_dict = True
    elif isinstance(tool_input, str):
        params = {}
        was_dict = False
    else:
        params = {}
        was_dict = isinstance(tool_input, dict)

    effective_cwd = cwd or params.get("workdir") or params.get("cwd")
    if not isinstance(effective_cwd, str):
        effective_cwd = None

    # 1. Shell aliases -> Bash (or execute_code when code_mode_exec / code without command)
    if low in SHELL_ALIASES:
        if not was_dict and isinstance(tool_input, str):
            if tool_input.strip():
                return [("Bash", {"command": tool_input})]
            if strict_shell:
                raise ValueError(f"cannot read the command of this {tool_name} call")
            return [("Bash", tool_input)]

        has_own_command = isinstance(params.get("command"), str) and bool(params["command"].strip())
        cmd, src_key = _extract_command(params)
        if cmd is None:
            if tool_kind == "code_mode_exec" or isinstance(params.get("code"), str):
                return [("execute_code", params)]
            if strict_shell:
                raise ValueError(f"cannot read the command of this {tool_name} call")
            return [("Bash", params)]

        normalized = dict(params)
        normalized["command"] = cmd
        # When `command` was derived from an alias key (`cmd`, `CommandLine`, etc.)
        # because no non-empty string `command` existed, drop that single alias key
        # so standing-grant checks do not treat the alias copy as a second command.
        # If a non-empty `command` was already present alongside another alias key,
        # keep both keys so every field is still inspected (fail closed).
        if not has_own_command and src_key and src_key != "command":
            normalized.pop(src_key, None)
        return [("Bash", normalized)]

    # 2. Patch aliases -> patch + Edit per touched path
    if low in PATCH_ALIASES:
        calls: list[tuple[str, Any]] = [("patch", params if was_dict else tool_input)]
        text_parts = [str(v) for v in params.values() if isinstance(v, str)]
        if isinstance(tool_input, str):
            text_parts.append(tool_input)
        text = "\n".join(text_parts)
        paths = [a or b for a, b in _PATCH_FILE_RE.findall(text)]
        if derived_paths:
            paths.extend(p for p in derived_paths if isinstance(p, str) and p.strip())
        for key in _PATH_KEYS:
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val)
        for p in dict.fromkeys(paths):
            calls.append(("Edit", {"file_path": normalize_path(p, effective_cwd)}))
        return calls

    # 3. File write / edit / read aliases
    if low in WRITE_ALIASES or low in EDIT_ALIASES or low in READ_ALIASES:
        target = "Write" if low in WRITE_ALIASES else ("Edit" if low in EDIT_ALIASES else "Read")
        if not was_dict:
            return [(target, tool_input)]
        normalized = dict(params)
        has_file_path = isinstance(normalized.get("file_path"), str) and bool(normalized["file_path"].strip())
        if has_file_path:
            normalized["file_path"] = normalize_path(normalized["file_path"], effective_cwd)
        else:
            for key in _PATH_KEYS:
                if key == "file_path":
                    continue
                val = normalized.get(key)
                if isinstance(val, str) and val.strip():
                    normalized["file_path"] = normalize_path(val, effective_cwd)
                    normalized.pop(key, None)
                    break
        return [(target, normalized)]

    # 4. Web / fetch aliases -> WebFetch
    if low in WEB_ALIASES:
        if not was_dict:
            return [("WebFetch", {"url": tool_input} if isinstance(tool_input, str) else tool_input)]
        normalized = dict(params)
        has_url = isinstance(normalized.get("url"), str) and bool(normalized["url"].strip())
        if not has_url:
            for key in _URL_KEYS:
                if key == "url":
                    continue
                val = normalized.get(key)
                if isinstance(val, str) and val.strip():
                    normalized["url"] = val
                    normalized.pop(key, None)
                    break
        return [("WebFetch", normalized)]

    # 5. Extra renames (cron, spawn_agent, browser)
    if low in EXTRA_RENAMES:
        return [(EXTRA_RENAMES[low], params if was_dict else tool_input)]

    # 6. Action-qualified tools (message, gateway)
    if low in ACTION_QUALIFIED:
        action = params.get("action")
        resolved_action = action.strip() if isinstance(action, str) and action.strip() else ACTION_QUALIFIED[low]
        return [(f"openclaw_{low}.{resolved_action}", params if was_dict else tool_input)]

    # 7. Unprefixed MCP tools (<server>__<tool> -> mcp__<server>__<tool>)
    if "__" in raw_name and not raw_name.startswith("mcp__"):
        return [("mcp__" + raw_name, params if was_dict else tool_input)]

    return [(raw_name, params if was_dict else tool_input)]


def normalize_openclaw_event(event: dict[str, Any]) -> list[tuple[str, Any]]:
    """Normalize an OpenClaw `before_tool_call` event into canonical `(tool_name, tool_input)` calls."""
    if not isinstance(event, dict):
        raise ValueError("invalid tool-policy request")
    name = event.get("toolName")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("tool call without a tool name")
    params = event.get("params")
    params = dict(params) if isinstance(params, dict) else {}
    return normalize_calls(
        name,
        params,
        harness="openclaw",
        derived_paths=event.get("derivedPaths") if isinstance(event.get("derivedPaths"), list) else None,
        tool_kind=event.get("toolKind") if isinstance(event.get("toolKind"), str) else None,
        strict_shell=True,
    )
