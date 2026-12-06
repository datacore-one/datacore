#!/usr/bin/env python3
"""Wire Datacore into Google Antigravity (`agy` CLI / IDE / App) as a native plugin.

    python3 .datacore/adapters/antigravity/install.py            # build plugin & link globally
    python3 .datacore/adapters/antigravity/install.py --dry-run  # show what would be written
    python3 .datacore/adapters/antigravity/install.py doctor     # live checks, ok / FAIL / n-a

Why a global plugin instead of workspace-only dotfiles:
Antigravity stops upward discovery at the nearest `.git` root. Starting `agy`
inside a nested project repo (`<space>/2-projects/<repo>/`) therefore never
sees `<root>/GEMINI.md`, `<root>/AGENTS.md`, or `<root>/.agents/`. Packaging
Datacore as a native Antigravity plugin linked at `~/.gemini/config/plugins/datacore`
makes Datacore active in every workspace while keeping every machine-local file
under `<root>/.datacore/state/antigravity/datacore/` (gitignored).

What the generated plugin contains:
- plugin.json        : plugin manifest (`{"name": "datacore", "version": "1.0.0", ...}`)
- mcp_config.json    : registers `datacore` (@datacore-one/mcp) with DATACORE_PATH
                       and DATACORE_PYTHON; includes `plur` only when not already
                       configured in `~/.gemini/config/mcp_config.json` (or `--with-plur`)
- hooks.json         : at plugin root (mandatory for native plugins); wires `hook.py`
                       on `PreToolUse` for Antigravity shell & write tools
- rules/AGENTS.md    : compact (<24 KB, Antigravity's per-file rule cap) Datacore
                       orientation rule
- skills/<name>/     : links every skill in `.datacore/skills/*` and every command in
                       `.datacore/commands/*.md` (carrying `name:` + `description:`
                       YAML frontmatter). Commands >24 KB (`wrap-up`, `today`,
                       `tomorrow`, `continue`) use a thin progressive-disclosure
                       `SKILL.md` wrapper pointing to `references/<name>.md` so
                       Antigravity never truncates them at its 24 KB skill cap.

Leaves `~/.gemini/config/mcp_config.json`, `hooks.json`, and unrelated plugins
untouched. Refuses to clobber a non-symlink directory at `~/.gemini/config/plugins/datacore`.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_NAME = "datacore"
PLUGIN_VERSION = "1.0.0"
BRIDGE_MARK = "adapters/antigravity/hook.py"
RULE_BYTE_CAP = 24_000
SKILL_BYTE_CAP = 24_000
WINDOWS = os.name == "nt"
PRE_TOOL_MATCHER = (
    "run_command|edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file"
)
MCP_PACKAGES = {"datacore-mcp": "@datacore-one/mcp", "plur-mcp": "@plur-ai/mcp"}


class InstallError(Exception):
    pass


@dataclass
class Tools:
    datacore_mcp: str | None
    datacore_mcp_args: list[str]
    plur_mcp: str | None
    python: str


def default_root() -> Path:
    return Path(os.environ.get("DATACORE_PATH") or HERE.parents[2]).resolve()


def default_gemini_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".gemini" / "config"


def default_plugin_dir(root: Path) -> Path:
    return root / ".datacore" / "state" / "antigravity" / PLUGIN_NAME


def _datacore_mcp_from_root_mcp_json(root: Path) -> tuple[str | None, list[str]]:
    """Fallback to `<root>/.mcp.json` when `datacore-mcp` is not on PATH."""
    cfg_path = root / ".mcp.json"
    if not cfg_path.exists():
        return None, []
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None, []
    srv = (data.get("mcpServers") or {}).get("datacore")
    if not isinstance(srv, dict):
        return None, []
    cmd = srv.get("command")
    args = srv.get("args") or []
    if isinstance(cmd, str) and cmd and isinstance(args, list):
        return cmd, [str(a) for a in args]
    return None, []


def resolve_tools(
    root: Path,
    windows: bool = WINDOWS,
    home: Path | None = None,
    which=shutil.which,
) -> Tools:
    home = home or Path.home()
    venv_py = root / ".datacore" / "venv" / ("Scripts/python.exe" if windows else "bin/python")
    ext = ".cmd" if windows else ""
    plur_shim = home / ".plur" / "bin" / f"plur-mcp{ext}"

    dc_cmd = which("datacore-mcp")
    dc_args: list[str] = []
    if not dc_cmd:
        dc_cmd, dc_args = _datacore_mcp_from_root_mcp_json(root)
    if not dc_cmd:
        local_dist = root / "2-datacore" / "2-projects" / "datacore-mcp" / "dist" / "index.js"
        node = which("node")
        if local_dist.exists() and node:
            dc_cmd, dc_args = node, [str(local_dist)]

    return Tools(
        datacore_mcp=dc_cmd,
        datacore_mcp_args=dc_args,
        plur_mcp=which("plur-mcp") or (str(plur_shim) if plur_shim.exists() else None),
        python=str(venv_py) if venv_py.exists() else sys.executable,
    )


def hook_command(executable: str, *args: str, windows: bool = WINDOWS) -> str:
    parts = [str(executable), *map(str, args)]
    if windows:
        return " ".join(f'"{p}"' if (" " in p or "\t" in p) else p for p in parts)
    return shlex.join(parts)


def _read_json_obj(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise InstallError(
            f"{path} is not valid JSON ({exc}); fix or move it, nothing was changed"
        ) from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} is not a JSON object; nothing was changed")
    return data


def _global_has_server(gemini_dir: Path, server_name: str) -> bool:
    mcp_path = gemini_dir / "mcp_config.json"
    if not mcp_path.exists():
        return False
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and server_name in (data.get("mcpServers") or {})


def build_plugin_manifest() -> dict:
    return {
        "name": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "description": (
            "Datacore workspace integration: @datacore-one/mcp, safety hooks, "
            "compact orientation rule, and Datacore skills/slash commands."
        ),
    }


def build_mcp_config(
    root: Path,
    tools: Tools,
    include_plur: bool = False,
) -> dict:
    if not tools.datacore_mcp:
        raise InstallError(
            "datacore-mcp not found on PATH (and no datacore server in <root>/.mcp.json); "
            "install it: npm install -g @datacore-one/mcp"
        )
    env = {"DATACORE_PATH": str(root)}
    if "venv" in tools.python:
        env["DATACORE_PYTHON"] = tools.python
    dc_entry: dict = {"command": tools.datacore_mcp}
    if tools.datacore_mcp_args:
        dc_entry["args"] = list(tools.datacore_mcp_args)
    dc_entry["env"] = env

    servers: dict[str, dict] = {"datacore": dc_entry}
    if include_plur and tools.plur_mcp:
        servers["plur"] = {"command": tools.plur_mcp, "args": []}
    return {"mcpServers": servers}


def build_hooks_config(root: Path, tools: Tools, windows: bool = WINDOWS) -> dict:
    sep = "\\" if windows else "/"
    installed_hook = root / ".datacore" / "adapters" / "antigravity" / "hook.py"
    if not windows and not installed_hook.exists() and (HERE / "hook.py").exists():
        hook_path = str(HERE / "hook.py")
    else:
        hook_path = sep.join([str(root), ".datacore", "adapters", "antigravity", "hook.py"])
    bridge = hook_command(tools.python, hook_path, windows=windows)
    return {
        "datacore-guards": {
            "PreToolUse": [
                {
                    "matcher": PRE_TOOL_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": bridge,
                            "timeout": 25,
                        }
                    ],
                }
            ]
        }
    }


def build_orientation_rule(root: Path) -> str:
    """Compact always-on Datacore orientation rule strictly under Antigravity's 24 KB cap."""
    text = f"""---
description: Datacore workspace orientation, MCP usage, safety guards, and slash command conventions.
---

# Datacore Workspace Orientation (Antigravity)

You are operating in a **Datacore** installation rooted at `{root}`.

## Workspace & Focus Mode
- Spaces live under `{root}/0-personal/` and `{root}/<N>-<space>/` (each with `org/`, `journal/`, `1-tracks/`, `2-projects/`).
- When launched inside a nested project repository (`<space>/2-projects/<repo>/`), treat this as **focus mode** for that space: scope journals and org entries to that space plus `0-personal`.
- Use `python3 {root}/.datacore/lib/focus_mode.py detect` to resolve active space, project, and paths deterministically.

## Tools & Commands
- Prefer **`datacore_*` MCP tools** (provided by the `datacore` MCP server) for Datacore status, capture, task, journal, and knowledge operations before shelling out to scripts.
- Datacore commands (`/wrap-up`, `/today`, `/tomorrow`, `/sync`, `/continue`, etc.) and runbooks (`decision-board`, `github-triage`, etc.) are exposed as skills by this plugin. Read the corresponding `SKILL.md` before executing a command.
- `wrap_up_mechanics.py` and `session_archive.py` automatically pick up `ANTIGRAVITY_CONVERSATION_ID` and `ANTIGRAVITY_APP_DATA_DIR` from the environment (so `/wrap-up` archives transcripts and computes token/turn `meta` natively without setting `DATACORE_SESSION_ID` by hand).

## Non-Negotiable Conventions
- **Org files:** Never edit `next_actions.org` directly (it is ledger-generated). Write new or retroactive tasks to the space's `org/inbox.org` with `:TARGET_FILE:`, `:TARGET_SPACE:`, and `:TARGET_SECTION:` properties. Org tags use underscores only (`:wrap_up:`), never hyphens.
- **Dates:** Never type a day-of-week from memory. Verify with `date`, Python `datetime`, or `{root}/.datacore/lib/date_utils.py`.
- **Journals:** Journals are append-only. Never delete or overwrite existing section headings. Never commit or push journals manually with `git`; use `wrap_up_mechanics.py finalize`.
- **Confidentiality:** Never put customer or client names in public repos, issues, PRs, journals, or social drafts.
- **Full reference:** For deep Datacore system details, read `{root}/CLAUDE.md` or `{root}/.datacore/CATALOG.md` on demand rather than keeping everything in context.
"""
    encoded = text.encode("utf-8")
    if len(encoded) > RULE_BYTE_CAP:
        raise InstallError(f"Generated AGENTS.md exceeds Antigravity's {RULE_BYTE_CAP}-byte rule cap")
    return text


