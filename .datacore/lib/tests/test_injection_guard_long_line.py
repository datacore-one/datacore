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
    gate.read("     1\tline 1\n     2\t" + NOTICE.format(path="x") + "\n")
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
