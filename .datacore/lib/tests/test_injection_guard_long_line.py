"""The injection gate counts what a Read SHOWED, not which lines it was asked for.

2026-11-16: a spill of 510 lines held its memory text on one line of about 64
thousand characters. Read showed the file's first 51,618 characters and said the
view was partial; a second Read took lines 5-510. Every line had then been "read"
once, the gate lifted, and the last 13 memory notes had never been shown.

The hook is driven with synthetic payloads, as Claude Code sends them.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
GUARD = LIB / "hooks" / "injection_integrity_guard.py"

TOTAL = 510
LONG = 4                    # the line that holds the memory text
SHOWN_CHARS = 51_618        # what one Read showed of the real file
NOTICE = ("[Truncated: PARTIAL view — {path}: showing the first 51618 of 86000 characters "
          "(31568 tokens, cap 25000); this file has very long lines and cannot be paginated by line.]")


class Gate:
    def __init__(self, tmp_path: Path):
        self.state = (tmp_path / "state").resolve()
        self.state.mkdir(mode=0o700)
        self.spill = (tmp_path / "tool-results" / "spill.txt").resolve()
        self.spill.parent.mkdir()
        memory = " ".join(f"[ENG-{i:04d}] nöte" for i in range(3800))
        assert len(memory) > SHOWN_CHARS
        self.lines = [f"line {n}" for n in range(1, TOTAL + 1)]
        self.lines[LONG - 1] = memory
        self.spill.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self.call("mark", tool_name="mcp__plur__plur_session_start",
                  tool_response=f"Output has been saved to {self.spill}")
        assert self.armed(), "precondition: the spill armed the gate"

    def call(self, mode: str, **payload) -> str:
        env = {**os.environ, "PYTHONPATH": str(LIB), "DATACORE_STATE": str(self.state)}
        env.pop("DATACORE_SKIP_INJECTION_GUARD", None)
        r = subprocess.run([sys.executable, str(GUARD), mode],
                           input=json.dumps({"session_id": "s", **payload}, ensure_ascii=False),
                           encoding="utf-8", capture_output=True, env=env, timeout=30)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def reason(self) -> str:
        out = self.call("check", tool_name="WebFetch", tool_input={})
        return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else ""

    def armed(self) -> bool:
        return bool(self.reason())

    def text(self, offset: int = 1, limit: int = TOTAL) -> str:
        return "\n".join(self.lines[offset - 1:offset - 1 + limit])

    def read(self, response, **ranges) -> None:
        self.call("clear", tool_name="Read", tool_response=response,
                  tool_input={"file_path": str(self.spill), **ranges})

    def reply(self, content: str, start: int = 1) -> dict:
        return {"type": "text", "file": {"filePath": str(self.spill), "content": content,
                                         "numLines": content.count("\n") + 1,
                                         "startLine": start, "totalLines": TOTAL}}

    def read_shown(self, offset: int, limit: int, **extra) -> None:
        self.read(self.reply(self.text(offset, limit), offset), offset=offset, limit=limit, **extra)


@pytest.fixture
def gate(tmp_path):
    return Gate(tmp_path)


def test_a_long_line_cut_short_keeps_the_gate_until_the_rest_is_shown(gate):
    gate.read(gate.reply(gate.text()[:SHOWN_CHARS]))      # whole file asked, cut inside line 4
    gate.read_shown(5, TOTAL - 4)                         # every line now read once
    assert gate.armed(), "the end of line 4 was never shown"
    gate.read_shown(LONG, 1, allow_large=True)
    assert not gate.armed(), "every line was shown in full, the gate must lift"


def test_the_message_says_how_to_read_the_rest_of_a_long_line(gate):
    gate.read(gate.reply(gate.text()[:SHOWN_CHARS]))
    gate.read_shown(5, TOTAL - 4)
    reason = gate.reason()
    assert "Not yet shown in full: line 4." in reason
    assert "allow_large: true" in reason and "limit: 1" in reason


def test_a_notice_appended_to_the_cut_text_does_not_count_as_the_line(gate):
    gate.read(gate.reply(gate.text()[:SHOWN_CHARS] + "\n\n" + NOTICE.format(path=gate.spill)))
    gate.read_shown(5, TOTAL - 4)
    assert gate.armed()


def test_a_line_shortened_in_the_middle_of_a_reply_does_not_count(gate):
    shown = list(gate.lines)
    shown[LONG - 1] = shown[LONG - 1][:2000] + "... [truncated]"
    gate.read(gate.reply("\n".join(shown)))
    assert "Not yet shown in full: line 4." in gate.reason()


def test_a_plain_text_partial_view_counts_for_nothing(gate):
    gate.read("     1\tline 1\n     4\t[ENG-0000] n\n\n" + NOTICE.format(path=gate.spill))
    gate.read_shown(5, TOTAL - 4)
    assert gate.armed()


def test_a_plain_text_reply_whose_file_quotes_the_notice_still_counts(gate):
    """The file's own lines carry a line number, so a quote never opens a line."""
    gate.lines[1] = NOTICE.format(path="x")
    gate.spill.write_text("\n".join(gate.lines) + "\n", encoding="utf-8")
    gate.read("".join(f"{n:6d}\t{line}\n" for n, line in enumerate(gate.lines, 1)))
    assert not gate.armed()


