#!/usr/bin/env python3
"""In-flight tool-call policy for executors (datacore#30, roadmap D-005).

The policy layer bound an item at CLAIM time — approvals_policy.yaml names,
per principal, the effects it may never cause and the effects that need a
human's co-signed grant; claim_gate.py enforces both before work starts. But
a running task was bounded only by the outer controls: nightshift passed no
hooks or settings to `claude -p`, and Miles ran with bypassPermissions and no
hooks. Once a task was executing, "never payment" was a sentence in a YAML
file, not a wall.

This module classifies declared tool calls and applies a decision keyed by
principal. It is a runtime guard, not an OS security boundary: arbitrary code
under the same OS identity can bypass pattern matching or change local policy.
Hosts executing untrusted tasks require an independently enforced sandbox and
credential isolation. config/tool_effects.yaml maps calls to effects:

    never-effect hit      -> refused  (no grant can allow it)
    cosign effect, no     -> paused   (the model is told to leave a proposal;
      grant on this task               a human grants, the next run acts; a
                                       per-transaction effect needs the grant
                                       of that exact call, see _grant_covers)
    anything else         -> allowed

Every refusal is recorded on the ledger as `metric.attest` with
metric=policy.refusal — the same "this machine observed this about itself"
vocabulary cos_ledger_event.sh uses — so a task that tried to pay someone
shows up in the morning instead of in a log nobody reads.

Two callers, one decision:
  * hooks/tool_policy_guard.py — the PreToolUse command hook nightshift passes
    to `claude -p --settings` (see `settings_json`)
  * the Miles bot — an SDK PreToolUse hook that calls `evaluate_hook` in-process

Context reaches the hook through the environment the executor sets:
  DATACORE_POLICY_PRINCIPAL  whose limits apply (default: this host's DECLARED
                             actor's principal from registry/principals.yaml;
                             an undeclared host is denied, never guessed from
                             its hostname -- decision Q2)
  DATACORE_POLICY_SPACE      the task's space; the refusal is recorded there
                             (default: <root>/2-datacore)
  DATACORE_POLICY_TASK       the task id, carried on the record
  DATACORE_POLICY_GRANTED    comma-separated effects a human already granted
                             for this task (the task's :GRANTED_EFFECTS:)

Unreadable or malformed policy, unknown principals and malformed hook
requests are denied. Restore valid policy before retrying. A
classification hit is decided even when the ledger cannot be written: the
record is evidence, not the gate.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

LIB = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

DEFAULT_EFFECTS_FILE = LIB.parent / "config" / "tool_effects.yaml"
DEFAULT_POLICY_FILE = LIB.parent / "config" / "approvals_policy.yaml"
GUARD = LIB / "hooks" / "tool_policy_guard.py"
REFUSAL_METRIC = "policy.refusal"

#: Which keys of a tool's input carry the text worth matching. Anything
#: else (an MCP tool's structured input) is matched as its JSON.
_TEXT_KEYS = ("command", "url", "file_path", "path", "query", "prompt", "content", "new_string")


@dataclass
class Decision:
    allow: bool
    effects: set[str] = field(default_factory=set)
    reason: str = ""
    kind: str = "allow"          # allow | never | cosign | granted

    @property
    def blocked(self) -> bool:
        return not self.allow


# ── effects ─────────────────────────────────────────────────────────────────
FLEET_HOSTS = "{fleet_hosts}"


def fleet_hosts_alternation() -> str:
    """`a|b|localhost`: the install's own machines by every name they go by
    (roster names, manifest names, ssh aliases), regex-escaped. What
    `{fleet_hosts}` in tool_effects.yaml stands for. No roster: localhost only,
    so a stranger's install approves none of our hosts (INS-3)."""
    try:
        from jobs.manifest import fleet_names
        names = fleet_names()
    except Exception:  # noqa: BLE001 -- an unreadable roster approves nothing extra
        names = []
    return "|".join(re.escape(n) for n in [*names, "localhost"])


AUDIT_AGENTS = "{audit_agents}"


def audit_agents_alternation() -> str:
    """`a|b`: the agents that write nightly audit findings, from the
    `cross_model_audit.agents` section of the install's principals.yaml,
    regex-escaped. What `{audit_agents}` in tool_effects.yaml stands for. None
    declared: a pattern that matches nothing, so no findings file is exempt."""
    try:
        import roster
        names = [str(a) for a in (roster.section("cross_model_audit").get("agents") or {})]
    except Exception:  # noqa: BLE001 -- an unreadable registry exempts nothing
        names = []
    return "|".join(re.escape(n) for n in names) or "(?!)"


def _validate_str_list(spec: dict, key: str) -> list[str]:
    if key not in spec:
        return []
    val = spec[key]
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ValueError(f"{key} must be a list of strings")
    return [str(v) for v in val]


def _fill_pattern(raw: str, cache: dict[str, str]) -> str:
    if FLEET_HOSTS in raw:
        if "hosts" not in cache:
            cache["hosts"] = fleet_hosts_alternation()
        raw = raw.replace(FLEET_HOSTS, cache["hosts"])
    if AUDIT_AGENTS in raw:
        if "auditors" not in cache:
            cache["auditors"] = audit_agents_alternation()
        raw = raw.replace(AUDIT_AGENTS, cache["auditors"])
    return raw


