#!/usr/bin/env python3
"""Make a TRUNCATED memory injection able to stop the session.

WHY THIS EXISTS
---------------
2026-09-07: plur_session_start returned 115,052 characters. That exceeded the
tool-result limit, so the harness spilled it to a file and handed back a
pointer. The model read 5,000 of those characters — 4% — and carried on as
though it had its memory. Four engrams forbidding what happened next were in
the 96% it skipped, including one literally titled DEMO MODE.

Nothing failed. PLUR recalled correctly, the harness truncated correctly, and
the model proceeded incorrectly — silently, because a pointer to a file reads
exactly like a result you already have.

This hook removes the silence. A truncated injection becomes a hard gate: no
tool runs except the ones needed to read the spilled file, until it is read.

MODES
-----
  mark   PostToolUse on mcp__plur__plur_session_start — detect the spill,
         record the path, arm the gate.
  check  PreToolUse '*' — refuse tools while the gate is armed.
  clear  PostToolUse on Read|Bash|Grep, and PostToolUseFailure on Read —
         disarm once the file is read.
         "Read" means every line of it, by the Read tool. Coverage is
         accumulated across Read calls (offset/limit ranges), because a spill
         file is usually too large for one Read. A mention of the path — an
         `ls`, a grep hit, a 10-line peek — does not count: until 2026-09-23
         any mention cleared the gate, which re-created the 4% read this hook
         exists to stop (DatacoreSpec/Guards.lean, `gate_clears_only_on_full_read`).

         A line counts only when the reply shows it to its end. Until
         2026-12-06 a requested line counted as read even when Read cut it
         short: on 2026-11-16 one line held 64 thousand characters, about 12
         thousand of them were never shown, and the gate lifted.

         Only what a reply SHOWS counts: a structured reply's `file.content`,
         or a plain-text reply's numbered lines that match the file. A reply
         of any other shape counts nothing (review, 2026-12-13: an empty or
         `file_unchanged` reply had credited every line asked for).

         A refused Read reaches only PostToolUseFailure. When a one-line
         `allow_large` Read of the spill is refused because the line is more
         than ANY Read can return, that line is counted (it can never be
         shown, and holding the gate on it would lock the session for good),
         and the model is told once that it could not be shown. When the
         refusal is only for want of room this turn, the refusal says so
         instead of repeating the `allow_large` advice (review, 2026-12-13).

         While armed, Bash is allowed only for a read-only command whose
         ONLY file operand is the spill file: cat / head / tail / sed -n /
         grep / wc / less on that path, with no redirection, pipe, `;`, `&&`,
         `||`, `&`, substitution or expansion. Anything else is denied, and
         the denial says how the gate clears (decision S2, 2026-09-23;
         DatacoreSpec/Guards.lean `armed_bash_reads_only_the_spill`). Until
         then Bash was allowed outright, so `curl` or `git push` ran while
         memory was truncated. A Bash read does not clear the gate: only the
         Read tool does, because only its line ranges are known.

FAIL-SAFE
---------
Every failure path exits 0 (allow). A guard that bricks a session on its own
bug is worse than the leak it prevents. Set DATACORE_SKIP_INJECTION_GUARD=1
to disable entirely.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hook_state import state_path
from file_utils import atomic_write_json
# Tools that must stay available so the spilled file can actually be read.
# Bash is not here: it passes only through `bash_reads_only(…)` below.
READERS = {"Read", "Grep", "Glob", "ToolSearch"}
SPILL_PAT = re.compile(
    r"(?:exceeds maximum allowed tokens|Output has been saved to)"
)
PATH_PAT = re.compile(r"(/[^\s\"']*tool-results/[^\s\"']+\.txt)")


def _state(sid: str) -> Path:
    return state_path("injection-gate", sid)


# ── Bash while armed (decision S2) ─────────────────────────────────────────
# Any of these anywhere in the command means it is not a plain single command:
# pipes, lists, background, redirection, substitution, expansion, newlines.
_SHELL_META = set("|;&<>`$\n\r(){}")
_NUM = re.compile(r"^[+-]?\d+$")
_SED_PRINT = re.compile(r"^(?:\d+|\$)(?:,(?:\d+|\$))?p$")


_HEAD_TAIL_OPT = re.compile(r"^(?:-[nc][+-]?\d+|-\d+)$")
_GREP_OPT = re.compile(r"^(?:-[ABCm]\d+|-[nicvwxFEoHhl]+)$")
_SIMPLE_FLAG_PATS = {
    "cat": re.compile(r"^-[nbsAvetE]+$"),
    "wc": re.compile(r"^-[lwcm]+$"),
    "less": re.compile(r"^-[NRS]+$"),
}


def _opts_sed(args: list[str]) -> tuple[bool, list[str]]:
    rest: list[str] = []
    sed_script = False
    for i, a in enumerate(args):
        if a == "-n":
            continue
        if a.startswith("-"):
            return False, []
        if not sed_script:
            if not _SED_PRINT.match(a) or "-n" not in args[:i]:
                return False, []
            sed_script = True
            continue
        rest.append(a)
    return (True, rest) if sed_script else (False, [])


def _opts_head_tail(args: list[str]) -> tuple[bool, list[str]]:
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-n", "-c"):
            if i + 1 >= len(args) or not _NUM.match(args[i + 1]):
                return False, []
            i += 2
            continue
        if _HEAD_TAIL_OPT.match(a):
            i += 1
            continue
        if a.startswith("-"):
            return False, []
        rest.append(a)
        i += 1
    return True, rest


def _opts_grep(args: list[str]) -> tuple[bool, list[str]]:
    rest: list[str] = []
    i = 0
    need_pattern = True
    while i < len(args):
        a = args[i]
        if a in ("-A", "-B", "-C", "-m"):
            if i + 1 >= len(args) or not args[i + 1].isdigit():
                return False, []
            i += 2
            continue
        if _GREP_OPT.match(a):
            i += 1
            continue
        if a.startswith("-"):
            return False, []
        if need_pattern:
            need_pattern = False
        else:
            rest.append(a)
        i += 1
    return (False, []) if need_pattern else (True, rest)


def _opts_flags(args: list[str], flag_pat: re.Pattern) -> tuple[bool, list[str]]:
    rest: list[str] = []
    for a in args:
        if flag_pat.match(a):
            continue
        if a.startswith("-"):
            return False, []
        rest.append(a)
    return True, rest


_OPT_PARSERS = {
    "sed": _opts_sed,
    "head": _opts_head_tail,
    "tail": _opts_head_tail,
    "grep": _opts_grep,
}


def _opts_ok(prog: str, args: list[str]) -> tuple[bool, list[str]]:
    """Consume the options `prog` may take; return (ok, the remaining operands)."""
    parser = _OPT_PARSERS.get(prog)
    if parser is not None:
        return parser(args)
    flag_pat = _SIMPLE_FLAG_PATS.get(prog)
    if flag_pat is not None:
        return _opts_flags(args, flag_pat)
    return True, list(args)


READ_ONLY_PROGS = ("cat", "head", "tail", "sed", "grep", "wc", "less")


def _split_plain_command(command: str) -> list[str] | None:
    """Split a single plain read-only command with no shell metacharacters."""
    if not isinstance(command, str) or _SHELL_META.intersection(command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or argv[0] not in READ_ONLY_PROGS:
        return None
    return argv


def bash_reads_only(command: str, spill: str) -> bool:
    """True iff `command` is one read-only program whose only file operand is
    the spill file. Anything unparseable is False (denied)."""
    if not spill:
        return False
    argv = _split_plain_command(command)
    if not argv:
        return False
    ok, operands = _opts_ok(argv[0], argv[1:])
    if not ok or len(operands) != 1:
        return False
    try:
        return os.path.realpath(operands[0]) == os.path.realpath(spill)
    except (OSError, ValueError):
        return False


def _load() -> dict:
    try:
        # UTF-8 whatever the locale: `_shown_ranges` compares this text with the file.
        return json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:
        return {}


def _text(obj) -> str:
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj)
    except Exception:
        return str(obj)


def mark(data: dict) -> None:
    resp = _text(data.get("tool_response", ""))
    if not SPILL_PAT.search(resp):
        return
    # Arm only on a spill file that exists. A normal result can QUOTE the spill
    # message: on 2026-11-14 an injected memory about the old overflow named
    # "<project>/tool-results/mcp-plur-plur_session_start-<ts>.txt", the guard
    # armed on it, and every tool stayed blocked waiting for a file that never was.
    for m in PATH_PAT.finditer(resp):
        if os.path.isfile(m.group(1)):
            atomic_write_json(_state(data.get("session_id", "")), {"path": m.group(1), "armed": True})
            return


def _deny_payload(st: dict, p: Path) -> dict:
    """Build the PreToolUse deny response while the memory gate is armed."""
    path = st.get("path", "the spilled injection file")
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "MEMORY INJECTION TRUNCATED — you do not have your memory yet.\n\n"
                f"plur_session_start spilled to:\n  {path}\n\n"
                "You have read only the pointer, not the payload. Engrams that "
                "constrain what you may SAY — client names, demo-mode redaction, "
                "credential handling — live in the middle of that file, not at its "
                "head or tail. Reading the first and last few KB is how a redaction "
                "rule gets skipped (2026-09-07).\n\n"
                "Read the complete file using the Read tool. If it is too large "
                "for one Read, page through it with offset/limit.\n\n"
                f"{_long_line_advice(st)}"
                f"{_unshown_note(st, p)}"
                f"{_missing_note(st)}"
                "This gate lifts automatically once every line of that file "
                "has been shown in full by the Read tool. Until then Bash runs only a "
                "read-only command on that one file (cat, head, tail, sed -n "
                "'N,Mp', grep, wc, less), with no pipe, redirection, `;`, `&&` "
                "or `||`. A Bash read does not lift the gate."
            ),
        }
    }


def _tool_allowed_while_armed(data: dict, spill_path: str) -> bool:
    """True when a tool call is permitted to inspect the spill file."""
    tool = data.get("tool_name")
    if tool in READERS:
        return True
    if tool == "Bash":
        ti = data.get("tool_input")
        cmd = ti.get("command") if isinstance(ti, dict) else None
        return bash_reads_only(cmd, spill_path)
    return False


def check(data: dict) -> None:
    p = _state(data.get("session_id", ""))
    if not p.exists():
        return
    try:
        st = json.loads(p.read_text())
    except Exception:
        return
    if not st.get("armed"):
        return
    if not os.path.isfile(st.get("path") or ""):
        # What the gate waits for cannot be read (gone, or never there). Reading
        # a missing file is an error, so `clear` never runs for it: lift here,
        # as `clear` does for a vanished file (FAIL-SAFE above).
        p.unlink(missing_ok=True)
        return
    if _tool_allowed_while_armed(data, st.get("path", "")):
        return
    print(json.dumps(_deny_payload(st, p)))
    sys.exit(0)


READ_DEFAULT_LIMIT = 2000   # lines the Read tool returns when no limit is given


def _covered(ranges: list, total: int) -> bool:
    """True when the union of 1-based inclusive [start, end] ranges covers
    every line 1..total."""
    reach = 0
    for start, end in sorted(ranges):
        if start > reach + 1:
            return False
        reach = max(reach, end)
    return reach >= total


def _ranges(st: dict) -> list:
    """The well-formed [start, end] ranges recorded so far."""
    covered = st.get("covered")
    return [r for r in (covered if isinstance(covered, list) else [])
            if isinstance(r, list) and len(r) == 2 and all(isinstance(n, int) for n in r)]


def _file_lines(path: str) -> list[str]:
    with open(path, "rb") as fh:
        raw = fh.read()
    # Read decodes a UTF-16 file by its byte-order mark; so does the guard (D8).
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        lines = raw.decode("utf-16", "replace").split("\n")
    else:
        lines = raw.decode("utf-8-sig", "replace").split("\n")
    return lines if lines[-1] else lines[:-1]


def _line_list(ns: list) -> str:
    return ("line " if len(ns) == 1 else "lines ") + ", ".join(str(n) for n in ns)


def _long_line_advice(st: dict) -> str:
    """How to read a line cut short -- unless the harness just refused exactly
    that for want of room this turn, when repeating it would loop the model."""
    n = st.get("no_room")
    if isinstance(n, int) and not isinstance(n, bool):
        return (f"Your allow_large Read of line {n} was refused only because there is no room "
                "left for large reads this turn (other large reads in the same turn share it). "
                "The line is not too large for a Read; asking again this turn is refused again. "
                "Read it in a later turn.\n\n")
    return ("A line too long for one Read is cut short (\"PARTIAL view\") or "
            "refused, and then does not count. To read the rest of it, Read "
            "that line alone with offset: <line number>, limit: 1, "
            "allow_large: true.\n\n")


def _told(p: Path) -> Path:
    """Marker that the unshown note was said. A separate file, so `check` never
    writes the gate's own state (a parallel `clear` that lifted the gate could
    otherwise see it re-created on old coverage)."""
    return Path(str(p) + ".told")


def _unshown_text(st: dict) -> str:
    ns = st.get("unshown")
    if not isinstance(ns, list) or not ns:
        return ""
    return (f"{_line_list(ns).capitalize()} could not be shown: more than any Read can return. "
            "They are counted as read; search them with Grep for specific content if you "
            "need what they hold.")


def _unshown_note(st: dict, p: Path) -> str:
    """Said once: lines counted because no Read can ever return them."""
    text = _unshown_text(st)
    if not text:
        return ""
    try:
        os.close(os.open(_told(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        return ""       # already said (or cannot be recorded: say nothing rather than repeat)
    return text + "\n\n"


def _lift(p: Path, st: dict, event: str) -> None:
    """Disarm; if a line was counted unshown and never said, say it now, once."""
    p.unlink(missing_ok=True)
    told = _told(p).exists()
    _told(p).unlink(missing_ok=True)
    text = _unshown_text(st)
    if text and not told:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": text + " The memory gate has lifted."}}))


def _missing_note(st: dict) -> str:
    """Which lines still hold the gate. Never raises: an exception in `check`
    would let the tool through."""
    try:
        total = len(_file_lines(st["path"]))
        gaps, reach = [], 0
        for start, end in sorted(_ranges(st)) + [[total + 1, total + 1]]:
            if start > reach + 1:
                gaps.append(f"line {start - 1}" if start == reach + 2 else f"lines {reach + 1}-{start - 1}")
            reach = max(reach, end)
        more = f" and {len(gaps) - 10} more" if len(gaps) > 10 else ""
        return f"Not yet shown in full: {', '.join(gaps[:10])}{more}.\n\n" if gaps else ""
    except Exception:
        return ""


# The harness's own refusal of a too-large Read: a plain-text reply that OPENS with
# its message ("File content (N tokens) exceeds…", "Error: result (…) exceeds…",
# optionally inside <tool_use_error>). Judged by the reply's shape, never by
# searching the file's text: on 2026-10-01 a spill quoted this very phrase (the
# memory note about the overflow) on line 4, every Read of that line was voided,
# and the gate could never lift.
_REFUSAL = re.compile(
    r"^\s*(?:<tool_use_error>\s*)?(?:Error:\s*)?"
    r"(?:File content|result)\s*\([^)\n]{0,80}\)\s*exceeds maximum allowed tokens")


def _read_was_refused(resp) -> bool:
    """True only for the harness's refusal. A structured Read result (a dict with
    the file's content) always read something, whatever that content says."""
    if isinstance(resp, dict):
        if isinstance(resp.get("file"), dict):
            return False
        resp = resp.get("error") or resp.get("content") or ""
        if not isinstance(resp, str):
            return False
    return isinstance(resp, str) and bool(_REFUSAL.match(resp))


