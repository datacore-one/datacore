"""Shell lexing, heredoc marking, and recursive-descent AST parser."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from .policy import KEYWORDS, REMOTE_TOOLS, SEGMENT_RE, SHELLS, WRAPPERS

_DATA = "__restricted_hosts_guard_heredoc_{}__"
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(\\?)(['\"]?)([^\s'\"<>;&|()]+)\3")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPANSION_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_UNSUPPORTED_COMPOUNDS = frozenset({"case", "select", "function", "coproc", "repeat", "foreach"})


class _ParseError(Exception):
    """The command uses shell syntax this parser does not model."""


def _tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _is_assignment(token: str) -> bool:
    return re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token) is not None


def _invocation(tokens: list[str]) -> tuple[dict, list[str]]:
    """Return (env assignments, argv) of the command a segment actually runs."""
    assigns: dict[str, str] = {}
    i = 0
    while i < len(tokens) and (tokens[i] in KEYWORDS or _is_assignment(tokens[i])):
        if _is_assignment(tokens[i]):
            key, _, value = tokens[i].partition("=")
            assigns[key] = value
        i += 1
    argv = tokens[i:]
    if argv and Path(argv[0]).name in WRAPPERS:
        known = set(REMOTE_TOOLS) | {"git"} | SHELLS | {"eval"}
        for j in range(1, len(argv)):
            if _is_assignment(argv[j]):
                key, _, value = argv[j].partition("=")
                assigns[key] = value
                continue
            if Path(argv[j]).name in known:
                return assigns, argv[j:]
    return assigns, argv


def _simple_commands(command: str) -> list[list[str]]:
    """Split a command into simple commands, quote-aware with raw fallback."""
    text = command.replace("\\\n", " ").replace("\n", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return [_tokens(part) for part in SEGMENT_RE.split(command) if part.strip()]
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in ("{", "}") or (token and set(token) <= set(";&|()")):
            if current:
                segments.append(current)
            current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def _heredoc_mode(line: str, start: int, quoted: bool) -> str:
    """Return 'script', 'data', or 'expand' for a here-document body."""
    words = _tokens(line[:start])
    if any(Path(w).name in SHELLS | {"ssh", "eval", "source", "."} for w in words):
        return "script"
    return "data" if quoted else "expand"


def _mark_heredocs(command: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Replace each here-document body with a placeholder and record its mode."""
    out: list[str] = []
    bodies: dict[str, tuple[str, str]] = {}
    pending: list[tuple[bool, str, str]] = []
    body: list[str] = []

    def close(mode: str) -> None:
        key = _DATA.format(len(bodies))
        bodies[key] = ("\n".join(body), mode)
        out.append(key)
        body.clear()

    for line in command.split("\n"):
        if pending:
            strip, delim, mode = pending[0]
            if (line.lstrip("\t") if strip else line) == delim:
                pending.pop(0)
                close(mode)
                continue
            body.append(line)
            continue
        out.append(line)
        pending = [
            (m.group(1) == "-", m.group(4), _heredoc_mode(line, m.start(), bool(m.group(2) or m.group(3))))
            for m in _HEREDOC_RE.finditer(line)
        ]
    while pending:
        close(pending.pop(0)[2])
    return "\n".join(out), bodies


def _split_ops(token: str) -> list[str]:
    ops: list[str] = []
    i = 0
    while i < len(token):
        two = token[i:i + 2]
        if two in ("&&", "||", ";;", "|&"):
            ops.append(two)
            i += 2
        elif two in ("<(", ">("):
            ops.append("psub")
            i += 2
        elif token[i] in "<>":
            i += 1
        else:
            ops.append(token[i])
            i += 1
    return ops


def _lex(text: str) -> list[tuple[str, str]]:
    """Lex text into ('op', ...) and ('w', ...) tokens; raises ValueError on unbalanced quotes."""
    text = text.replace("\\\n", " ").replace("\n", " ; ")
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
    lex.whitespace_split = True
    out: list[tuple[str, str]] = []
    for token in lex:
        chars = set(token)
        if token and chars <= set(";&|()<>") and (chars & set("()") or not chars & set("<>")):
            out.extend(("op", op) for op in _split_ops(token))
        else:
            out.append(("w", token))
    return out