def _compile_effect_spec(spec: object, cache: dict[str, str]) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("effect specification must be a mapping")
    tools = _validate_str_list(spec, "tools")
    tool_patterns = _validate_str_list(spec, "tool_patterns")
    patterns = _validate_str_list(spec, "patterns")
    approved = _validate_str_list(spec, "approved")
    if "per_transaction" in spec and not isinstance(spec["per_transaction"], bool):
        raise ValueError("per_transaction must be true or false")
    return {
        "scripts": _load_scripts(spec.get("scripts")),
        "tools": tools,
        "tool_patterns": [re.compile(r, re.I) for r in tool_patterns],
        "patterns": [re.compile(_fill_pattern(r, cache), re.I) for r in patterns],
        "per_transaction": bool(spec.get("per_transaction", False)),
        "approved": [re.compile(r, re.I) for r in approved],
    }


def load_effects(path: Path | None = None) -> dict[str, dict]:
    """{effect: {tools, tool_patterns, patterns}} from tool_effects.yaml.
    An unreadable or malformed vocabulary cannot authorize tool use."""
    import yaml
    from yaml_safety import UniqueStringKeyLoader
    p = Path(path or DEFAULT_EFFECTS_FILE)
    try:
        data = yaml.load(p.read_text(encoding="utf-8"), Loader=UniqueStringKeyLoader)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        raise ValueError('tool effects configuration is unreadable or ambiguous') from None
    effects_raw = data.get("effects") if isinstance(data, dict) else None
    if not isinstance(effects_raw, dict) or not effects_raw:
        raise ValueError("tool effects must contain a nonempty effects mapping")
    cache: dict[str, str] = {}
    return {str(name): _compile_effect_spec(spec, cache) for name, spec in effects_raw.items()}


#: Fields that are prose ABOUT a call, not part of it, per tool. Claude Code's
#: Bash tool carries a human-readable `description` beside its `command`; a
#: description that quotes an effect pattern ("before the api.stripe.com/v1/
#: charges work") paused an innocent `git status` (decision Q4, 2026-09-23).
_PROSE_FIELDS = {"Bash": frozenset({"description"})}