# A plain-text Read reply numbers every line of the file ("     4\tthe line"), so
# a note the harness appends ("[Truncated: PARTIAL view ...") or a file that
# quotes one never passes for a line (the 2026-10-01 trap above).
_NUMBERED = re.compile(r"^\s*(\d+)[\t\u2192](.*)$")


def _runs(ns) -> list:
    out: list = []
    for n in ns:
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def _shown_text_ranges(resp: str, lines: list[str], start: int, end: int) -> list:
    """Ranges of numbered lines in a plain-text Read reply that match `lines`."""
    hits = set()
    for row in resp.split("\n"):
        m = _NUMBERED.match(row)
        if not m:
            continue
        lineno = int(m.group(1))
        if start <= lineno <= end and m.group(2).rstrip() == lines[lineno - 1].rstrip():
            hits.add(lineno)
    return _runs(sorted(hits))


def _shown_ranges(resp, lines: list[str], start: int, limit: int) -> list:
    """The ranges of requested lines this reply showed to their end. Only text
    the reply holds counts, never the request (D7)."""
    end = min(start + limit - 1, len(lines))
    if isinstance(resp, str):
        return _shown_text_ranges(resp, lines, start, end)
    if not (isinstance(resp, dict) and isinstance(resp.get("file"), dict)):
        return []       # {}, {"type": "text"}, a file_unchanged stub: no text shown
    content = resp["file"].get("content")
    if not isinstance(content, str):
        return []       # e.g. "file_unchanged": this reply showed no text
    shown = content.removeprefix("\ufeff").split("\n")[:limit]
    return _runs(n for n, (got, want) in enumerate(zip(shown, lines[start - 1:]), start)
                 if got.rstrip() == want.rstrip())