def test_an_unchanged_stub_shows_nothing(gate):
    gate.read({"type": "file_unchanged", "file": {"filePath": str(gate.spill)}})
    assert gate.armed()


def test_crlf_and_a_byte_order_mark_do_not_hold_the_gate(gate):
    gate.spill.write_bytes(b"\xef\xbb\xbf" + "\r\n".join(gate.lines).encode("utf-8"))
    gate.read_shown(1, TOTAL, allow_large=True)
    assert not gate.armed()


def test_damaged_coverage_state_never_lifts_the_gate(gate):
    gate.read_shown(5, 10)
    state = next(p for p in gate.state.rglob("*") if p.is_file() and "covered" in p.read_text())
    state.write_text(json.dumps({**json.loads(state.read_text()), "covered": [["x", None], 7]}))
    assert gate.armed()



# ── D7 (review 2026-12-13): only what a reply SHOWS counts, whatever its shape ──
@pytest.mark.parametrize("response", ["", {}, {"type": "text"}, "(no content)", "...",
                                      {"type": "file_unchanged", "filePath": "x"},
                                      {"type": "text", "content": "line 1\nline 2"}])
def test_a_reply_that_shows_no_numbered_file_lines_counts_nothing(tmp_path, response):
    g = Gate(tmp_path)
    g.spill.write_text("".join(f"line {n}\n" for n in range(1, 11)), encoding="utf-8")
    g.read(response)                                    # file_path only: the Read default, 2000 lines
    assert g.armed(), f"{response!r} showed nothing and lifted the gate"


def test_plain_text_counts_only_numbered_lines_that_match_the_file(tmp_path):
    g = Gate(tmp_path)
    g.spill.write_text("".join(f"line {n}\n" for n in range(1, 11)), encoding="utf-8")
    g.read("     1\tline 1\n     2\tsomething else\n" + "".join(f"{n:6d}\tline {n}\n" for n in range(3, 11)))
    assert "Not yet shown in full: line 2." in g.reason()
    g.read("     2\tline 2\n", offset=2, limit=1)
    assert not g.armed()


def test_a_numbered_line_outside_the_requested_range_does_not_count(tmp_path):
    g = Gate(tmp_path)
    g.spill.write_text("".join(f"line {n}\n" for n in range(1, 11)), encoding="utf-8")
    g.read("".join(f"{n:6d}\tline {n}\n" for n in range(1, 11)), offset=1, limit=3)
    assert "Not yet shown in full: lines 4-10." in g.reason()


