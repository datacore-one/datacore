"""Policy configuration, constants, and network-reachability checks."""

from __future__ import annotations

import json
import re
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "restricted_hosts.json"
PRIVATE_CONFIG = Path.home() / ".datacore" / "private" / "customer-denylist.yaml"

DEFAULTS = {
    "hosts": [],
    "networks": [],
    "note": "This host is off-limits to AI agents. A human must run this manually.",
}

REMOTE_TOOLS = (
    "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "telnet",
    "curl", "wget", "ftp", "socat", "mosh", "ping", "traceroute", "nmap",
)

GIT_NETWORK_SUBCOMMANDS = frozenset({
    "push", "pull", "fetch", "clone", "ls-remote", "remote", "submodule",
    "request-pull", "send-email", "svn", "archive",
})

URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://([^/\s'\"]+)", re.IGNORECASE)
URL_TOOLS = frozenset({"WebFetch", "web_extract"})
SCP_RE = re.compile(r"(?:^|[\s'\"])(?:[\w.-]+@)([\w.-]+):", re.IGNORECASE)

SEGMENT_RE = re.compile(r"&&|\|\||\$\(|[;\n|&()`{}]")

WRAPPERS = frozenset({
    "env", "command", "exec", "nohup", "time", "nice", "sudo", "doas",
    "builtin", "stdbuf", "timeout", "xargs", "caffeinate", "torsocks",
    "proxychains", "proxychains4", "unbuffer", "chronic", "ionice",
})
KEYWORDS = frozenset({"!", "if", "then", "else", "elif", "do", "while", "until"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

GIT_OPTS_WITH_ARG = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
    "--super-prefix", "--exec-path",
})
UNKNOWN_DIR = None
_MAX_DEPTH = 3

GIT_CONFIG_ENV = frozenset({
    "HOME", "XDG_CONFIG_HOME", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_EXEC_PATH",
})
GIT_ROUTE_ENV = frozenset({
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND", "http_proxy", "https_proxy",
    "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
})
_C_TARGET_KEY = re.compile(
    r"^(remote\..*\.(url|pushurl|proxy)|core\.(sshcommand|gitproxy)|http\.(.*\.)?proxy)$",
    re.IGNORECASE,
)
_C_REWRITE_KEY = re.compile(r"^url\.(.*)\.(insteadof|pushinsteadof)$", re.IGNORECASE)
_C_INCLUDE_KEY = re.compile(r"^include(if\..*)?\.path$", re.IGNORECASE)


class Unevaluable(Exception):
    """Evaluation failed for a command that can reach a network — fail closed."""


def _host_list(value, where: str) -> list[str]:
    """Validate a list of host/network strings, or raise Unevaluable."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Unevaluable(f"{where} must be a list of strings")
    return [v for v in value if v]


def _load_public_config(config_path: Path, config: dict) -> None:
    if not config_path.exists():
        return
    try:
        public = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise Unevaluable(f"public host list unreadable: {exc}") from exc
    if not isinstance(public, dict):
        raise Unevaluable("public host list is not a mapping")
    config.update(public)
    config["hosts"] = _host_list(config.get("hosts"), "public hosts")
    config["networks"] = _host_list(config.get("networks"), "public networks")


def _load_private_config(private_path: Path, config: dict) -> None:
    if not private_path.exists():
        return
    try:
        import yaml
        loaded = yaml.safe_load(private_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        raise Unevaluable(f"private host list unreadable: {exc}") from exc
    if not isinstance(loaded, dict):
        raise Unevaluable("private host list is not a mapping")
    private = loaded.get("restricted_hosts") or {}
    if not isinstance(private, dict):
        raise Unevaluable("private restricted_hosts is not a mapping")
    config["hosts"] = list(config["hosts"]) + _host_list(private.get("hosts"), "private hosts")
    config["networks"] = list(config["networks"]) + _host_list(private.get("networks"), "private networks")
    if isinstance(private.get("note"), str) and private["note"]:
        config["note"] = private["note"]


def load(config_path: Path | None = None, private_path: Path | None = None) -> dict:
    """Load public config unioned with the private host list (fail closed on bad shape)."""
    config = dict(DEFAULTS)
    _load_public_config(config_path if config_path is not None else CONFIG, config)
    _load_private_config(private_path if private_path is not None else PRIVATE_CONFIG, config)
    return config


def _matches(target: str, host: str) -> bool:
    """True when ``host`` appears in ``target`` as a whole domain label."""
    return re.search(
        rf"(?<![A-Za-z0-9-]){re.escape(host)}(?![A-Za-z0-9-])", target, re.IGNORECASE
    ) is not None


def _can_reach_network(command: str, _tokens=None) -> bool:
    """Generous textual check for whether a command can reach a network."""
    try:
        lowered = command.lower()
        if any(re.search(rf"\b{re.escape(tool)}\b", lowered) for tool in REMOTE_TOOLS):
            return True
        if re.search(r"\bgit\b", lowered) and any(
            re.search(rf"\b{re.escape(sub)}\b", lowered) for sub in GIT_NETWORK_SUBCOMMANDS
        ):
            return True
        return bool(URL_RE.search(command))
    except Exception:  # noqa: BLE001
        return True
