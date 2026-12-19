"""Pure POSIX shell command & network-target extractor (no I/O)."""
from __future__ import annotations

import ipaddress
import re
import shlex
from dataclasses import dataclass
from urllib.parse import urlparse

SEPARATORS = frozenset({";", "&&", "||", "|", "|&", "&", "\n", "(", ")", "{", "}"})
SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "fi", "do", "done", "while", "until", "case", "esac", "!"})
NETWORK_BINS = frozenset({"ssh", "scp", "sftp", "rsync", "curl", "wget", "nc", "ncat", "psql", "mysql", "telnet", "ping"})
GIT_NETWORK_SUBS = frozenset({"push", "fetch", "pull", "clone", "ls-remote", "remote", "submodule"})
_GIT_ARG_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
HOST_FIRST_BINS = frozenset({"ssh", "scp", "sftp", "rsync", "nc", "ncat", "telnet", "ping"})
SHELL_BINS = frozenset({"sh", "bash", "zsh", "dash"})
WRAPPER_ARG_FLAGS = {
    "sudo": frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U"}),
    "env": frozenset({"-u", "-C", "-S"}), "timeout": frozenset({"-k", "-s"}),
    "exec": frozenset({"-a"}), "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-E"}),
    "command": frozenset(), "nohup": frozenset(), "time": frozenset(),
}
NET_ARG_FLAGS = frozenset(
    {"-p", "-i", "-l", "-F", "-o", "-J", "-L", "-R", "-D", "-c", "-b", "-w", "-H", "-d", "-X", "-u", "-m", "-A", "-e"}
)
_HOST_USER_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?\[?([A-Za-z0-9.:-]+)\]?(?::.*)?$")


class ShellParseError(ValueError):
    """Raised on malformed shell quoting so callers fail closed."""


@dataclass(frozen=True)
class ShellCommand:
    executable: str
    args: tuple[str, ...]