# ── D8: a spill saved as UTF-16 (with its byte-order mark) can lift the gate ──
@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_a_utf16_spill_lifts_after_a_full_read(tmp_path, codec):
    g = Gate(tmp_path)
    bom = b"\xff\xfe" if codec.endswith("le") else b"\xfe\xff"
    g.spill.write_bytes(bom + "one\ntwo\nthree\nfour\n".encode(codec))
    g.read({"type": "text", "file": {"filePath": str(g.spill), "content": "one\ntwo\nthree\nfour\n",
                                     "numLines": 5, "startLine": 1, "totalLines": 5}})
    assert not g.armed()


# ── D6: a line no Read can return, and a Read refused only for want of room ──
# PostToolUseFailure payloads as Claude Code 2.1.346 sent them (captured 2026-12-13,
# review scratchpad readcap/cap/000-fail.json and readcap/cap2/003-fail.json).
TOO_BIG = ("The requested line range contains over 3.1MB of text, more than a read can return. Use a smaller "
           "limit — or, if a single line is this large, no limit will fit it: search for specific content "
           "instead. Even with allow_large, this is more than fits in the context you have left this turn "
           "(other large reads in the same turn share that room).")
NO_ROOM = ("File content (81010 tokens) exceeds maximum allowed tokens (64770). Use offset and limit parameters "
           "to read specific portions of the file, or search for specific content instead of reading the whole "
           "file. Even with allow_large, this is more than fits in the context you have left this turn (other "
           "large reads in the same turn share that room).")


class HugeGate(Gate):
    """Ten lines; line 2 is 3.3 MB, more than any Read returns."""

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.lines = [f"line {n}" for n in range(1, 11)]
        self.lines[1] = "x" * 3_300_000
        self.spill.write_text("\n".join(self.lines) + "\n", encoding="utf-8")

    def fail(self, error: str, event: str = "PostToolUseFailure", **ti) -> str:
        return self.call("clear", hook_event_name=event, tool_name="Read",
                         tool_input={"file_path": str(self.spill), **ti}, error=error, is_interrupt=False)


@pytest.fixture
def huge(tmp_path):
    return HugeGate(tmp_path)


def test_a_line_no_read_can_return_is_counted_and_said_once(huge):
    huge.read_shown(1, 1)
    huge.read_shown(3, 8)
    assert "Not yet shown in full: line 2." in huge.reason()
    out = huge.fail(TOO_BIG, offset=2, limit=1, allow_large=True)
    assert not huge.armed(), "the line can never be shown; the gate must not hold the session forever"
    note = json.loads(out)["hookSpecificOutput"]
    assert note["hookEventName"] == "PostToolUseFailure"
    assert "line 2 " in note["additionalContext"].lower() and "could not be shown" in note["additionalContext"]


def test_while_still_armed_the_next_refusal_says_it_once(huge):
    huge.read_shown(1, 1)
    out = huge.fail(TOO_BIG, offset=2, limit=1, allow_large=True)
    assert out == "", "still armed: the note goes in the next refusal, not twice"
    first = huge.reason()
    assert "line 2 could not be shown" in first.lower(), first
    assert "Not yet shown in full: lines 3-10." in first
    assert "could not be shown" not in huge.reason(), "said once"


@pytest.mark.parametrize("ti", [dict(offset=2, limit=1), dict(offset=2, limit=2, allow_large=True),
                                dict(offset=1, limit=1, allow_large=True)])
def test_the_refusal_counts_only_for_a_one_line_allow_large_read_of_that_line(huge, ti):
    huge.read_shown(1, 1) if ti["offset"] != 1 else None
    huge.read_shown(3, 8)
    huge.fail(TOO_BIG, **ti)
    assert huge.armed(), ti