# PostToolUseFailure texts of a refused Read (Claude Code 2.1.346, 2026-12-13).
# The line is more than ANY Read returns -- it can never be shown:
_NO_READ_FITS = re.compile(
    r"^\s*(?:<tool_use_error>\s*)?(?:Error:\s*)?The requested line range contains over "
    r"([\d.]+)\s*([KMG]?B) of text, more than a read can return")
_UNIT = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9}
# ...or it would fit, but not in the room left for large reads this turn:
_NO_ROOM = "more than fits in the context you have left this turn"


def _refused_single_line(ti: dict) -> int | None:
    """Return the 1-based line number of an allow_large single-line Read, or None."""
    if ti.get("allow_large") is not True:
        return None
    try:
        n = max(1, int(ti.get("offset") or 1))
        if int(ti.get("limit") or 0) != 1:
            return None
    except (TypeError, ValueError):
        return None
    return n


def _record_unshown(p: Path, st: dict, lines: list[str], n: int, m: re.Match) -> None:
    """Count a line that exceeds what any Read can return, lifting if complete."""
    # The harness names the size it refused; a line smaller than that is not it.
    if len(lines[n - 1].encode("utf-8")) < float(m.group(1)) * _UNIT[m.group(2)]:
        return
    ranges = _ranges(st) + [[n, n]]
    raw_unshown = st.get("unshown")
    prior = {x for x in raw_unshown if isinstance(x, int)} if isinstance(raw_unshown, list) else set()
    st.update(covered=ranges, unshown=sorted(prior | {n}))
    if n not in prior:
        _told(p).unlink(missing_ok=True)    # a new line: say it (again) once
    if _covered(ranges, len(lines)):
        _lift(p, st, "PostToolUseFailure")
        return
    if st.get("no_room") == n:
        st.pop("no_room")
    atomic_write_json(p, st)