def _split_tokens(raw: str) -> list[str]:
    lexer = shlex.shlex(raw, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace, lexer.commenters, lexer.whitespace_split = " \t\r", "", True
    try:
        return list(lexer)
    except ValueError as exc:
        raise ShellParseError(f"malformed shell command: {exc}") from exc


def _advance_quote(ch: str, quote: str) -> str:
    if quote:
        return "" if ch == quote else quote
    return ch if ch in ("'", '"') else ""


def _scan_parens(raw: str, start: int) -> tuple[str, int]:
    depth, i, quote = 1, start, ""
    while i < len(raw) and depth > 0:
        ch = raw[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        prev_q, quote = quote, _advance_quote(ch, quote)
        if not prev_q and not quote:
            depth += (1 if ch == "(" else -1 if ch == ")" else 0)
        i += 1
    if depth != 0:
        raise ShellParseError("unterminated subshell")
    return raw[start : i - 1], i


def _scan_backtick(raw: str, start: int) -> tuple[str, int]:
    end = raw.find("`", start)
    if end == -1:
        raise ShellParseError("unterminated backtick")
    return raw[start:end], end + 1


def _extract_subshells(raw: str) -> list[str]:
    out, i, quote = [], 0, ""
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote != "'" and raw[i : i + 2] in ("$(", "<(", ">("):
            inner, i = _scan_parens(raw, i + 2)
            out.append(inner)
            continue
        if quote != "'" and ch == "`":
            inner, i = _scan_backtick(raw, i + 1)
            out.append(inner)
            continue
        quote = _advance_quote(ch, quote)
        i += 1
    return out


def _skip_wrapper(tokens: list[str], idx: int) -> int:
    exe = tokens[idx].rsplit("/", 1)[-1]
    arg_flags, n = WRAPPER_ARG_FLAGS[exe], len(tokens)
    idx += 1
    while idx < n and tokens[idx].startswith("-"):
        idx += 2 if (tokens[idx] in arg_flags and idx + 1 < n) else 1
    if exe == "timeout" and idx < n:
        idx += 1
    while exe == "env" and idx < n and "=" in tokens[idx]:
        idx += 1
    return idx


def _env_split_string(tokens: list[str], idx: int) -> str | None:
    i = idx + 1
    while i < len(tokens) and tokens[i].startswith("-"):
        tok = tokens[i]
        if tok in ("-S", "--split-string") and i + 1 < len(tokens):
            return tokens[i + 1]
        if tok.startswith("--split-string="):
            return tok.split("=", 1)[1]
        if tok.startswith("-S") and len(tok) > 2:
            return tok[2:]
        i += 2 if (tok in WRAPPER_ARG_FLAGS["env"] and i + 1 < len(tokens)) else 1
    return None


def _unwrap_wrappers(tokens: list[str], idx: int) -> tuple[int, list[ShellCommand] | None]:
    while idx < len(tokens) and tokens[idx].rsplit("/", 1)[-1] in WRAPPER_ARG_FLAGS:
        if tokens[idx].rsplit("/", 1)[-1] == "env":
            split_cmd = _env_split_string(tokens, idx)
            if split_cmd is not None:
                return idx, extract_commands(split_cmd)
        idx = _skip_wrapper(tokens, idx)
    return idx, None


def _unwrap_segment(tokens: list[str]) -> list[ShellCommand]:
    idx = 0
    while idx < len(tokens) and (tokens[idx] in SHELL_KEYWORDS or ("=" in tokens[idx] and not tokens[idx].startswith("-"))):
        idx += 1
    idx, split_cmds = _unwrap_wrappers(tokens, idx)
    if split_cmds is not None:
        return split_cmds
    if idx >= len(tokens) or tokens[idx] in SHELL_KEYWORDS:
        return []
    return [ShellCommand(tokens[idx].rsplit("/", 1)[-1], tuple(tokens[idx + 1 :]))]


def _expand_nested(cmd: ShellCommand) -> list[ShellCommand]:
    if cmd.executable == "eval" and cmd.args:
        return extract_commands(" ".join(cmd.args))
    if cmd.executable in SHELL_BINS:
        for i, arg in enumerate(cmd.args[:-1]):
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                return extract_commands(cmd.args[i + 1])
    return []


def extract_commands(command: str) -> list[ShellCommand]:
    """Parse a shell string (pipelines, newlines, wrappers, subshells, sh -c, eval)."""
    out, seg = [], []
    for tok in _split_tokens(command) + [";"]:
        if tok in SEPARATORS:
            for cmd in _unwrap_segment(seg):
                out.append(cmd)
                out.extend(_expand_nested(cmd))
            seg = []
        else:
            seg.append(tok)
    for inner in _extract_subshells(command):
        out.extend(extract_commands(inner))
    return out


def _ip_or_url_host(val: str) -> str | None:
    if "://" in val:
        return (urlparse(val).hostname or "").lower() or None
    if "/" in val and not val.startswith("."):
        return (urlparse("http://" + val).hostname or "").lower() or None
    try:
        return str(ipaddress.ip_address(val.strip("[]"))).lower()
    except ValueError:
        return None


def _host_from_token(raw: str, allow_bare: bool) -> str | None:
    val = raw.split("=", 1)[1] if (raw.startswith("-") and "=" in raw) else raw
    if not val or val.startswith(("-", "/")):
        return None
    direct = _ip_or_url_host(val)
    if direct:
        return direct
    m = _HOST_USER_RE.match(val)
    if m and (allow_bare or any(ch in val for ch in ".@:")):
        return m.group(1).lower()
    return None


def _host_from_git_config(pair: str) -> str | None:
    _, _, val = pair.partition("=")
    if "://" in val:
        return _ip_or_url_host(val)
    if "@" in val:
        return _host_from_token(val, False)
    return None


def _git_config_hosts(args: tuple[str, ...]) -> tuple[set[str], int]:
    hosts: set[str] = set()
    i = 0
    while i < len(args) and args[i].startswith("-"):
        tok = args[i]
        if tok == "-c" and i + 1 < len(args):
            host = _host_from_git_config(args[i + 1])
            if host:
                hosts.add(host)
            i += 2
            continue
        i += 2 if (tok in _GIT_ARG_FLAGS and i + 1 < len(args)) else 1
    return hosts, i


def _extract_git_hosts(args: tuple[str, ...]) -> set[str]:
    hosts, idx = _git_config_hosts(args)
    if idx >= len(args) or args[idx] not in GIT_NETWORK_SUBS:
        return hosts
    for tok in args[idx + 1 :]:
        if not tok.startswith("-") and ("://" in tok or "@" in tok):
            host = _host_from_token(tok, False)
            if host:
                hosts.add(host)
    return hosts


def _hosts_for_net_cmd(cmd: ShellCommand) -> set[str]:
    hosts, bare_ok, skip_next = set(), cmd.executable in HOST_FIRST_BINS, False
    for arg in cmd.args:
        if skip_next or arg in NET_ARG_FLAGS:
            skip_next = (not skip_next) and (arg in NET_ARG_FLAGS)
            continue
        host = _host_from_token(arg, bare_ok)
        if host:
            hosts.add(host)
            bare_ok = False
    return hosts


def extract_network_targets(commands: list[ShellCommand]) -> set[str]:
    """Return hostnames/IPs targeted by actual network executables (never prose)."""
    hosts: set[str] = set()
    for cmd in commands:
        if cmd.executable == "git":
            hosts |= _extract_git_hosts(cmd.args)
        elif cmd.executable in NETWORK_BINS:
            hosts |= _hosts_for_net_cmd(cmd)
    return hosts