def test_the_refusal_counts_only_on_the_failure_event(huge):
    huge.read_shown(1, 1)
    huge.read_shown(3, 8)
    huge.call("clear", hook_event_name="PostToolUse", tool_name="Read", tool_response=TOO_BIG,
              tool_input={"file_path": str(huge.spill), "offset": 2, "limit": 1, "allow_large": True})
    assert huge.armed()


def test_a_too_big_refusal_about_a_short_line_counts_nothing(gate):
    """The harness names the size; a line far smaller than that was not the one refused."""
    gate.read_shown(1, LONG - 1)
    gate.read_shown(LONG + 1, TOTAL - LONG)
    gate.call("clear", hook_event_name="PostToolUseFailure", tool_name="Read", error=TOO_BIG,
              tool_input={"file_path": str(gate.spill), "offset": LONG, "limit": 1, "allow_large": True})
    assert "Not yet shown in full: line 4." in gate.reason()


def test_a_read_refused_only_for_want_of_room_says_so_instead_of_the_allow_large_advice(gate):
    gate.read(gate.reply(gate.text()[:SHOWN_CHARS]))
    gate.read_shown(5, TOTAL - 4)
    gate.call("clear", hook_event_name="PostToolUseFailure", tool_name="Read", error=NO_ROOM,
              tool_input={"file_path": str(gate.spill), "offset": LONG, "limit": 1, "allow_large": True})
    reason = gate.reason()
    assert gate.armed() and "Not yet shown in full: line 4." in reason
    assert "no room" in reason and "this turn" in reason, reason
    assert "allow_large: true" not in reason, "repeating the advice the harness just refused loops the model"
    gate.read_shown(LONG, 1, allow_large=True)
    assert not gate.armed()


def test_the_clear_step_is_registered_for_failed_reads():
    import yaml
    reg = yaml.safe_load((LIB.parent / "registry" / "hooks.yaml").read_text())["claude_code"]
    assert any(h.get("matcher") == "Read" and "injection_integrity_guard.py clear" in h.get("command", "")
               for h in reg.get("PostToolUseFailure", [])), "a refused Read never reaches PostToolUse"
    dev_hooks = LIB.parent / "modules" / "dev" / "lib" / "hooks"
    if (dev_hooks / "install_redaction_guards.py").is_file():
        sys.path.insert(0, str(dev_hooks))
        import install_redaction_guards as inst
        assert any(w[1] == "PostToolUseFailure" and w[2] == "Read" and w[3].endswith(" clear")
                   for w in inst.wiring_for(LIB / "hooks"))


def test_the_note_is_said_even_when_a_later_read_lifts_the_gate(huge):
    """Review round 3: the refusal came first, then ordinary Reads completed the coverage; no tool was ever refused,
    so the note was never said. The Read that lifts the gate carries it."""
    huge.fail(TOO_BIG, offset=2, limit=1, allow_large=True)
    huge.read_shown(1, 1)
    out = huge.call("clear", tool_name="Read", hook_event_name="PostToolUse",
                    tool_response=huge.reply(huge.text(3, 8), 3),
                    tool_input={"file_path": str(huge.spill), "offset": 3, "limit": 8})
    assert not huge.armed()
    note = json.loads(out)["hookSpecificOutput"]
    assert note["hookEventName"] == "PostToolUse" and "line 2 could not be shown" in note["additionalContext"].lower()


def test_the_check_step_never_rewrites_the_gate_state(huge):
    """Review round 3: check wrote the state file to record that it had said the note; a clear running in parallel
    that lifted the gate could see it re-created and re-armed on old coverage."""
    huge.read_shown(1, 1)
    huge.fail(TOO_BIG, offset=2, limit=1, allow_large=True)
    state = next(p for p in huge.state.rglob("*") if p.is_file() and "covered" in p.read_text())
    before = state.read_bytes()
    assert "could not be shown" in huge.reason()
    assert state.read_bytes() == before, "check wrote the gate's state"
    assert "could not be shown" not in huge.reason(), "still said once"
