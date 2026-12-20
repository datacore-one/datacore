"""Abstract evaluation of shell variables, loops, substitutions, and directories."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .policy import SHELLS, UNKNOWN_DIR, _MAX_DEPTH, Unevaluable
from .shell_parser import (
    _EXPANSION_RE,
    _ParseError,
    _Parser,
    _bound,
    _invocation,
    _lex,
    _mark_heredocs,
    _simple_commands,
    _standalone,
    _walk_ast,
)

_ALL = "*"
_MAX_VALUES = 64
_MAX_DIRS = 256
_LITERAL_TILDE = True

_COPY_TOOLS = frozenset({
    "cp", "mv", "rsync", "ln", "tar", "gtar", "bsdtar", "unzip", "ditto", "cpio", "pax",
    "install", "7z", "rclone", "scp", "sftp", "gunzip", "bunzip2", "unxz", "patch",
})

_KILL_HEADS = frozenset({
    "eval", "source", ".", "declare", "typeset", "local", "export", "readonly", "let",
    "alias", "nameref", "integer", "float", "trap", "enable", "setopt", "unsetopt",
    "shopt", "emulate", "coproc", "function",
})


def set_literal_tilde(enabled: bool) -> None:
    global _LITERAL_TILDE
    _LITERAL_TILDE = enabled


def _single_quoted(text: str) -> tuple[list[str], str]:
    """Return (single-quoted regions, text outside them)."""
    regions: list[str] = []
    outside: list[str] = []
    i, double = 0, False
    while i < len(text):
        c = text[i]
        if c == "\\":
            outside.append(text[i:i + 2])
            i += 2
            continue
        if c == '"':
            double = not double
        elif c == "'" and not double:
            end = text.find("'", i + 1)
            end = len(text) if end < 0 else end
            regions.append(text[i + 1:end])
            outside.append(" ")
            i = end + 1
            continue
        outside.append(c)
        i += 1
    return regions, "".join(outside)


def _collect_bindings(ast) -> tuple[dict[str, int], dict[str, int], set[str]]:
    assigned: dict[str, int] = {}
    looped: dict[str, int] = {}
    heads: set[str] = set()

    def visit(node) -> None:
        if _standalone(node):
            for w in node[1]:
                name = w.partition("=")[0]
                assigned[name] = assigned.get(name, 0) + 1
        elif node[0] == "for":
            looped[node[1]] = looped.get(node[1], 0) + 1
        elif node[0] == "simple":
            _, argv = _invocation(node[1])
            if argv:
                heads.add(argv[0] if argv[0] == "." else Path(argv[0]).name)

    _walk_ast(ast, visit)
    return assigned, looped, heads


def _name_is_clobbered(
    name: str, text: str, quoted: list[str], outside: str,
    assigned: dict[str, int], looped: dict[str, int],
) -> bool:
    before = r"(?:^|(?<=[\s;&|(`'\"]))"
    n = re.escape(name)
    binds = len(re.findall(before + n + r"(?:\+?=|\[)", text))
    words = (
        len(re.findall(r"(?:^|(?<=[\s;&|(`]))" + n + r"(?=$|[\s;&|)`])", text))
        + len(re.findall(r"(?:^|(?<=[\s;&|(`]))(['\"])" + n + r"\1", text))
    )
    ref = r"\$\{?" + n + r"(?![A-Za-z0-9_])"
    return (
        binds > assigned.get(name, 0)
        or words > looped.get(name, 0)
        or bool(re.search(r"\$\{" + n + r":{0,2}=", text))
        or bool(re.search(r"\\" + ref, outside))
        or any(re.search(ref, region) for region in quoted)
    )


def _clobbered(text: str, ast, inherited=()) -> set[str] | str:
    """Variables this command may bind in a way the parser does not follow."""
    if re.search(r"\(\(|\$\[|\$\{[^A-Za-z_]|\bIFS\b", text):
        return _ALL
    assigned, looped, heads = _collect_bindings(ast)
    if heads & _KILL_HEADS:
        return _ALL
    quoted, outside = _single_quoted(text)
    candidates = set(assigned) | set(looped) | set(inherited) | {"HOME"}
    return {
        name for name in candidates
        if _name_is_clobbered(name, text, quoted, outside, assigned, looped)
    }


def _expand_var_step(options: list[str], name: str, env: dict, clobbered) -> list[str] | None:
    if clobbered == _ALL or name in clobbered or name not in env:
        return None
    expanded = [o + v for o in options for v in env[name]]
    return None if len(expanded) > _MAX_VALUES else expanded


def _expand(word: str, env: dict, clobbered) -> list[str] | None:
    """Every value ``word`` can take given ``env``; None if runtime-dependent."""
    parts = _EXPANSION_RE.split(word)
    options: list[str] = [""]
    for i in range(0, len(parts), 3):
        literal = parts[i]
        if "$" in literal or "`" in literal:
            return None
        options = [o + literal for o in options]
        if i + 1 >= len(parts):
            break
        options = _expand_var_step(options, parts[i + 1] or parts[i + 2], env, clobbered)
        if options is None:
            return None
    if any(re.search(r"[\s*?\[]", o) for o in options):
        return None
    return list(dict.fromkeys(options))


def _assign_values(value: str, env: dict, clobbered) -> tuple | None:
    """Values ``NAME=value`` may store, accounting for tilde expansion."""
    values = _expand(value, env, clobbered) if ("$" in value or "`" in value) else [value]
    if values is None:
        return None
    out: list[str] = []
    for v in values:
        if not v.startswith("~") or _LITERAL_TILDE:
            out.append(v)
        if v.startswith("~"):
            try:
                out.append(str(Path(v).expanduser()))
            except RuntimeError:
                return None
    return tuple(dict.fromkeys(out))


def _join(a: dict, b: dict) -> dict:
    return {k: tuple(dict.fromkeys(a[k] + b[k])) for k in a if k in b}


def _havoc(env: dict, names: set[str]) -> dict:
    return {k: v for k, v in env.items() if k not in names}


class _Ctx:
    def __init__(self, depth: int, bodies: dict, clobbered):
        self.depth, self.bodies, self.clobbered = depth, bodies, clobbered


def _eval_list(lst, env, ctx):
    items: list = []
    for and_or, term in lst:
        its, after = _eval_and_or(and_or, env, ctx)
        items += its
        env = env if term == "&" else after
    return items, env


def _eval_and_or(and_or, env, ctx):
    items: list = []
    strong = weak = env
    pure = True
    for index, (op, pipeline) in enumerate(and_or):
        if op == "||":
            pure = False
        its, out = _eval_pipeline(pipeline, strong if pure else weak, ctx)
        items += its
        if index == 0:
            strong = weak = out
        else:
            strong = out if pure else strong
            weak = _join(weak, out)
    return items, weak


def _eval_pipeline(cmds, env, ctx):
    if len(cmds) == 1:
        return _eval_command(cmds[0], env, ctx)
    items: list = []
    out = env
    for node in cmds:
        its, out = _eval_command(node, env, ctx)
        items += its
    return items, _join(env, out)


def _eval_simple(node, env, ctx):
    _, words, subs = node
    items = [it for sub in subs for it in _eval_list(sub, env, ctx)[0]]
    if _standalone(node):
        for w in words:
            name, _, value = w.partition("=")
            blocked = ctx.clobbered == _ALL or name in ctx.clobbered
            values = None if blocked else _assign_values(value, env, ctx.clobbered)
            env = {**env, name: values} if values is not None else _havoc(env, {name})
        return items + _nested_in_words(words, ctx, env), env
    return items + _simple_items(words, env, ctx), env


def _expand_for_words(words: list[str], env: dict, clobbered) -> list[str] | None:
    values: list[str] = []
    for w in words:
        if "$" in w or "`" in w:
            expanded = _expand(w, env, clobbered)
        else:
            expanded = None if re.search(r"[*?\[]", w) else [w]
        if expanded is None:
            return None
        values += expanded
    return values


def _eval_for(node, env, ctx):
    _, var, words, subs, body = node
    items = [it for sub in subs for it in _eval_list(sub, env, ctx)[0]]
    after = _havoc(env, _bound(body) | {var})
    entry = after
    count = len(words) if words is not None and not subs else None
    if count is not None and ctx.clobbered != _ALL and var not in ctx.clobbered:
        values = _expand_for_words(words, env, ctx.clobbered)
        if values is not None:
            entry = {**after, var: tuple(dict.fromkeys(values))}
    body_items = _eval_list(body, entry, ctx)[0]
    return items + [("loop", count, body_items)], after


def _eval_while(node, env, ctx):
    _, cond, body = node
    entry = _havoc(env, _bound(cond) | _bound(body))
    items = _eval_list(cond, entry, ctx)[0] + _eval_list(body, entry, ctx)[0]
    return [("loop", None, items)], entry


def _eval_if(node, env, ctx):
    names = set().union(*(_bound(part) for part in node[1]))
    entry = _havoc(env, names)
    items = [it for part in node[1] for it in _eval_list(part, entry, ctx)[0]]
    return items, entry


def _eval_data(node, env, ctx):
    text, mode = ctx.bodies.get(node[1], ("", "data"))
    if mode == "script":
        return _nested(text, ctx), env
    if mode == "expand":
        return _nested_in_words([text], ctx, env), env
    return [], env


def _eval_command(node, env, ctx):
    kind = node[0]
    if kind == "sub":
        return _eval_list(node[1], env, ctx)[0], env
    if kind == "brace":
        return _eval_list(node[1], env, ctx)
    handler = {
        "simple": _eval_simple,
        "for": _eval_for,
        "while": _eval_while,
        "if": _eval_if,
        "data": _eval_data,
    }.get(kind)
    if handler is None:
        raise _ParseError(kind)
    return handler(node, env, ctx)


def _nested(body: str, ctx, env=None) -> list:
    if ctx.depth >= _MAX_DEPTH:
        raise Unevaluable("shell nesting too deep to evaluate")
    return _program(body, ctx.depth + 1, env)


def _nested_in_words(words, ctx, env=None) -> list:
    items: list = []
    for token in words:
        if "$(" in token or "`" in token:
            items += _nested(
                token.replace("`", " ; ").replace("$(", " ; ").replace(")", " ; "),
                ctx, env,
            )
    return items


def _strip_redirects(words: list[str]) -> list[str]:
    out, skip = [], False
    for w in words:
        if skip:
            skip = False
            continue
        if w and set(w) <= set("<>&|") and set(w) & set("<>"):
            skip = True
            continue
        out.append(w)
    return out


def _simple_items(words, env, ctx) -> list:
    items = _nested_in_words(words, ctx, env)
    words = _strip_redirects(words)
    assigns, argv = _invocation([t.strip("`") for t in words if t.strip("`")])
    if not argv:
        return items
    head = Path(argv[0]).name
    if head in SHELLS and "-c" in argv[1:]:
        k = argv.index("-c", 1)
        if k + 1 < len(argv):
            items += _nested(argv[k + 1], ctx)
        return items
    if head == "eval":
        return items + _nested(" ".join(argv[1:]), ctx)
    items.append(("inv", assigns, argv, env))
    return items


def _flat_program(command: str, depth: int) -> list:
    ctx = _Ctx(depth, {}, _ALL)
    items: list = []
    looped = False
    for raw in _simple_commands(command):
        if raw and raw[0] in ("for", "while", "until", "select", "repeat", "foreach"):
            looped = True
        items += _simple_items(raw, {}, ctx)
    return [("loop", None, items)] if looped else items


def _program(command: str, depth: int = 0, env: dict | None = None) -> list:
    marked, bodies = _mark_heredocs(command)
    try:
        ast = _Parser(_lex(marked)).parse()
    except (ValueError, _ParseError):
        return _flat_program(command, depth)
    start = dict(env) if env is not None else {"HOME": (str(Path.home()),)}
    ctx = _Ctx(depth, bodies, _clobbered(marked, ast, start))
    start = {} if ctx.clobbered == _ALL else _havoc(start, ctx.clobbered)
    return _eval_list(ast, start, ctx)[0]


def _flatten(program: list) -> list[tuple[dict, list[str]]]:
    out: list[tuple[dict, list[str]]] = []
    for item in program:
        if item[0] == "inv":
            out.append((item[1], item[2]))
        else:
            out += _flatten(item[2])
    return out


def _invocations(command: str, depth: int = 0) -> list[tuple[dict, list[str]]]:
    return _flatten(_program(command, depth))


def _segments(command: str) -> list[list[str]]:
    return [argv for _, argv in _invocations(command)]


def _expand_dir_readings(value: str) -> list[str] | None:
    if not value.startswith("~"):
        return [value]
    try:
        expanded = str(Path(value).expanduser())
    except RuntimeError:
        return None
    return [expanded, value] if _LITERAL_TILDE else [expanded]


def _resolve_single_dir(base, value: str, is_cd: bool) -> list[Path] | None:
    if is_cd and os.environ.get("CDPATH") and not value.startswith(("/", "./", "../", "~")):
        return None
    readings = _expand_dir_readings(value)
    if readings is None:
        return None
    return [Path(r) if Path(r).is_absolute() else Path(base) / Path(r) for r in readings]


def _resolve_dirs(base, arg: str, env: dict, clobbered, is_cd: bool) -> list:
    """Every directory ``cd arg`` (or ``git -C arg``) from ``base`` can land in."""
    if base is UNKNOWN_DIR or arg == "-" or re.search(r"[*?\[]", arg):
        return [UNKNOWN_DIR]
    values = _expand(arg, env, clobbered) if ("$" in arg or "`" in arg) else [arg]
    if values is None:
        return [UNKNOWN_DIR]
    out: list = []
    for value in values:
        resolved = _resolve_single_dir(base, value, is_cd)
        if resolved is None:
            return [UNKNOWN_DIR]
        out.extend(resolved)
    return out
