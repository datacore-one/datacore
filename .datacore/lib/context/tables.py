"""Registry table injection for composed context files (DIP-0002).

Replaces ``<!-- REGISTRY:xxx -->`` markers in root templates with
auto-generated Markdown tables read from YAML registries.
"""

from __future__ import annotations

import re
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

REGISTRY_MARKER = re.compile(r"<!-- REGISTRY:(\w+) -->")


def _truncate(text: str, max_len: int = 60) -> str:
    """Truncate text at word boundary, strip newlines."""
    text = text.replace("\n", " ").strip()
    if len(text) <= max_len:
        return text
    truncated = text[:max_len].rsplit(" ", 1)[0]
    return truncated + "..."


def _load_yaml(path: Path) -> dict | list | None:
    """Load YAML file, return None if missing or yaml unavailable."""
    if yaml is None or not path.exists():
        return None
    with open(path) as f:
        return yaml.safe_load(f)


def _parse_frontmatter(file_path: Path) -> dict:
    """Parse YAML frontmatter from a markdown file (between --- markers)."""
    if yaml is None or not file_path.exists():
        return {}
    try:
        text = file_path.read_text()
        if not text.startswith("---"):
            return {}
        end = text.index("---", 3)
        return yaml.safe_load(text[3:end].strip()) or {}
    except (ValueError, yaml.YAMLError):
        return {}


def _format_triggers(triggers: list, max_shown: int = 3) -> str:
    """Format trigger list for table display, truncating if needed."""
    if not triggers:
        return "-"
    result = ", ".join(triggers[:max_shown])
    if len(triggers) > max_shown:
        result += ", ..."
    return result


def _module_row(module_yaml: Path) -> str | None:
    data = _load_yaml(module_yaml)
    if not data:
        return None
    name = data.get("name", module_yaml.parent.name)
    version = data.get("version", "-")
    desc = _truncate(data.get("description", ""), 50)
    provides = data.get("provides", {})
    agents_count = len(provides.get("agents", []))
    commands_count = len(provides.get("commands", []))
    ctx = data.get("context")
    priority = ctx.get("priority", "-") if isinstance(ctx, dict) else "-"
    fm = _parse_frontmatter(module_yaml.parent / "CLAUDE.base.md")
    if fm.get("summary"):
        desc = _truncate(fm["summary"], 50)
    if fm.get("context"):
        priority = fm["context"]
    triggers = _format_triggers(fm.get("triggers", []))
    return f"| {name} | {version} | {desc} | {triggers} | {agents_count} | {commands_count} | {priority} |"


def _generate_modules_table(modules_dir: Path) -> str:
    """Generate installed modules table from module.yaml files."""
    if not modules_dir.exists():
        return "_No modules installed._\n"
    rows = [r for p in sorted(modules_dir.glob("*/module.yaml")) if (r := _module_row(p))]
    if not rows:
        return "_No modules installed._\n"
    header = (
        "| Module | Version | Description | Triggers | Agents | Cmds | Context |\n"
        "|--------|---------|-------------|----------|--------|------|---------|"
    )
    return header + "\n" + "\n".join(rows) + "\n"


def _agent_rows(entries: object, default_module: str | None) -> list[str]:
    if not isinstance(entries, dict):
        return []
    rows = []
    for name, info in entries.items():
        if not isinstance(info, dict) or info.get("deprecated"):
            continue
        desc = _truncate(info.get("description", ""))
        mod = default_module if default_module is not None else info.get("module", "-")
        rows.append(f"| `{name}` | {desc} | {mod} |")
    return rows


def _generate_agents_table(agents_yaml: Path) -> str:
    """Generate agents table from agents.yaml registry."""
    data = _load_yaml(agents_yaml)
    if not data:
        return "_No agents registered._\n"
    rows = _agent_rows(data.get("agents", {}), "core")
    rows.extend(_agent_rows(data.get("module_agents", {}), None))
    if not rows:
        return "_No agents registered._\n"
    header = "| Agent | Description | Module |\n|-------|-------------|--------|"
    return header + "\n" + "\n".join(rows) + "\n"


def _collect_commands(data: dict) -> dict:
    all_commands: dict = {}
    for key in ("commands", "module_commands"):
        section = data.get(key, {})
        if isinstance(section, dict):
            all_commands.update(section)
    return all_commands