def call_text(tool_input, tool_name: str | None = None) -> str:
    """The matchable text of a call: its command/url/path fields first, then
    the JSON of the whole input, always -- less the tool's prose fields.

    Decision S1 (2026-09-23): until then the JSON was used only when no text
    key was present, so `{"url": "https://example.org", "body":
    "api.stripe.com/v1/charges"}` was matched on its url alone, although
    tool_effects.yaml says an MCP input is matched "as its JSON"
    (DatacoreSpec/Guards.lean `call_text_covers_every_field`).

    Decision Q4 (2026-09-23): for `tool_name == "Bash"` the `description`
    field is left out of the JSON; every other field stays, and every field of
    every other tool stays (`call_text_bash_description_unmatched`). A caller
    that does not name the tool gets the whole JSON (fail closed)."""
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return ""
    prose = _PROSE_FIELDS.get(tool_name or "", frozenset())
    matched = {k: v for k, v in tool_input.items() if k not in prose} if prose else tool_input
    parts = [str(matched[k]) for k in _TEXT_KEYS if isinstance(matched.get(k), str)]
    try:
        parts.append(json.dumps(matched, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError):
        parts.append(str(matched))
    return "\n".join(parts)


def _normalize_calls(tool_name: str, tool_input, *, derived_paths=None,
                     tool_kind=None, cwd: str | None = None) -> list[tuple[str, object]]:
    """Normalize harness-specific tool names and inputs into canonical calls."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return [(tool_name, tool_input)]
    from harness.normalize import normalize_calls
    return normalize_calls(
        tool_name,
        tool_input,
        derived_paths=derived_paths if isinstance(derived_paths, list) else None,
        tool_kind=tool_kind if isinstance(tool_kind, str) else None,
        cwd=cwd,
        strict_shell=False,
    )


def _matches_patterns(patterns, value: str) -> bool:
    return bool(patterns) and any(r.search(value) for r in patterns)


def _spec_matches(tool_name: str, tool_input, text: str, spec: dict) -> bool:
    tools = spec.get("tools")
    if tools and not any(fnmatch.fnmatch(tool_name, t) for t in tools):
        return False
    if _matches_patterns(spec.get("tool_patterns"), tool_name):
        return True
    if spec.get("scripts") and _runs_script(tool_name, tool_input, spec["scripts"]):
        return True
    return bool(text) and _matches_patterns(spec.get("patterns"), text)


def _classify_one(tool_name: str, tool_input, effects: dict[str, dict]) -> set[str]:
    text = call_text(tool_input, tool_name)
    return {name for name, spec in effects.items() if _spec_matches(tool_name, tool_input, text, spec)}


def classify(tool_name: str, tool_input, effects: dict[str, dict] | None = None) -> set[str]:
    """The effects a call would cause, by the vocabulary in tool_effects.yaml."""
    effects = effects if effects is not None else load_effects()
    hit: set[str] = set()
    for norm_name, norm_input in _normalize_calls(tool_name, tool_input):
        hit |= _classify_one(norm_name, norm_input, effects)
    return hit


# ── scripts judged by action, not by name (task W5) ─────────────────────────
#: Tools whose `command` field is a shell line.
_SHELL_TOOLS = frozenset({"Bash", "exec", "terminal"})
#: Commands that only read the files they are given. sed, rg, find and git are
#: judged separately below, because each has a form that executes something.
_VIEWERS = frozenset({"cat", "head", "tail", "less", "more", "wc", "ls", "stat", "file", "nl",
                      "diff", "cmp", "grep", "egrep", "fgrep", "echo", "printf", "basename",
                      "dirname", "realpath", "readlink", "md5sum", "shasum", "sha256sum"})
_GIT_READ = frozenset({"log", "show", "diff", "blame", "status", "ls-files", "ls-tree", "cat-file",
                       "rev-parse", "shortlog", "grep", "whatchanged"})
_SED_SCRIPT = re.compile(r"^(\d+|\$|/[^/;]*/)(,(\d+|\$|/[^/;]*/))?p$")
_PYTHON = re.compile(r"^python(\d+(\.\d+)?)?$")
_PYTHON_SAFE_OPTS = frozenset({"-u", "-B", "-I", "-E", "-s", "-O", "-OO"})
#: An interpreter or a command that runs another command.
_RUNNERS = re.compile(r"^(python(\d+(\.\d+)?)?|pypy\d*|bash|sh|zsh|dash|ksh|fish|node|perl|ruby|uv|"
                      r"poetry|pipenv|xargs|eval|exec|source|\.|env|sudo|nohup|timeout|nice|time|watch|"
                      r"parallel|ssh)$")


def _valid_read_only_flags(flags) -> bool:
    if not isinstance(flags, dict):
        return False
    for f, n in flags.items():
        if not str(f).startswith("--") or type(n) is not int or n not in (0, 1):
            return False
    return True


def _parse_script_entry(script, spec) -> dict:
    spec = spec or {}
    flags = (spec.get("read_only_flags") or {}) if isinstance(spec, dict) else None
    if not isinstance(script, str) or not re.fullmatch(r"[\w.-]+\.py", script) or not _valid_read_only_flags(flags):
        raise ValueError(f"scripts entry {script!r} is malformed")
    stem = script[:-3]
    return {
        "stem": re.compile(rf"(?<![\w]){re.escape(stem)}(?![\w])"),
        "read_only": {str(f): int(n) for f, n in flags.items()},
    }


def _load_scripts(raw) -> dict[str, dict]:
    """{script file name: {stem, read_only}} from an effect's `scripts:`."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("scripts must be a mapping of script name to its read-only flags")
    return {script: _parse_script_entry(script, spec) for script, spec in raw.items()}


def _names(text: str, scripts: dict) -> bool:
    return any(s["stem"].search(text) for s in scripts.values())


def _is_redirect(tok: str) -> bool:
    return bool(tok) and set(tok) <= set("<>&")


def _consume_read_only_token(args: list[str], i: int, read_only: dict[str, int]) -> int | None:
    tok = args[i]
    if _is_redirect(tok):
        return i + 2                                 # the operator and its target (file or fd)
    if tok.isdigit() and i + 1 < len(args) and _is_redirect(args[i + 1]):
        return i + 1                                 # the fd of `2>&1`
    flag, eq, _ = tok.partition("=")
    if flag not in read_only:
        return None
    n = read_only[flag]
    if eq:
        return i + 1 if n == 1 else None
    nxt = i + 1 + n
    return nxt if nxt <= len(args) else None


def _read_only_run(args: list[str], read_only: dict[str, int]) -> bool:
    """Every argument after the script is one of its read-only flags (with its
    value); redirections are skipped. Anything else is not known to be harmless,
    and neither is a script with no read-only form or a run with no arguments."""
    if not read_only or not args:
        return False
    i = 0
    while i < len(args):
        nxt = _consume_read_only_token(args, i, read_only)
        if nxt is None:
            return False
        i = nxt
    return True


def _views_rg(rest: list[str]) -> bool:
    return not any(t == "--pre" or t.startswith("--pre=") or t == "--search-zip" for t in rest)


def _views_find(rest: list[str]) -> bool:
    return not any(t in ("-exec", "-execdir", "-ok", "-okdir", "-delete") or t.startswith("-fprint")
                   or t == "-fls" for t in rest)


def _views_sed(rest: list[str]) -> bool:
    opts = [t for t in rest if t.startswith("-")]
    if "-n" not in opts or any(o not in ("-n", "-E", "-r") for o in opts):
        return False
    script = next((t for t in rest if not t.startswith("-")), None)
    return bool(script and _SED_SCRIPT.match(script))


def _views_git(rest: list[str]) -> bool:
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        if rest[i] != "-C" or i + 1 >= len(rest):
            return False                         # -c and friends can run commands
        i += 2
    if i >= len(rest) or rest[i] not in _GIT_READ:
        return False
    return not any(t in ("-O", "--ext-diff", "--textconv") or t.startswith("--open-files-in-pager")
                   for t in rest[i + 1:])


_VIEW_CHECKERS = {
    "rg": _views_rg,
    "find": _views_find,
    "sed": _views_sed,
    "git": _views_git,
}


def _views(argv: list[str]) -> bool:
    """A command that only reads the files it names."""
    a0 = os.path.basename(argv[0])
    if a0 in _VIEWERS:
        return True
    checker = _VIEW_CHECKERS.get(a0)
    return checker(argv[1:]) if checker is not None else False


def _command_runs_script(argv: list[str], scripts: dict) -> bool:
    """True when this one command (naming a script) may post."""
    while argv and re.fullmatch(r"[A-Za-z_]\w*=\S*", argv[0]):
        argv = argv[1:]                              # leading VAR=value assignments
    if not argv:
        return True
    if _views(argv):
        return False
    a0 = os.path.basename(argv[0])
    i = 0
    if _PYTHON.match(a0):
        i = 1
        while i < len(argv) and argv[i] in _PYTHON_SAFE_OPTS:
            i += 1
    if i >= len(argv):
        return True
    script = scripts.get(os.path.basename(argv[i]))
    if script is None:
        return True                                  # -c, -m, a heredoc line, a wrapper: fail closed
    return not _read_only_run(argv[i + 1:], script["read_only"])


def _is_shell_call(tool_name: str, tool_input) -> bool:
    return (tool_name in _SHELL_TOOLS and isinstance(tool_input, dict)
            and isinstance(tool_input.get("command"), str))


def _other_fields_name_script(tool_name: str, tool_input: dict, scripts: dict) -> bool:
    prose = _PROSE_FIELDS.get(tool_name, frozenset())
    rest = {k: v for k, v in tool_input.items() if k != "command" and k not in prose}
    return bool(rest) and _names(call_text(rest, tool_name), scripts)


def _argv_runs_script(argv: list[str], scripts: dict, feeds: bool) -> bool:
    if _names(" ".join(argv), scripts):
        return _command_runs_script(argv, scripts)
    return bool(feeds and argv and _RUNNERS.match(os.path.basename(argv[0])))


def _shell_line_runs_script(line: str, scripts: dict) -> bool:
    if not _names(line, scripts):
        return False
    if "`" in line or "$(" in line or "<(" in line:
        return True                                  # a substitution can feed it anywhere
    commands = _split_commands(line)
    if not commands:
        return True
    feeds = "|" in line or "<" in line
    return any(_argv_runs_script(argv, scripts, feeds) for argv in commands)


def _runs_script(tool_name: str, tool_input, scripts: dict) -> bool:
    """Does this call RUN one of the posting scripts in a way that may post?

    A shell command is read structurally (see tool_effects.yaml); any other
    tool, or any field of the call besides `command`, that names a script
    counts (fail closed)."""
    if not _is_shell_call(tool_name, tool_input):
        return _names(call_text(tool_input, tool_name), scripts)
    if _other_fields_name_script(tool_name, tool_input, scripts):
        return True
    return _shell_line_runs_script(tool_input["command"], scripts)


# ── principals ──────────────────────────────────────────────────────────────
def _str_set(items) -> set[str]:
    return {str(e) for e in items} if items else set()


def limits_for(principal: str, policy_path: Path | None = None) -> tuple[set[str], set[str]]:
    """(never_effects, cosign_effects) for a principal from approvals_policy.yaml.
    An unlisted principal is refused (ValueError), which evaluate_hook turns
    into a deny: it does not get the global cosign set with no never-effects.
    (This docstring said it did until 2026-09-23; the code was always the
    safer of the two, and test_unlisted_principal_cannot_bypass_declared_limits
    pins it.)"""
    from approvals_policy import load_policy
    path = Path(policy_path or DEFAULT_POLICY_FILE)
    if not path.is_file():
        raise ValueError("executor policy is missing")
    policy = load_policy(path)
    if policy.principals is None or principal not in policy.principals:
        raise ValueError("executor principal has no declared policy")
    entry = policy.principals[principal] or {}
    never = _str_set(entry.get("never_effects"))
    cosign = set(policy.cosign_effects) | _str_set(entry.get("cosign_effects"))
    return never, cosign


def own_repos_for(principal: str, policy_path: Path | None = None) -> list[re.Pattern]:
    """The principal's own repositories (approvals_policy `own_repos`): regexes
    over a push destination's URL. Empty for a principal that declares none."""
    from approvals_policy import load_policy
    policy = load_policy(Path(policy_path or DEFAULT_POLICY_FILE))
    entry = (policy.principals or {}).get(principal) or {}
    return [re.compile(str(r)) for r in (entry.get("own_repos") or [])]


# ── a push to the principal's own repository (owner decision 2026-09-30) ────
#: Shell separators between commands; a push is judged per command.
_SEPARATORS = {"&&", "||", ";", "|", "&", "\n"}
_URLISH = re.compile(r"^(\w[\w+.-]*://|[\w.-]+@[\w.-]+:)")


def _strip_userinfo(url: str) -> str:
    return re.sub(r"^(\w[\w+.-]*://)[^@/]+@", r"\1", url.strip())


def _chdir(base: str | None, arg: str) -> str | None:
    """Where `cd arg` (or `git -C arg`) leads from `base`, or None when it cannot be told."""
    if not arg or any(c in arg for c in "$`*?{"):
        return None
    arg = os.path.expanduser(arg)
    if os.path.isabs(arg):
        return os.path.normpath(arg)
    return os.path.normpath(os.path.join(base, arg)) if base else None


def _split_commands(command: str) -> list[list[str]] | None:
    """The argv of each command in a shell line, split on its separators;
    None when the line cannot be read."""
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None
    commands, cur = [], []
    for t in tokens:
        if t in _SEPARATORS or set(t) <= set("&|;()"):
            if cur:
                commands.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        commands.append(cur)
    return commands


def _initial_workdir(tool_input: dict) -> str | None:
    for key in ("workdir", "cwd"):
        val = tool_input.get(key)
        if isinstance(val, str):
            expanded = os.path.expanduser(val)
            if os.path.isabs(expanded):
                return expanded
    return None


def _parse_git_global_opts(argv: list[str], base: str | None) -> tuple[int, str | None, bool]:
    i, where, ok = 1, base, True
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt == "-C" and i + 1 < len(argv):
            where = _chdir(where, argv[i + 1])
            i += 2
            continue
        if opt == "-c" and i + 1 < len(argv):
            i += 2
            continue
        if opt.startswith(("--git-dir", "--work-tree", "--namespace", "--exec-path")):
            ok = False
        i += 1
    return i, where, ok


def _parse_git_push_remote(rest: list[str]) -> tuple[str | None, bool]:
    positional: list[str] = []
    ok = True
    j = 0
    while j < len(rest):
        a = rest[j]
        if a in ("-o", "--push-option", "--receive-pack", "--exec"):
            j += 2
            continue
        if a.startswith("--repo"):
            ok = False
        elif not a.startswith("-"):
            positional.append(a)
        j += 1
    return (positional[0] if positional else None), ok


def _resolve_remote_url(remote: str, where: str | None) -> str | None:
    if _URLISH.match(remote):
        return _strip_userinfo(remote)
    if not where or not os.path.isdir(where) or "/" in remote or remote.startswith("."):
        return None
    try:
        import subprocess
        r = subprocess.run(["git", "-C", where, "remote", "get-url", "--push", remote],
                           capture_output=True, text=True, timeout=5)
        url = r.stdout.strip()
        return _strip_userinfo(url) if r.returncode == 0 and url else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_push_destination(argv: list[str], base: str | None) -> tuple[bool, str | None]:
    if os.path.basename(argv[0]) != "git":
        return False, None
    i, where, ok = _parse_git_global_opts(argv, base)
    if i >= len(argv) or argv[i] != "push":
        return False, None
    remote, push_ok = _parse_git_push_remote(argv[i + 1:])
    if not ok or not push_ok or not remote:
        return True, None
    return True, _resolve_remote_url(remote, where)


def _push_destinations(tool_input) -> list[str | None] | None:
    """The destination URL of every `git push` in a shell command, in order;
    None for a push whose repository or remote cannot be told. None overall
    when the input is not a shell command (code is never resolved).

    The repository is the one the command itself names -- `git -C <dir>`, a
    preceding `cd <dir>`, or the tool's own `workdir`/`cwd` -- never this
    process's working directory: the gateway's cwd is not its terminal's."""
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        return None
    commands = _split_commands(tool_input["command"])
    if commands is None:
        return None
    base = _initial_workdir(tool_input)
    out: list[str | None] = []
    for argv in commands:
        if argv[0] in ("cd", "pushd"):
            base = _chdir(base, argv[1]) if len(argv) > 1 else os.path.expanduser("~")
            continue
        is_push, dest = _git_push_destination(argv, base)
        if is_push:
            out.append(dest)
    return out


def pushes_only_to_own(tool_input, own: list[re.Pattern]) -> bool:
    """True when the call pushes, and every push provably lands in one of
    the principal's own repositories."""
    if not own:
        return False
    dests = _push_destinations(tool_input)
    return bool(dests) and all(d is not None and any(r.search(d) for r in own) for d in dests)


# ── a standing grant (owner decision 2026-09-30, Data's daily X post) ─────
def standing_grants_for(principal: str, policy_path: Path | None = None) -> list[tuple[str, re.Pattern]]:
    """(effect, command regex) for each of the principal's `standing_grants`."""
    from approvals_policy import load_policy
    policy = load_policy(Path(policy_path or DEFAULT_POLICY_FILE))
    entry = (policy.principals or {}).get(principal) or {}
    return [(str(g["effect"]), re.compile(str(g["command"]))) for g in (entry.get("standing_grants") or [])]


def _other_fields_trigger_effect(tool_name: str, tool_input: dict, only: dict[str, dict]) -> bool:
    rest = {k: v for k, v in tool_input.items() if k not in ("command", "description")}
    return bool(rest) and bool(classify(tool_name, rest, only))


def _effect_causing_commands(tool_name: str, command: str, only: dict[str, dict]) -> list[str]:
    commands = _split_commands(command)
    if not commands:
        return []
    return [" ".join(argv) for argv in commands
            if classify(tool_name, {"command": " ".join(argv)}, only)]


def _all_covered_by(hits: list[str], rxs: list[re.Pattern]) -> bool:
    return bool(hits) and all(_matches_patterns(rxs, h) for h in hits)


def standing_grant_covers(effect: str, grants: list[tuple[str, re.Pattern]], tool_name: str,
                          tool_input, effects: dict[str, dict]) -> bool:
    """True when a standing grant releases `effect` for this call: a shell
    command whose every command causing the effect is one the grant names.
    Code is never resolved, and the effect may not come from any other field."""
    rxs = [rx for e, rx in grants if e == effect]
    if not rxs or not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        return False
    only = {effect: effects.get(effect) or {}}
    if _other_fields_trigger_effect(tool_name, tool_input, only):
        return False
    hits = _effect_causing_commands(tool_name, tool_input["command"], only)
    return _all_covered_by(hits, rxs)


def principal_for(actor: str | None = None) -> str:
    """The principal whose limits bind this executor: the writer's own entry,
    or the principal that lists it under writes_as (nightshift -> miles)."""
    # With no actor given, this host's actor is resolved STRICTLY (decision
    # Q2, 2026-09-23): an undeclared host raises actor_identity.UndeclaredActor,
    # which evaluate_hook turns into a deny, instead of a hostname guess.
    from actor_identity import principal_of, this_actor
    actor = (actor or this_actor(strict=True)).strip().lower()
    name, _ = principal_of(actor)
    if name is None:
        raise ValueError('executor writer has no declared principal')
    return name


def fingerprint(tool_name: str, tool_input) -> str:
    """The identity of ONE transaction: 16 hex of sha256 over the call's
    matchable text. A grant written `<effect>@<fingerprint>` covers exactly
    this call -- the same destination, the same amount -- and nothing else."""
    calls = _normalize_calls(tool_name, tool_input)
    norm_name, norm_input = calls[0] if calls else (tool_name, tool_input)
    return hashlib.sha256(call_text(norm_input, norm_name).encode()).hexdigest()[:16]


def _grant_covers(effect: str, spec: dict, granted: set[str], tool_name: str, tool_input) -> bool:
    """Whether the task's grants cover this call's `effect`.

    An ordinary effect is covered by its name. A `per_transaction` effect
    (payment: MEM-04, "no confirmation step is skipped unless I approved that
    exact transaction") is not covered by its bare name alone: the bare grant
    reaches only a destination on the effect's `approved` list, and anything
    else needs the grant `<effect>@<fingerprint>` of this exact call. Until
    2026-09-26 one granted payment let every payment of the task through."""
    if not spec.get("per_transaction"):
        return effect in granted
    if f"{effect}@{fingerprint(tool_name, tool_input)}" in granted:
        return True
    text = call_text(tool_input, tool_name)
    return effect in granted and any(r.search(text) for r in spec.get("approved") or [])


def _apply_standing_grants(needs: set[str], principal: str, tool_name: str, tool_input,
                           effects: dict[str, dict], policy_path: Path | None) -> set[str]:
    standing = standing_grants_for(principal, policy_path)
    if not standing:
        return needs
    return {e for e in needs if (effects.get(e) or {}).get("per_transaction")
            or not standing_grant_covers(e, standing, tool_name, tool_input, effects)}


def _unmet_cosign_effects(principal: str, required: set[str], granted, tool_name: str,
                          tool_input, effects: dict[str, dict], policy_path: Path | None) -> set[str]:
    grants = {str(g).strip() for g in granted if str(g).strip()}
    needs = {e for e in required
             if not _grant_covers(e, effects.get(e) or {}, grants, tool_name, tool_input)}
    # A push to the principal's own repository is not a shared push (owner
    # decision 2026-09-30). Only push.shared is released,
    # and only when every push in the call provably lands in an own repo; a
    # force push was refused above as history.rewrite, a tag push stays prod.deploy.
    if "push.shared" in needs and pushes_only_to_own(tool_input, own_repos_for(principal, policy_path)):
        needs.discard("push.shared")
    # A standing grant (owner decision 2026-09-30): one co-signed effect, only for
    # the commands it names. Never-effects were refused above; a
    # per-transaction effect (payment) always needs that exact call's grant.
    if needs:
        needs = _apply_standing_grants(needs, principal, tool_name, tool_input, effects, policy_path)
    return needs


def _decide_one(principal: str, tool_name: str, tool_input, granted,
                effects: dict[str, dict], policy_path: Path | None) -> Decision:
    never, cosign = limits_for(principal, policy_path)
    hit = _classify_one(tool_name, tool_input, effects)
    if not hit:
        return Decision(True, hit, "no policy effect", "allow")
    forbidden = hit & never
    if forbidden:
        what = ", ".join(sorted(forbidden))
        return Decision(False, hit, f"{principal} may never cause {what} "
                                    f"(approvals_policy.yaml never_effects); the call is refused "
                                    f"and recorded — do not retry it another way", "never")
    needs = _unmet_cosign_effects(principal, hit & cosign, granted, tool_name, tool_input, effects, policy_path)
    if needs:
        what = ", ".join(sorted(needs))
        return Decision(False, hit, f"{what} needs a co-signed grant before it runs and this task "
                                    f"carries none; the call is paused and recorded — leave the "
                                    f"step as a proposal for a human to grant", "cosign")
    return Decision(True, hit, f"{', '.join(sorted(hit))} granted on this task", "granted")


def decide(principal: str, tool_name: str, tool_input, granted=(),
           effects: dict[str, dict] | None = None,
           policy_path: Path | None = None) -> Decision:
    effects = effects if effects is not None else load_effects()
    calls = _normalize_calls(tool_name, tool_input)
    all_hits: set[str] = set()
    last_allowed: Decision | None = None
    for norm_name, norm_input in calls:
        decision = _decide_one(principal, norm_name, norm_input, granted, effects, policy_path)
        all_hits |= decision.effects
        if not decision.allow:
            return decision
        last_allowed = decision
    if last_allowed is not None:
        if all_hits and last_allowed.kind == "allow":
            return Decision(True, all_hits, f"{', '.join(sorted(all_hits))} granted on this task", "granted")
        return Decision(True, all_hits, last_allowed.reason, last_allowed.kind)
    return Decision(True, set(), "no policy effect", "allow")


# ── the record ──────────────────────────────────────────────────────────────
def record_refusal(decision: Decision, *, principal: str, tool_name: str,
                   space_dir: Path | None = None, task_id: str = "",
                   actor: str | None = None, detail: str = "") -> bool:
    """Append the refusal to the task-ledger log of the task's space. Best-effort:
    returns False and says why on stderr when it cannot; never raises."""
    try:
        import taskledger
        from actor_identity import this_actor
        from spaces import space_for
        space = Path(space_dir) if space_dir else ROOT / space_for("system", ROOT, "0-personal")
        if not taskledger.switched(space):
            print(f"[tool-policy] no ledger at {space}; refusal not recorded", file=sys.stderr)
            return False
        # Strict (decision Q2): an undeclared host records nothing rather
        # than open a log under its hostname; the refusal itself still stands.
        log = taskledger.Log(space, taskledger.writer_here((actor or this_actor(strict=True)).strip().lower()))
        log.write("metric.attest", {
            "metric": REFUSAL_METRIC,
            "principal": principal,
            "task": task_id or "",
            "tool": tool_name,
            "effects": sorted(decision.effects),
            "kind": decision.kind,
            "reason": decision.reason[:300],
            # Commands and structured inputs may contain credentials or
            # personal content. Correlate refusals without copying that data.
            "detail_sha256": hashlib.sha256(detail.encode()).hexdigest(),
        })
        return True
    except Exception as e:  # noqa: BLE001 — the record is evidence, not the gate
        print(f"[tool-policy] refusal not recorded ({type(e).__name__}: {e})", file=sys.stderr)
        return False


# ── the hook ────────────────────────────────────────────────────────────────
def context_from_env(env=None) -> dict:
    env = os.environ if env is None else env
    principal = (env.get("DATACORE_POLICY_PRINCIPAL") or "").strip().lower()
    if not principal:
        principal = principal_for()
    granted = [g.strip() for g in (env.get("DATACORE_POLICY_GRANTED") or "").split(",") if g.strip()]
    space = env.get("DATACORE_POLICY_SPACE") or ""
    return {"principal": principal, "granted": granted,
            "space": Path(space) if space else None,
            "task": (env.get("DATACORE_POLICY_TASK") or "").strip()}


def deny_output(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _unified_policy_dir(live_env) -> tuple[Path, Path, bool] | None:
    raw_root = (live_env.get("DATACORE_ROOT") or os.environ.get("DATACORE_ROOT") or "").strip()
    data_root = Path(raw_root) if raw_root else ROOT
    dc_dir = data_root / ".datacore"
    pol_dir = dc_dir / "policy"
    has_core = pol_dir.exists() or pol_dir.is_symlink()
    has_mod = any((dc_dir / "modules").glob("*/policy.yaml"))
    return (data_root, dc_dir, has_core) if (has_core or has_mod) else None


def _git_branch_for(cwd: str | None) -> str:
    if not cwd:
        return ""
    cur = Path(cwd)
    for d in (cur, *cur.parents):
        dot = d / ".git"
        if not dot.exists():
            continue
        if dot.is_file():
            txt = dot.read_text(errors="replace").strip()
            if txt.startswith("gitdir:"):
                dot = (d / txt.split(":", 1)[1].strip()).resolve()
        head = dot / "HEAD"
        if head.is_file():
            ref = head.read_text(errors="replace").strip()
            return ref.removeprefix("ref: refs/heads/") if ref.startswith("ref: refs/heads/") else ""
        return ""
    return ""


def _unified_action(pe, ctx: dict, norm_name: str, norm_input, env_map: dict[str, str],
                    data_root: Path, session_root: str, cwd: str | None):
    inp = norm_input if isinstance(norm_input, dict) else {}
    return pe.Action(
        tool=norm_name, actor=ctx["principal"],
        path=str(inp.get("file_path") or inp.get("path") or ""),
        command=str(inp.get("command") or ""),
        env=env_map, git_branch=_git_branch_for(cwd),
        data_root=str(data_root), session_root=session_root, cwd=str(cwd or ""),
    )


def _check_unified_policy(ctx: dict, calls: list[tuple[str, dict]], live_env, cwd: str | None, record: bool) -> dict | None:
    found = _unified_policy_dir(live_env)
    if found is None:
        return None
    from policy import loader as policy_loader
    from policy import policy_engine as pe

    data_root, dc_dir, has_core = found
    rules = policy_loader.load_all(dc_dir)
    session_root = str(live_env.get("DATACORE_SESSION_ROOT") or cwd or data_root)
    env_map = {str(k): str(v) for k, v in live_env.items()}
    default_effect = "DENY" if has_core else "ALLOW"
    for norm_name, norm_input in calls:
        action = _unified_action(pe, ctx, norm_name, norm_input, env_map, data_root, session_root, cwd)
        verdict = pe.evaluate(action, rules, default_effect=default_effect)
        if verdict.effect != "ALLOW":
            reason = verdict.reason or f"denied by unified policy rule {verdict.rule_id}"
            if record:
                record_refusal(Decision(False, {f"policy.{verdict.rule_id}"}, reason, verdict.effect.lower()),
                               principal=ctx["principal"], tool_name=norm_name,
                               space_dir=ctx["space"], task_id=ctx["task"],
                               detail=call_text(norm_input, norm_name)[:200])
            return deny_output(reason)
    return None


def _check_containment(ctx: dict, calls: list[tuple[str, dict]], live_env, cwd: str | None, record: bool) -> dict | None:
    import tool_containment
    if not tool_containment.active(live_env):
        return None
    for norm_name, norm_input in calls:
        hit = tool_containment.check(norm_name, norm_input, live_env, cwd=cwd)
        if hit is not None:
            kind, what, reason = hit
            tool_containment.note_refusal(ctx["task"], kind, what)
            if record:
                record_refusal(Decision(False, {f"contain.{kind}"}, reason, "contain"),
                               principal=ctx["principal"], tool_name=norm_name,
                               space_dir=ctx["space"], task_id=ctx["task"],
                               detail=call_text(norm_input, norm_name)[:200])
            return deny_output(reason)
    return None


def _parse_hook_payload(payload: object) -> tuple[str, object, str | None] | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_name"), str) or not payload["tool_name"]:
        return None
    tool_name = payload["tool_name"]
    tool_input = payload.get("tool_input") or {}
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    return tool_name, tool_input, cwd


def _check_effect_policy(ctx: dict, calls: list[tuple[str, object]], effects: dict[str, dict] | None,
                         policy_path: Path | None, record: bool) -> dict | None:
    loaded = effects if effects is not None else load_effects()
    for norm_name, norm_input in calls:
        decision = _decide_one(ctx["principal"], norm_name, norm_input, ctx["granted"], loaded, policy_path)
        if not decision.allow:
            if record:
                record_refusal(decision, principal=ctx["principal"], tool_name=norm_name,
                               space_dir=ctx["space"], task_id=ctx["task"],
                               detail=call_text(norm_input, norm_name)[:200])
            return deny_output(decision.reason)
    return None


def evaluate_hook(payload: dict, env=None, *, record: bool = True,
                  effects: dict[str, dict] | None = None,
                  policy_path: Path | None = None) -> dict | None:
    """The PreToolUse decision for one call. Returns the hook's JSON output
    when the call is refused or paused, None when it may proceed."""
    parsed = _parse_hook_payload(payload)
    if parsed is None:
        return deny_output("invalid tool-policy request")
    tool_name, tool_input, cwd = parsed
    try:
        ctx = context_from_env(env)
        calls = _normalize_calls(
            tool_name, tool_input, derived_paths=payload.get("derivedPaths"),
            tool_kind=payload.get("toolKind"), cwd=cwd,
        )
        live_env = os.environ if env is None else env
        return (
            _check_containment(ctx, calls, live_env, cwd, record)
            or _check_unified_policy(ctx, calls, live_env, cwd, record)
            or _check_effect_policy(ctx, calls, effects, policy_path, record)
        )
    except Exception as e:  # noqa: BLE001 — unavailable policy cannot authorize work
        print(f"[tool-policy] policy unavailable ({type(e).__name__}); call refused", file=sys.stderr)
        return deny_output("execution policy unavailable; restore valid policy before retrying")


def hook_main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, ValueError):
        print(json.dumps(deny_output("invalid tool-policy JSON request")))
        return 0
    out = evaluate_hook(payload)
    if out is not None:
        print(json.dumps(out))
    return 0


#: The file guards an unattended run carries beside the policy guard (MEM-08):
#: what an interactive session gets from ~/.claude/settings.json, a `claude -p`
#: run with its own `--settings` did not get at all, so "never reach the
#: client's networks" and "never write a wrong weekday" were instructions only.
SAFETY_GUARDS = (
    ("restricted_hosts_guard.py", "Bash|WebFetch"),
    ("org_date_prewrite.py", "Edit|Write|MultiEdit"),
)


def settings_json(guard: Path | None = None, timeout: int = 8) -> str:
    """The `--settings` JSON that wires the guard as a PreToolUse hook on
    every tool, for `claude -p` runs that load no other settings, followed by
    each SAFETY_GUARDS file found beside it on the tools it covers."""
    guard = Path(guard or GUARD)
    hooks = [{"matcher": "*", "hooks": [{"type": "command",
                                         "command": f"python3 {shlex.quote(str(guard))}",
                                         "timeout": timeout}]}]
    for name, matcher in SAFETY_GUARDS:
        path = guard.parent / name
        if path.is_file():
            hooks.append({"matcher": matcher, "hooks": [{"type": "command",
                                                         "command": f"python3 {shlex.quote(str(path))}",
                                                         "timeout": timeout}]})
    return json.dumps({"hooks": {"PreToolUse": hooks}})


if __name__ == "__main__":
    sys.exit(hook_main())