_FM_NAME_RE = re.compile(r"^name:\s*['\"]?([a-z0-9][a-z0-9_-]*)['\"]?\s*$", re.MULTILINE)
_FM_DESC_RE = re.compile(r"^description:\s*(.+?)\s*$", re.MULTILINE)


def _command_frontmatter(path: Path) -> tuple[str, str] | None:
    """Return `(name, description)` if `path` has valid YAML frontmatter."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end == -1:
        return None
    fm = text[4:end]
    m_name = _FM_NAME_RE.search(fm)
    m_desc = _FM_DESC_RE.search(fm)
    if not m_name or not m_desc:
        return None
    return m_name.group(1), m_desc.group(1).strip()


def _command_skill_name(path: Path) -> str | None:
    fm = _command_frontmatter(path)
    return fm[0] if fm else None


def _build_oversize_skill_wrapper(name: str, description: str, target_md: Path) -> str:
    """Progressive-disclosure wrapper for Datacore commands >24 KB (Antigravity's skill body cap)."""
    desc = description
    if not (desc.startswith(('"', "'")) and desc.endswith(('"', "'"))):
        desc = json.dumps(desc)
    return (
        f"---\n"
        f"name: {name}\n"
        f"description: {desc}\n"
        f"---\n\n"
        f"# Datacore Command: `/{name}`\n\n"
        f"The full specification for `/{name}` exceeds Antigravity's 24 KB inline skill body cap "
        f"and is linked intact in [references/{name}.md](references/{name}.md) "
        f"(canonical source: `{target_md}`).\n\n"
        f"## Instructions\n\n"
        f"1. Read the complete procedure in `{target_md}` (or `references/{name}.md` relative to this skill) "
        f"in full before executing any step — do not rely on a truncated excerpt.\n"
        f"2. Execute every step in order following the non-Claude / Antigravity harness rules in the spec.\n"
    )


def discover_skill_links(root: Path) -> tuple[dict[str, Path], dict[str, tuple[Path, str]]]:
    """Return `(dir_skills, cmd_skills)`:
    - `dir_skills`: `{skill_name: <skill_dir>}` from `<root>/.datacore/skills/*`
    - `cmd_skills`: `{skill_name: (<command.md>, description)}` from `<root>/.datacore/commands/*.md`
      for commands not already present in `dir_skills` (zero duplicates before/after #462).
    """
    dir_skills: dict[str, Path] = {}
    skills_root = root / ".datacore" / "skills"
    if skills_root.is_dir():
        for entry in sorted(skills_root.iterdir()):
            try:
                if entry.is_dir() and (entry / "SKILL.md").is_file():
                    dir_skills[entry.name] = entry.resolve()
            except OSError:
                continue

    cmd_skills: dict[str, tuple[Path, str]] = {}
    commands_root = root / ".datacore" / "commands"
    if commands_root.is_dir():
        for md in sorted(commands_root.glob("*.md")):
            fm = _command_frontmatter(md)
            if fm and fm[0] not in dir_skills and fm[0] not in cmd_skills:
                cmd_skills[fm[0]] = (md.resolve(), fm[1])

    return dir_skills, cmd_skills


def sync_skills(plugin_dir: Path, root: Path, dry_run: bool = False) -> list[str]:
    """Populate `<plugin_dir>/skills/` with symlinks (or <24 KB wrappers + references/) and prune stale ones."""
    dir_skills, cmd_skills = discover_skill_links(root)
    skills_dir = plugin_dir / "skills"
    wanted = set(dir_skills) | set(cmd_skills)

    if not dry_run:
        skills_dir.mkdir(parents=True, exist_ok=True)
        for existing in list(skills_dir.iterdir()):
            if existing.name not in wanted:
                if existing.is_symlink() or existing.is_file():
                    existing.unlink()
                elif existing.is_dir():
                    shutil.rmtree(existing)

        for name, target_dir in dir_skills.items():
            link = skills_dir / name
            if link.is_symlink():
                if link.resolve() != target_dir:
                    link.unlink()
                    link.symlink_to(target_dir)
            elif link.exists():
                shutil.rmtree(link) if link.is_dir() else link.unlink()
                link.symlink_to(target_dir)
            else:
                link.symlink_to(target_dir)

        for name, (target_md, description) in cmd_skills.items():
            folder = skills_dir / name
            if folder.is_symlink():
                folder.unlink()
            folder.mkdir(parents=True, exist_ok=True)
            skill_md = folder / "SKILL.md"
            refs_dir = folder / "references"
            oversize = target_md.stat().st_size > SKILL_BYTE_CAP

            if oversize:
                # Replace any direct symlink with a compact wrapper + references/<name>.md symlink
                # so Antigravity loads the trigger cleanly and reads the full spec on demand.
                if skill_md.is_symlink():
                    skill_md.unlink()
                skill_md.write_text(
                    _build_oversize_skill_wrapper(name, description, target_md),
                    encoding="utf-8",
                )
                refs_dir.mkdir(exist_ok=True)
                ref_link = refs_dir / f"{name}.md"
                if ref_link.is_symlink():
                    if ref_link.resolve() != target_md:
                        ref_link.unlink()
                        ref_link.symlink_to(target_md)
                elif ref_link.exists():
                    ref_link.unlink()
                    ref_link.symlink_to(target_md)
                else:
                    ref_link.symlink_to(target_md)
            else:
                if refs_dir.exists():
                    shutil.rmtree(refs_dir)
                if skill_md.is_symlink():
                    if skill_md.resolve() != target_md:
                        skill_md.unlink()
                        skill_md.symlink_to(target_md)
                elif skill_md.exists():
                    skill_md.unlink()
                    skill_md.symlink_to(target_md)
                else:
                    skill_md.symlink_to(target_md)

    return sorted(wanted)


def plugin_link_path(gemini_dir: Path) -> Path:
    """Global Antigravity plugin discovery slot: `<gemini_dir>/plugins/datacore`."""
    return gemini_dir / "plugins" / PLUGIN_NAME


def _link_plugin(link: Path, target: Path, dry_run: bool = False) -> None:
    if link.exists() and not link.is_symlink():
        raise InstallError(
            f"{link} already exists and is not a symlink; move or remove it, nothing was changed"
        )
    if dry_run:
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        if link.resolve() == target.resolve():
            return
        link.unlink()
    link.symlink_to(target)


def install(
    root: Path,
    tools: Tools,
    gemini_dir: Path | None = None,
    plugin_dir: Path | None = None,
    dry_run: bool = False,
    with_plur: bool | None = None,
) -> dict:
    gemini_dir = (gemini_dir or default_gemini_dir()).resolve()
    plugin_dir = (plugin_dir or default_plugin_dir(root)).resolve()
    link_path = plugin_link_path(gemini_dir)

    if with_plur is None:
        include_plur = bool(tools.plur_mcp) and not _global_has_server(gemini_dir, "plur")
    else:
        include_plur = bool(with_plur and tools.plur_mcp)

    manifest = build_plugin_manifest()
    mcp_cfg = build_mcp_config(root, tools, include_plur=include_plur)
    hooks_cfg = build_hooks_config(root, tools)
    rule_text = build_orientation_rule(root)
    skills = sync_skills(plugin_dir, root, dry_run=dry_run)

    # Validate global link slot before writing anything.
    _link_plugin(link_path, plugin_dir, dry_run=True)

    planned_json = {
        plugin_dir / "plugin.json": manifest,
        plugin_dir / "mcp_config.json": mcp_cfg,
        plugin_dir / "hooks.json": hooks_cfg,
    }
    rule_path = plugin_dir / "rules" / "AGENTS.md"

    if not dry_run:
        (plugin_dir / "rules").mkdir(parents=True, exist_ok=True)
        for path, data in planned_json.items():
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        rule_path.write_text(rule_text, encoding="utf-8")
        _link_plugin(link_path, plugin_dir, dry_run=False)

    return {
        "plugin_dir": plugin_dir,
        "plugin_link": link_path,
        "files": planned_json,
        "rule_path": rule_path,
        "rule_bytes": len(rule_text.encode("utf-8")),
        "skills": skills,
        "include_plur": include_plur,
    }


# --- doctor ------------------------------------------------------------------


def _tools_list(command: str, env: dict, cwd: Path, args=None, timeout: float = 30) -> list[str]:
    """Live MCP handshake; return the tool names the server advertises."""
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "antigravity-doctor", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    try:
        p = subprocess.Popen(
            [command, *(args or [])],
            cwd=cwd,
            env={**os.environ, **env},
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return []
    lines: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        assert p.stdout is not None
        for line in p.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.monotonic() + timeout

    def send(msg: dict) -> None:
        assert p.stdin is not None
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    try:
        send(msgs[0])
        initialized = False
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.001, deadline - time.monotonic()))
            except queue.Empty:
                return []
            if line is None:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 1 and "result" in msg and not initialized:
                initialized = True
                send(msgs[1])
                send(msgs[2])
            if msg.get("id") == 2 and "result" in msg:
                return [t["name"] for t in msg["result"]["tools"]]
        return []
    except (BrokenPipeError, OSError):
        return []
    finally:
        p.kill()
        p.wait(timeout=5)


