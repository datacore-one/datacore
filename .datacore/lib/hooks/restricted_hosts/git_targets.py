"""Git remote, config, worktree, and explicit target extraction + matching."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from .policy import (
    GIT_CONFIG_ENV,
    GIT_NETWORK_SUBCOMMANDS,
    GIT_OPTS_WITH_ARG,
    GIT_ROUTE_ENV,
    REMOTE_TOOLS,
    SCP_RE,
    UNKNOWN_DIR,
    URL_RE,
    _C_INCLUDE_KEY,
    _C_REWRITE_KEY,
    _C_TARGET_KEY,
    _MAX_DEPTH,
    Unevaluable,
    _matches,
)
from .shell_eval import (
    _COPY_TOOLS,
    _MAX_DIRS,
    _expand,
    _flatten,
    _program,
    _resolve_dirs,
    set_literal_tilde,
)

_CONFIG_KEYS = (
    r"^(url\..*\.(insteadof|pushinsteadof)|core\.(sshcommand|gitproxy)"
    r"|http\.(.*\.)?proxy|remote\..*\.proxy|submodule\..*\.url)$"
)

_FLAGS = {
    "push": {
        "-u", "--set-upstream", "-f", "--force", "-q", "--quiet", "-v", "--verbose", "--all",
        "--tags", "--follow-tags", "--atomic", "-n", "--dry-run", "--porcelain", "-d",
        "--delete", "--mirror", "--prune", "--thin", "--no-thin",
        "--progress", "--force-with-lease", "--force-if-includes",
    },
    "fetch": {
        "-q", "--quiet", "-v", "--verbose", "--all", "--tags", "--no-tags", "-p", "--prune",
        "-P", "--prune-tags", "-f", "--force", "--progress", "--unshallow", "--update-shallow",
        "-n", "--dry-run", "-a", "--append", "-k", "--keep", "--recurse-submodules",
        "--no-recurse-submodules", "--atomic", "-t",
    },
    "pull": {
        "-q", "--quiet", "-v", "--verbose", "--all", "--tags", "--no-tags", "-p", "--prune",
        "-f", "--force", "--ff-only", "--ff", "--no-ff", "--rebase", "-r", "--no-rebase",
        "--no-edit", "--edit", "--autostash", "--no-autostash", "--progress", "--squash",
        "--no-squash", "--commit", "--no-commit", "--stat", "--no-stat", "-n",
        "--recurse-submodules", "--no-recurse-submodules", "--unshallow",
    },
    "ls-remote": {
        "-q", "--quiet", "-h", "--heads", "-t", "--tags", "-b", "--branches", "--refs",
        "--get-url", "--exit-code", "--symref",
    },
    "clone": {
        "-q", "--quiet", "-v", "--verbose", "-n", "--no-checkout", "--bare", "--mirror",
        "-l", "--local", "--no-local", "--no-hardlinks", "-s", "--shared", "--recursive",
        "--recurse-submodules", "--single-branch", "--no-single-branch", "--no-tags",
        "--shallow-submodules", "--sparse", "--progress", "--dissociate",
    },
}


def _git_remote_urls(directory: Path) -> list[str] | None:
    """Fetch and push URLs of the git repository at ``directory``."""
    if not directory.is_dir():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "remote", "-v"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unevaluable(f"could not resolve git remotes: {exc}") from exc
    if result.returncode != 0:
        if "not a git repository" in (result.stderr or "").lower():
            return None
        raise Unevaluable(f"git remote -v failed in {directory} (exit {result.returncode})")
    return [line.split()[1] for line in result.stdout.splitlines() if len(line.split()) > 1]


def _value_targets(value: str) -> list[str]:
    try:
        return [value] + _explicit_targets(value, _flatten(_program(value, _MAX_DEPTH - 1)))
    except Unevaluable:
        return [value]


def _config_targets(directory: Path) -> list[str]:
    """Rewrite bases, ssh commands, and proxies git would use in ``directory``."""
    where = directory if directory.is_dir() else Path("/")
    try:
        result = subprocess.run(
            ["git", "-C", str(where), "config", "--get-regexp", _CONFIG_KEYS],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unevaluable(f"could not read git config: {exc}") from exc
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        raise Unevaluable(f"git config failed in {where} (exit {result.returncode})")
    targets: list[str] = []
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        low = key.lower()
        if low.startswith("url.") and low.endswith(("insteadof", "pushinsteadof")):
            targets.append(key[4:key.rfind(".")])
        else:
            targets += _value_targets(value)
    return targets


def _remote_tool_targets(segment: list[str]) -> list[str]:
    targets: list[str] = []
    for token in segment[1:]:
        if token.startswith("-"):
            continue
        candidate = token.split("@")[-1]
        if ":" in candidate:
            candidate = candidate.split(":", 1)[0]
        elif "/" in candidate:
            continue
        if candidate and Path(candidate).name not in REMOTE_TOOLS:
            targets.append(candidate)
    return targets


def _explicit_targets(command: str, invocations: list[tuple[dict, list[str]]]) -> list[str]:
    """Hosts named directly in the command."""
    targets = [m.group(1) for m in URL_RE.finditer(command)]
    targets += [m.group(1) for m in SCP_RE.finditer(command)]
    for _, segment in invocations:
        if Path(segment[0]).name in REMOTE_TOOLS:
            targets.extend(_remote_tool_targets(segment))
    return targets


def _record_git_opt(token: str, value: str, chdirs, gitdirs, settings) -> None:
    if token == "-C":
        chdirs.append(value)
    elif token == "--git-dir":
        gitdirs.append(value)
    elif token == "-c":
        settings.append(value)
    elif token == "--config-env":
        settings.append(value.split("=", 1)[0] + "=$")


def _git_subcommand(argv: list[str]):
    """Return (subcommand, -C paths, --git-dir paths, -c settings, rest)."""
    sub, chdirs, gitdirs, settings, rest = None, [], [], [], []
    i = 1
    while i < len(argv):
        token = argv[i]
        if token in GIT_OPTS_WITH_ARG:
            _record_git_opt(token, argv[i + 1] if i + 1 < len(argv) else "", chdirs, gitdirs, settings)
            i += 2
            continue
        if token.startswith("--git-dir="):
            gitdirs.append(token.split("=", 1)[1])
        elif token.startswith("--config-env="):
            settings.append(token.split("=", 1)[1].split("=", 1)[0] + "=$")
        if token.startswith("-"):
            i += 1
            continue
        sub, rest = token, argv[i + 1:]
        break
    return sub, chdirs, gitdirs, settings, rest


def _setting_targets(key: str, value: str) -> list[str]:
    rewrite = _C_REWRITE_KEY.match(key)
    if rewrite:
        return [rewrite.group(1)]
    if _C_INCLUDE_KEY.match(key):
        raise Unevaluable("git reads more config from a file named in the command")
    if _C_TARGET_KEY.match(key):
        if "$" in value or "`" in value:
            raise Unevaluable(f"git's {key} is only known at run time")
        return _value_targets(value)
    return []


def _config_write_targets(rest: list[str]) -> list[str]:
    args = [a for a in rest if not a.startswith("-")]
    if args[:1] == ["set"]:
        args = args[1:]
    ignored = ("get", "unset", "list", "get-regexp", "rename-section", "remove-section", "edit")
    if len(args) < 2 or args[0] in ignored:
        return []
    return _setting_targets(args[0], args[1])


def _expand_repo_arg(arg: str, env: dict) -> list[str] | None:
    value = arg.split("=", 1)[1] if arg.startswith("--") else arg
    return _expand(value, env, set()) if ("$" in value or "`" in value) else [value]


def _is_option_only(arg: str) -> bool:
    return arg.startswith("-") and not arg.startswith(("--repo=", "--remote="))


def _shifts_positional(arg: str, seen: bool, flags: set[str] | None) -> bool:
    return not seen and "=" not in arg and (flags is None or arg not in flags)


def _dynamic_repo_is_fatal(arg: str, seen: bool, shifted: bool, flags: set[str] | None) -> bool:
    return flags is None or shifted or not seen or arg.startswith("--")


def _repository_args(sub: str, rest: list[str], env: dict) -> list[str]:
    flags = _FLAGS.get(sub)
    targets: list[str] = []
    shifted, seen = False, False
    for arg in rest:
        if _is_option_only(arg):
            shifted = shifted or _shifts_positional(arg, seen, flags)
            continue
        values = _expand_repo_arg(arg, env)
        if values is None:
            if _dynamic_repo_is_fatal(arg, seen, shifted, flags):
                raise Unevaluable(f"git's repository argument `{arg}` is only known at run time")
        else:
            targets += values
        seen = True
    return targets


def _local_remote_command(sub: str, rest: list[str]) -> bool:
    if sub != "remote":
        return False
    action = next((a for a in rest if not a.startswith("-")), None)
    if action in (None, "get-url", "rename", "remove", "rm", "set-branches"):
        return True
    return action == "show" and "-n" in rest


def _has_cd(items) -> bool:
    return any(
        (it[0] == "inv" and Path(it[2][0]).name in ("cd", "pushd"))
        or (it[0] == "loop" and _has_cd(it[2]))
        for it in items
    )


class _GitWalker:
    """Over-approximate all directories and remote targets a program's git commands reach."""

    def __init__(self, program: list):
        self.urls: list[str] = []
        self.stored: list[str] = []
        self.seen: dict[str, tuple] = {}
        self.network = False
        self.dynamic: str | None = None
        self.unknown: str | None = None
        self.copies = any(Path(argv[0]).name in _COPY_TOOLS for _, argv in _flatten(program))

    def reach(self, directory: Path) -> list[str]:
        base = directory
        while not base.is_dir() and base.parent != base:
            base = base.parent
        key = str(base)
        if key not in self.seen:
            self.seen[key] = (_git_remote_urls(base), _config_targets(base))
        remotes, config = self.seen[key]
        if self.copies and (remotes is None or base != directory):
            raise Unevaluable(
                f"{directory} is not a repository now but may be one when git runs: "
                "the command copies files"
            )
        return (remotes or []) + config

    def resolve(self, dirs: list, arg: str, env: dict, is_cd: bool) -> list:
        out = list(dict.fromkeys(r for d in dirs for r in _resolve_dirs(d, arg, env, set(), is_cd)))
        if len(out) > _MAX_DIRS:
            out = [UNKNOWN_DIR]
            self.unknown = self.unknown or "too many possible directories"
        if UNKNOWN_DIR in out and self.unknown is None:
            self.unknown = "a command substitution" if arg.endswith("$") else arg
        return out

    def _walk_loop(self, count: int | None, body: list, dirs: list) -> list:
        if count is None:
            if _has_cd(body):
                dirs = list(dict.fromkeys(dirs + [UNKNOWN_DIR]))
                self.unknown = self.unknown or "a loop of unknown length"
            return self.walk(body, dirs)
        for _ in range(count if _has_cd(body) else min(count, 1)):
            dirs = self.walk(body, dirs)
        return dirs

    def _step_cd(self, argv: list[str], env: dict, dirs: list) -> list:
        arg = next((t for t in argv[1:] if not t.startswith("-") or t == "-"), "~")
        dirs = list(dict.fromkeys(dirs + self.resolve(dirs, arg, env, True)))
        if len(dirs) > _MAX_DIRS:
            dirs = [UNKNOWN_DIR]
            self.unknown = self.unknown or "too many possible directories"
        return dirs

    def _step_worktree_add(self, chdirs: list[str], env: dict, dirs: list) -> None:
        source = dirs
        for c in chdirs:
            source = self.resolve(source, c, env, False)
        for d in source:
            if d is UNKNOWN_DIR:
                self.dynamic = "a worktree is added from a directory only known at run time"
                continue
            try:
                self.stored.extend(self.reach(Path(d)))
            except Unevaluable as exc:
                self.dynamic = str(exc)

    def _step_git_network(
        self, sub: str, chdirs: list[str], gitdirs: list[str], settings: list[str],
        rest: list[str], assigns: dict, env: dict, dirs: list,
    ) -> None:
        self.network = True
        for name in set(assigns) & GIT_CONFIG_ENV:
            raise Unevaluable(f"{name} is set for git, so its config is not the one read here")
        for name in set(assigns) & GIT_ROUTE_ENV:
            if "$" in assigns[name] or "`" in assigns[name]:
                raise Unevaluable(f"{name} is only known at run time")
            self.urls.extend(_value_targets(assigns[name]))
        for setting in settings:
            key, _, value = setting.partition("=")
            self.urls.extend(_setting_targets(key, value))
        self.urls.extend(_repository_args(sub, rest, env))
        self._collect_git_dir_targets(chdirs, gitdirs, assigns, env, dirs)

    def _collect_git_dir_targets(
        self, chdirs: list[str], gitdirs: list[str], assigns: dict, env: dict, dirs: list,
    ) -> None:
        here = dirs
        for c in chdirs:
            here = self.resolve(here, c, env, False)
        extra = [assigns["GIT_DIR"]] if "GIT_DIR" in assigns else []
        for g in gitdirs + extra:
            here = here + self.resolve(here, g, env, False)
        for d in here:
            if d is UNKNOWN_DIR:
                raise Unevaluable(
                    f"git runs in a directory only known at run time ({self.unknown}); "
                    "name the directories in the command, e.g. "
                    '`for r in ~/a ~/b; do git -C "$r" pull; done`'
                )
            self.urls.extend(self.reach(Path(d)))

    def _step_git(self, assigns: dict, argv: list[str], env: dict, dirs: list) -> None:
        sub, chdirs, gitdirs, settings, rest = _git_subcommand(argv)
        if sub == "config":
            try:
                self.stored.extend(_config_write_targets(rest))
            except Unevaluable as exc:
                self.dynamic = str(exc)
            return
        if sub == "worktree" and rest[:1] == ["add"]:
            self._step_worktree_add(chdirs, env, dirs)
            return
        if sub in GIT_NETWORK_SUBCOMMANDS and not _local_remote_command(sub, rest):
            self._step_git_network(sub, chdirs, gitdirs, settings, rest, assigns, env, dirs)

    def walk(self, items: list, dirs: list) -> list:
        for item in items:
            if item[0] == "loop":
                dirs = self._walk_loop(item[1], item[2], dirs)
                continue
            _, assigns, argv, env = item
            head = Path(argv[0]).name
            if head in ("cd", "pushd"):
                dirs = self._step_cd(argv, env, dirs)
            elif head == "git":
                self._step_git(assigns, argv, env, dirs)
        return dirs


