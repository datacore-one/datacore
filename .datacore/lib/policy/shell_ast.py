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
    "sudo": frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U"}), "env": frozenset({"-u", "-C", "-S"}),
    "timeout": frozenset({"-k", "-s"}), "exec": frozenset({"-a"}), "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-E"}),
    "command": frozenset(), "nohup": frozenset(), "time": frozenset(),
}
NET_ARG_FLAGS = frozenset("-p -i -l -F -o -J -L -R -D -c -b -w -H -d -X -u -m -A -e".split())
_HOST_USER_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?(?:\[([A-Za-z0-9:]+)\]|([A-Za-z0-9.-]+))(?::.*)?$")
_SCP_REMOTE_RE = re.compile(r"^(?:\[[^\]]+\]|[^/:\s.][^/:\s]*\.[^/:\s]+):")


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
    return ("" if ch == quote else quote) if quote else (ch if ch in ("'", '"') else "")


def _scan_parens(raw: str, start: int) -> tuple[str, int]:
    depth, i, quote = 1, start, ""
    while i < len(raw) and depth > 0:
        ch = raw[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        prev_q, quote = quote, _advance_quote(ch, quote)
        if not prev_q and not quote:
            depth += 1 if ch == "(" else -1 if ch == ")" else 0
        i += 1
    if depth != 0:
        raise ShellParseError("unterminated subshell")
    return raw[start : i - 1], i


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
            end = raw.find("`", i + 1)
            if end == -1:
                raise ShellParseError("unterminated backtick")
            out.append(raw[i + 1 : end])
            i = end + 1
            continue
        quote, i = _advance_quote(ch, quote), i + 1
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


def _split_flag_val(tokens: list[str], i: int) -> tuple[str, int] | None:
    tok = tokens[i]
    if tok.startswith("--split-string="):
        return tok.split("=", 1)[1], i + 1
    if tok == "--split-string" and i + 1 < len(tokens):
        return tokens[i + 1], i + 2
    if not tok.startswith("--") and "S" in tok[1:]:
        tail = tok.split("S", 1)[1]
        return (tail, i + 1) if tail else ((tokens[i + 1], i + 2) if i + 1 < len(tokens) else None)
    return None


def _env_split_string(tokens: list[str], idx: int) -> tuple[str, int] | None:
    i = idx + 1
    while i < len(tokens) and tokens[i].startswith("-"):
        found = _split_flag_val(tokens, i)
        if found is not None:
            return found
        i += 2 if (tokens[i] in WRAPPER_ARG_FLAGS["env"] and i + 1 < len(tokens)) else 1
    return None


def _unwrap_wrappers(tokens: list[str], idx: int) -> tuple[int, list[ShellCommand] | None]:
    while idx < len(tokens) and (tokens[idx] in SHELL_KEYWORDS or tokens[idx].rsplit("/", 1)[-1] in WRAPPER_ARG_FLAGS):
        if tokens[idx] in SHELL_KEYWORDS:
            idx += 1
            continue
        if tokens[idx].rsplit("/", 1)[-1] == "env":
            found = _env_split_string(tokens, idx)
            if found is not None:
                split_cmd, nxt = found
                tail = " " + " ".join(shlex.quote(t) for t in tokens[nxt:]) if nxt < len(tokens) else ""
                return idx, extract_commands(split_cmd + tail)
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
    out, seg = [], []
    for tok in _split_tokens(command) + [";"]:
        if tok in SEPARATORS:
            out.extend(c for cmd in _unwrap_segment(seg) for c in (cmd, *_expand_nested(cmd)))
            seg = []
        else:
            seg.append(tok)
    return out + [c for inner in _extract_subshells(command) for c in extract_commands(inner)]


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
    if (direct := _ip_or_url_host(val)):
        return direct
    m = _HOST_USER_RE.match(val)
    return m.group(m.lastindex).lower() if (m and (allow_bare or bool(set(val) & set(".@:")))) else None


def _git_remote_host(raw: str) -> str | None:
    ok = bool(raw) and not raw.startswith("-") and ("://" in raw or "@" in raw or bool(_SCP_REMOTE_RE.match(raw)))
    return _host_from_token(raw, False) if ok else None


def _hosts_from_git_config(pair: str) -> set[str]:
    key, _, val = pair.partition("=")
    k_low = key.lower()
    if k_low == "core.sshcommand" and val.strip():
        return extract_network_targets(extract_commands(val))
    cands = [val] + ([key[4 : key.rfind(".")]] if k_low.startswith("url.") and k_low.endswith((".insteadof", ".pushinsteadof")) else [])
    return {h for c in cands if (h := _git_remote_host(c))}


def _git_cfg_pair(args: tuple[str, ...], i: int) -> str:
    tok = args[i]
    if tok == "-c" and i + 1 < len(args):
        return args[i + 1]
    return tok[2:] if (tok.startswith("-c") and len(tok) > 2) else (tok.split("=", 1)[1] if tok.startswith("--config=") else "")


def _git_config_hosts(args: tuple[str, ...]) -> tuple[set[str], int]:
    hosts, i = set(), 0
    while i < len(args) and args[i].startswith("-"):
        if (pair := _git_cfg_pair(args, i)):
            hosts |= _hosts_from_git_config(pair)
        i += 2 if (args[i] in _GIT_ARG_FLAGS and i + 1 < len(args)) else 1
    return hosts, i


def _git_post_step(rest: tuple[str, ...], j: int, hosts: set[str]) -> int:
    tok = rest[j]
    if (pair := _git_cfg_pair(rest, j)):
        hosts |= _hosts_from_git_config(pair)
        return j + (2 if tok == "-c" else 1)
    step = 2 if (tok == "--repo" and j + 1 < len(rest)) else 1
    raw = rest[j + 1] if step == 2 else (tok.split("=", 1)[1] if tok.startswith("--repo=") else tok)
    hosts |= {h} if (h := _git_remote_host(raw)) else set()
    return j + step


def _extract_git_hosts(args: tuple[str, ...]) -> set[str]:
    hosts, idx = _git_config_hosts(args)
    if idx < len(args) and args[idx] in GIT_NETWORK_SUBS:
        rest, j = args[idx + 1 :], 0
        while j < len(rest):
            j = _git_post_step(rest, j, hosts)
    return hosts


_SSH_OPT_RE = re.compile(r"^(hostname|proxyjump|proxycommand)\s*(?:=|\s+)\s*(.+)$", re.I)


def _ssh_opt_hosts(flag: str, val: str) -> set[str]:
    if flag == "-e":
        return extract_network_targets(extract_commands(val))
    if flag == "-o":
        m = _SSH_OPT_RE.match(val.strip())
        val = m.group(2).strip().strip("\"'") if m else ""
        if m and m.group(1).lower() == "proxycommand":
            return extract_network_targets(extract_commands(val))
    return {h for p in val.split(",") if (h := _host_from_token(p.strip().strip("\"'"), True))} if flag in ("-o", "-J") else set()


def _ssh_flag(arg: str) -> tuple[str, str]:
    if not arg.startswith("-") or arg.startswith("--"):
        return "", ""
    return next((("-" + ch, arg[k + 1 :]) for k, ch in enumerate(arg[1:], 1) if ch in "oJe"), ("", ""))


def _hosts_for_net_cmd(cmd: ShellCommand) -> set[str]:
    hosts, bare_ok, pending, is_ssh = set(), cmd.executable in HOST_FIRST_BINS, "", cmd.executable in ("ssh", "scp", "sftp", "rsync")
    for arg in cmd.args:
        if pending:
            hosts |= _ssh_opt_hosts(pending, arg) if is_ssh else set()
            pending = ""
        elif is_ssh and (sf := _ssh_flag(arg))[0]:
            hosts |= _ssh_opt_hosts(sf[0], sf[1]) if sf[1] else set()
            pending = "" if sf[1] else sf[0]
        elif arg in NET_ARG_FLAGS:
            pending = arg
        elif (host := _host_from_token(arg, bare_ok)):
            hosts.add(host)
            bare_ok = False
    return hosts


def extract_network_targets(commands: list[ShellCommand]) -> set[str]:
    return set().union(*(
        _extract_git_hosts(c.args) if c.executable == "git" else _hosts_for_net_cmd(c)
        for c in commands if c.executable == "git" or c.executable in NETWORK_BINS
    ))