def _classify_commands(all_commands: dict) -> tuple[list[str], list[str]]:
    active_rows: list[str] = []
    conversational_rows: list[str] = []
    for cmd_key, cmd in all_commands.items():
        if not isinstance(cmd, dict):
            continue
        status = cmd.get("status", "active")
        desc = _truncate(cmd.get("description", ""))
        module = cmd.get("module", "core")
        if status == "active":
            active_rows.append(f"| `/{cmd_key}` | {desc} |")
        elif status in ("demoted", "habit") and cmd.get("trigger"):
            example = cmd["trigger"].split("|")[0].strip()
            conversational_rows.append(f'| {desc[:40]} | "{example}" | {module} |')
    return active_rows, conversational_rows


def _generate_commands_table(commands_yaml: Path) -> str:
    """Generate commands table from commands.yaml registry."""
    data = _load_yaml(commands_yaml)
    if not data or "commands" not in data:
        return "_No commands registered._\n"
    active_rows, conv_rows = _classify_commands(_collect_commands(data))
    parts: list[str] = []
    if active_rows:
        hdr = "**Slash commands** (multi-phase workflows):\n\n| Command | Description |\n|---------|-------------|"
        parts.append(hdr + "\n" + "\n".join(active_rows))
    if conv_rows:
        hint = (
            "\n\n**Conversational** (just say what you need — no slash command required):\n\n"
            "| Action | Example Trigger | Module |\n|--------|-----------------|--------|"
        )
        parts.append(hint + "\n" + "\n".join(conv_rows))
    return "\n".join(parts) + "\n" if parts else "_No commands registered._\n"


def _generate_sources_table(sources_yaml: Path) -> str:
    """Generate MCP sources table from sources.yaml registry."""
    data = _load_yaml(sources_yaml)
    if not data or "sources" not in data:
        return "_No sources configured._\n"
    rows = []
    for source_key, source in data["sources"].items():
        if not isinstance(source, dict):
            continue
        stype = source.get("type", "?")
        desc = _truncate(source.get("description", ""), 40)
        api_key = source.get("api_key", "-")
        good_for = ", ".join(source.get("good_for", [])) if source.get("good_for") else "-"
        rows.append(f"| {source_key} | {stype} | {desc} | {api_key} | {good_for} |")
    if not rows:
        return "_No sources configured._\n"
    header = (
        "| Source | Type | Description | API Key Env Var | Good For |\n"
        "|--------|------|-------------|-----------------|----------|"
    )
    return header + "\n" + "\n".join(rows) + "\n"


def _generate_infrastructure_table(infra_yaml: Path) -> str:
    """Generate infrastructure table from infrastructure.yaml registry."""
    data = _load_yaml(infra_yaml)
    if not data:
        return "_No infrastructure registry found. Create `.datacore/registry/infrastructure.yaml`._\n"
    servers = data.get("servers", {})
    if not servers:
        return "_No infrastructure configured._\n"
    rows = [
        f"| {name} | {info.get('ssh_alias', '-')} | {info.get('purpose', '')[:50]} | {info.get('deploy_method', '-')} |"
        for name, info in servers.items()
        if isinstance(info, dict)
    ]
    header = "**Servers:**\n\n| Name | SSH Alias | Purpose | Deploy Method |\n|------|-----------|---------|---------------|"
    return header + "\n" + "\n".join(rows) + "\n"


def inject_registries(content: str, datacore_root: Path) -> str:
    """Replace ``<!-- REGISTRY:xxx -->`` markers with auto-generated tables."""
    if yaml is None:
        return content
    registry_dir = datacore_root / "registry"
    modules_dir = datacore_root / "modules"
    generators = {
        "modules": lambda: _generate_modules_table(modules_dir),
        "agents": lambda: _generate_agents_table(registry_dir / "agents.yaml"),
        "commands": lambda: _generate_commands_table(registry_dir / "commands.yaml"),
        "sources": lambda: _generate_sources_table(registry_dir / "sources.yaml"),
        "infrastructure": lambda: _generate_infrastructure_table(registry_dir / "infrastructure.yaml"),
    }

    def replace_marker(match: re.Match) -> str:
        generator = generators.get(match.group(1))
        return generator() if generator else match.group(0)

    return REGISTRY_MARKER.sub(replace_marker, content)