class _Parser:
    """Recursive descent parser over the subset of shell grammar modeled by the guard."""

    STOPS = frozenset({"do", "done", "then", "fi", "else", "elif", "}", "esac"})

    def __init__(self, toks: list[tuple[str, str]]):
        self.toks, self.i = toks, 0

    def peek(self) -> tuple[str | None, str | None]:
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def is_op(self, *ops: str) -> bool:
        kind, value = self.peek()
        return kind == "op" and value in ops

    def is_word(self, *words: str) -> bool:
        kind, value = self.peek()
        return kind == "w" and value in words

    def expect_word(self, word: str) -> None:
        if not self.is_word(word):
            raise _ParseError(f"expected {word}")
        self.i += 1

    def expect_close(self) -> None:
        if not self.is_op(")"):
            raise _ParseError("expected )")
        self.i += 1

    def skip_newlines(self) -> None:
        while self.is_op(";"):
            self.i += 1

    def parse(self):
        body = self.parse_list(frozenset())
        if self.peek()[0] is not None:
            raise _ParseError(f"unexpected {self.peek()[1]}")
        return body

    def _at_list_stop(self, stop_words, stop_op) -> bool:
        kind, value = self.peek()
        if kind is None or (kind == "op" and value == stop_op):
            return True
        return kind == "w" and (value in stop_words or value in self.STOPS)

    def parse_list(self, stop_words, stop_op=None):
        items = []
        while True:
            self.skip_newlines()
            if self._at_list_stop(stop_words, stop_op):
                return items
            start = self.i
            and_or = self.parse_and_or()
            if self.i == start:
                raise _ParseError("no progress")
            term = self._consume_list_term()
            items.append((and_or, term))

    def _consume_list_term(self) -> str:
        if self.is_op(";", "&"):
            term = self.peek()[1]
            self.i += 1
            return term
        if self.is_op(";;"):
            raise _ParseError("case")
        return ";"

    def parse_and_or(self):
        parts = [(None, self.parse_pipeline())]
        while self.is_op("&&", "||"):
            op = self.peek()[1]
            self.i += 1
            self.skip_newlines()
            parts.append((op, self.parse_pipeline()))
        return parts

    def parse_pipeline(self):
        if self.is_word("!"):
            self.i += 1
        cmds = [self.parse_command()]
        while self.is_op("|", "|&"):
            self.i += 1
            self.skip_newlines()
            cmds.append(self.parse_command())
        return cmds

    def trailing(self) -> None:
        while self.peek()[0] == "w" and self.peek()[1] not in self.STOPS:
            self.i += 1

    def _parse_subshell(self):
        self.i += 1
        body = self.parse_list(frozenset(), ")")
        self.expect_close()
        self.trailing()
        return ("sub", body)

    def _parse_brace(self):
        self.i += 1
        body = self.parse_list(frozenset({"}"}))
        self.expect_word("}")
        self.trailing()
        return ("brace", body)

    def _parse_for(self):
        self.i += 1
        kind, var = self.peek()
        if kind != "w" or not _NAME_RE.fullmatch(var or ""):
            raise _ParseError("for")
        self.i += 1
        words, subs = None, []
        if self.is_word("in"):
            self.i += 1
            words, subs = self.collect_words()
        self.skip_newlines()
        self.expect_word("do")
        body = self.parse_list(frozenset({"done"}))
        self.expect_word("done")
        self.trailing()
        return ("for", var, words, subs, body)

    def _parse_while(self):
        self.i += 1
        cond = self.parse_list(frozenset({"do"}))
        self.expect_word("do")
        body = self.parse_list(frozenset({"done"}))
        self.expect_word("done")
        self.trailing()
        return ("while", cond, body)

    def _parse_if(self):
        self.i += 1
        parts = [self.parse_list(frozenset({"then"}))]
        self.expect_word("then")
        parts.append(self.parse_list(frozenset({"elif", "else", "fi"})))
        while self.is_word("elif"):
            self.i += 1
            parts.append(self.parse_list(frozenset({"then"})))
            self.expect_word("then")
            parts.append(self.parse_list(frozenset({"elif", "else", "fi"})))
        if self.is_word("else"):
            self.i += 1
            parts.append(self.parse_list(frozenset({"fi"})))
        self.expect_word("fi")
        self.trailing()
        return ("if", parts)

    def parse_command(self):
        kind, value = self.peek()
        if kind == "op" and value == "(":
            return self._parse_subshell()
        if kind != "w":
            raise _ParseError(f"unexpected {value}")
        compound = {
            "{": self._parse_brace,
            "for": self._parse_for,
            "while": self._parse_while,
            "until": self._parse_while,
            "if": self._parse_if,
        }.get(value)
        if compound is not None:
            return compound()
        if value in _UNSUPPORTED_COMPOUNDS:
            raise _ParseError(value)
        if value.startswith(_DATA.format("")[:-2]):
            self.i += 1
            return ("data", value)
        words, subs = self.collect_words()
        return ("simple", words, subs)

    def collect_words(self):
        words, subs = [], []
        while True:
            kind, value = self.peek()
            if kind == "w":
                self.i += 1
                words.append(value)
                if value.endswith("$") and self.is_op("("):
                    self.i += 1
                    subs.append(self.parse_list(frozenset(), ")"))
                    self.expect_close()
                continue
            if kind == "op" and value == "psub":
                self.i += 1
                subs.append(self.parse_list(frozenset(), ")"))
                self.expect_close()
                continue
            if kind == "op" and value == "(":
                raise _ParseError("function definition or array")
            return words, subs


def _child_lists(node) -> list:
    kind = node[0]
    if kind in ("sub", "brace"):
        return [node[1]]
    if kind == "for":
        return [*node[3], node[4]]
    if kind == "while":
        return [node[1], node[2]]
    if kind == "if":
        return list(node[1])
    if kind == "simple":
        return list(node[2])
    return []


def _walk_ast(lst, visit) -> None:
    """Call visit(node) on every command node in a parsed list, depth first."""
    for and_or, _ in lst:
        for _, pipeline in and_or:
            for node in pipeline:
                visit(node)
                for child in _child_lists(node):
                    _walk_ast(child, visit)


def _standalone(node) -> bool:
    """A simple command that only assigns (``W=/x``, ``A=1 B=2``)."""
    return node[0] == "simple" and bool(node[1]) and all(_is_assignment(w) for w in node[1])


def _bound(lst) -> set[str]:
    """Every variable a parsed list can bind in the forms the parser reads."""
    names: set[str] = set()

    def visit(node) -> None:
        if _standalone(node):
            names.update(w.partition("=")[0] for w in node[1])
        elif node[0] == "for":
            names.add(node[1])

    _walk_ast(lst, visit)
    return names