def _refused(p: Path, st: dict, target: str, ti: dict, err) -> None:
    """A Read of the spill that the harness refused (PostToolUseFailure)."""
    if not isinstance(err, str):
        return
    n = _refused_single_line(ti)
    if n is None:
        return
    try:
        lines = _file_lines(target)
    except OSError:
        p.unlink(missing_ok=True)       # FAIL-SAFE, as in `clear`
        return
    if n > len(lines):
        return
    m = _NO_READ_FITS.match(err)
    if m:
        _record_unshown(p, st, lines, n, m)
        return
    if _REFUSAL.match(err) and _NO_ROOM in err:
        st["no_room"] = n
        atomic_write_json(p, st)


def _load_clear_state(p: Path) -> tuple[dict, str] | None:
    """Load gate state for `clear`, unlinking corrupt or pathless state."""
    if not p.exists():
        return None
    try:
        st = json.loads(p.read_text())
    except Exception:
        p.unlink(missing_ok=True)
        return None
    target = st.get("path", "")
    if not target:
        p.unlink(missing_ok=True)
        return None
    return st, target


def _read_input_for_target(data: dict, target: str) -> dict | None:
    """Return tool_input iff `data` is a Read event targeting `target`."""
    if data.get("tool_name") != "Read":
        return None
    ti = data.get("tool_input")
    if not isinstance(ti, dict) or not isinstance(ti.get("file_path"), str):
        return None
    if os.path.realpath(ti["file_path"]) != os.path.realpath(target):
        return None
    return ti