def doctor(
    root: Path,
    gemini_dir: Path | None = None,
    plugin_dir: Path | None = None,
) -> int:
    gemini_dir = (gemini_dir or default_gemini_dir()).resolve()
    plugin_dir = (plugin_dir or default_plugin_dir(root)).resolve()
    results: list[tuple[str, str, str]] = []

    try:
        manifest = _read_json_obj(plugin_dir / "plugin.json")
        mcp = _read_json_obj(plugin_dir / "mcp_config.json")
        hooks = _read_json_obj(plugin_dir / "hooks.json")
    except InstallError as exc:
        print(f"FAIL config  {exc}")
        return 1

    link_path = plugin_link_path(gemini_dir)
    linked_ok = link_path.is_symlink() and link_path.resolve() == plugin_dir
    manifest_ok = manifest.get("name") == PLUGIN_NAME and bool(manifest.get("version"))
    results.append(
        (
            "ok" if (linked_ok and manifest_ok) else "FAIL",
            "plugin",
            f"linked {link_path} -> {plugin_dir}"
            if (linked_ok and manifest_ok)
            else "not linked or plugin.json missing; run install.py",
        )
    )

    agy_bin = shutil.which("agy")
    if agy_bin:
        val = subprocess.run(
            [agy_bin, "plugin", "validate", "--strict", str(plugin_dir)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        results.append(
            (
                "ok" if val.returncode == 0 else "FAIL",
                "agy validate",
                "strict validation passed"
                if val.returncode == 0
                else (val.stdout or val.stderr).strip().splitlines()[-1][:140],
            )
        )
        lst = subprocess.run(
            [agy_bin, "plugin", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        try:
            listed = json.loads(lst.stdout or "[]")
        except ValueError:
            listed = []
        dc_listed = next((p for p in listed if isinstance(p, dict) and p.get("name") == PLUGIN_NAME), None)
        results.append(
            (
                "ok" if (dc_listed and dc_listed.get("enabled")) else "FAIL",
                "agy list",
                f"enabled (mcp={dc_listed.get('mcpServers')}, hooks={dc_listed.get('hooks')})"
                if (dc_listed and dc_listed.get("enabled"))
                else "datacore plugin not listed/enabled by `agy plugin list`",
            )
        )
    else:
        results.append(("n-a", "agy cli", "`agy` not found on PATH"))

    dc = (mcp.get("mcpServers") or {}).get("datacore")
    if not dc:
        results.append(("FAIL", "mcp:datacore", "not registered in plugin mcp_config.json"))
    else:
        names = _tools_list(dc["command"], dc.get("env", {}), root, dc.get("args"))
        results.append(
            (
                "ok" if names else "FAIL",
                "mcp:datacore",
                f"{len(names)} tools" if names else "no tools/list response",
            )
        )

    rule_path = plugin_dir / "rules" / "AGENTS.md"
    if rule_path.exists():
        nbytes = len(rule_path.read_bytes())
        results.append(
            (
                "ok" if nbytes <= RULE_BYTE_CAP else "FAIL",
                "rules",
                f"AGENTS.md ({nbytes:,} / {RULE_BYTE_CAP:,} bytes)",
            )
        )
    else:
        results.append(("FAIL", "rules", f"missing {rule_path}"))

    skills_dir = plugin_dir / "skills"
    skill_names = sorted(
        p.name for p in skills_dir.iterdir()
        if (p / "SKILL.md").is_file()
    ) if skills_dir.is_dir() else []
    has_wrapup = "wrap-up" in skill_names
    results.append(
        (
            "ok" if (skill_names and has_wrapup) else "FAIL",
            "skills",
            f"{len(skill_names)} skills/commands linked (wrap-up {'present' if has_wrapup else 'MISSING'})",
        )
    )

    pre_groups = (hooks.get("datacore-guards") or {}).get("PreToolUse") or []
    hook_cmds = [
        h.get("command", "")
        for g in pre_groups
        if isinstance(g, dict)
        for h in (g.get("hooks") or [])
        if isinstance(h, dict) and BRIDGE_MARK in str(h.get("command", "")).replace("\\", "/")
    ]
    results.append(
        (
            "ok" if hook_cmds else "FAIL",
            "guard hooks",
            f"{len(hook_cmds)} PreToolUse bridge entry" if hook_cmds else "bridge missing in hooks.json",
        )
    )
    if hook_cmds:
        argv = shlex.split(hook_cmds[0], posix=not WINDOWS)
        benign = subprocess.run(
            argv,
            input=json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "true"}},
                }
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        bad_org = subprocess.run(
            argv,
            input=json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {
                            "Path": "/tmp/inbox.org",
                            "Replacement": "* TODO test\nSCHEDULED: <2026-09-24 Mon>\n",
                        },
                    },
                }
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        benign_ok = benign.returncode == 0 and not benign.stdout.strip()
        try:
            deny_out = json.loads(bad_org.stdout.strip() or "{}")
        except ValueError:
            deny_out = {}
        deny_ok = bad_org.returncode == 0 and deny_out.get("decision") == "deny"
        results.append(
            (
                "ok" if (benign_ok and deny_ok) else "FAIL",
                "guard bridge",
                "benign passes silently; bad org weekday denied"
                if (benign_ok and deny_ok)
                else f"benign_ok={benign_ok} deny_ok={deny_ok}",
            )
        )

    for state, check, detail in results:
        print(f"{state:<5} {check:<13} {detail}")
    return 0 if all(s != "FAIL" for s, _, _ in results) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", nargs="?", default="install", choices=["install", "doctor"])
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--gemini-dir", type=Path, default=None)
    ap.add_argument("--plugin-dir", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true")
    plur_group = ap.add_mutually_exclusive_group()
    plur_group.add_argument("--with-plur", dest="with_plur", action="store_true", default=None)
    plur_group.add_argument("--no-plur", dest="with_plur", action="store_false")
    args = ap.parse_args()

    root = (args.root or default_root()).resolve()
    if args.command == "doctor":
        return doctor(root, gemini_dir=args.gemini_dir, plugin_dir=args.plugin_dir)

    try:
        res = install(
            root,
            resolve_tools(root),
            gemini_dir=args.gemini_dir,
            plugin_dir=args.plugin_dir,
            dry_run=args.dry_run,
            with_plur=args.with_plur,
        )
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    verb = "would write" if args.dry_run else "wrote"
    for path, data in res["files"].items():
        print(f"{verb} {path}")
        if args.dry_run:
            print(json.dumps(data, indent=2))
    print(f"{verb} {res['rule_path']} ({res['rule_bytes']:,} bytes)")
    print(f"{'would link' if args.dry_run else 'linked'} {res['plugin_link']} -> {res['plugin_dir']}")
    print(f"{'would link' if args.dry_run else 'linked'} {len(res['skills'])} skills/commands")
    print(
        "next: reload skills (`/skills reload`) or start a new `agy` session, "
        "then run: python3 .datacore/adapters/antigravity/install.py doctor"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