def _git_targets(program: list, cwd: str | None) -> list[str]:
    """Remote URLs and routes any network git subcommand in ``program`` could contact."""
    start = Path(cwd) if cwd else Path.cwd()
    walker = _GitWalker(program)
    walker.walk(program, [start])
    if not walker.network:
        return walker.urls
    if walker.dynamic:
        raise Unevaluable(walker.dynamic)
    return walker.urls + walker.stored


def _env_token_targets(argv: list[str]) -> list[str]:
    targets: list[str] = []
    for token in argv[1:]:
        name, eq, value = token.partition("=")
        if not eq:
            continue
        if name in GIT_CONFIG_ENV:
            raise Unevaluable(f"{name} is set in the command, so git's config is not the one read here")
        if name in GIT_ROUTE_ENV:
            if "$" in value or "`" in value:
                raise Unevaluable(f"{name} is only known at run time")
            targets.append(value)
    return targets


def _environment_targets(command: str, invocations) -> list[str]:
    """Routes set in the shell environment or exported in the command."""
    has_net_git = any(
        Path(argv[0]).name == "git" and _git_subcommand(argv)[0] in GIT_NETWORK_SUBCOMMANDS
        for _, argv in invocations
    )
    if not has_net_git:
        return []
    targets = [v for k, v in os.environ.items() if k in GIT_ROUTE_ENV and v]
    for _, argv in invocations:
        targets.extend(_env_token_targets(argv))
    return [t for v in targets for t in _value_targets(v)]


def _match_target(target: str, config: dict) -> str | None:
    for network in config["networks"]:
        if network in target:
            return network.rstrip(".") + ".x"
    try:
        host_part = urlsplit(target).hostname or target
    except ValueError:
        host_part = target
    for host in config["hosts"]:
        if _matches(host_part, host) or _matches(target, host):
            return host
    return None


def offending(command: str, config: dict, cwd: str | None = None) -> str | None:
    """Return the restricted target this command would reach, if any."""
    for network in config["networks"]:
        if network in command:
            return network.rstrip(".") + ".x"
    set_literal_tilde(re.search(r"['\"\\]~", command) is not None)
    program = _program(command)
    invocations = _flatten(program)
    targets = (
        _explicit_targets(command, invocations)
        + _environment_targets(command, invocations)
        + _git_targets(program, cwd)
    )
    for target in targets:
        hit = _match_target(target, config)
        if hit is not None:
            return hit
    return None