def _read_window(ti: dict) -> tuple[int, int] | None:
    """Return (start, limit) for a Read call, or None when invalid."""
    try:
        start = max(1, int(ti.get("offset") or 1))
        limit = int(ti.get("limit") or READ_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        return None
    if limit < 1:
        return None
    return start, limit


def _apply_shown(p: Path, st: dict, total: int, shown: list) -> None:
    """Merge newly shown ranges into state, lifting the gate if all lines are covered."""
    ranges = _ranges(st) + shown
    if _covered(ranges, total):
        _lift(p, st, "PostToolUse")
        return
    if any(a <= st.get("no_room", 0) <= b for a, b in shown):
        st.pop("no_room")
    st["covered"] = ranges
    atomic_write_json(p, st)


def clear(data: dict) -> None:
    p = _state(data.get("session_id", ""))
    loaded = _load_clear_state(p)
    if loaded is None:
        return
    st, target = loaded
    ti = _read_input_for_target(data, target)
    if ti is None:
        return
    if data.get("hook_event_name") == "PostToolUseFailure":
        _refused(p, st, target, ti, data.get("error"))
        return      # a refused Read showed nothing
    if _read_was_refused(data.get("tool_response", "")):
        return      # the read itself was refused as too large: nothing was read
    try:
        lines = _file_lines(target)
    except OSError:
        # The file is gone, so the gate can never be satisfied. Fail-safe:
        # a guard that bricks a session on its own state is worse (docstring).
        p.unlink(missing_ok=True)
        return
    window = _read_window(ti)
    if window is None:
        return
    shown = _shown_ranges(data.get("tool_response", ""), lines, *window)
    _apply_shown(p, st, len(lines), shown)


def main() -> None:
    if os.environ.get("DATACORE_SKIP_INJECTION_GUARD") == "1":
        sys.exit(0)
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    data = _load()
    try:
        {"mark": mark, "check": check, "clear": clear}.get(mode, check)(data)
    except SystemExit:
        raise
    except Exception:
        # Never brick a session on this guard's own bug.
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
