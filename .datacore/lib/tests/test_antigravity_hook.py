"""Antigravity hook bridge: Datacore's guards must hold under Antigravity's camelCase payloads.

Antigravity sends PreToolUse events with camelCase keys (`hookEventName`,
`toolCall.name`, `toolCall.args.CommandLine` / `Path` / `Content` / `Replacement`
/ `Edits` / `ReplacementChunks`) and blocks on `{"decision": "deny", "reason": ...}`.

Each test copies the bridge and the REAL guard scripts into a temporary tree
whose restricted list is TEST-NET-3 (203.0.113.0/24, reserved for documentation).
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
HOOK = LIB.parent / "adapters" / "antigravity" / "hook.py"
WRONG_DAY = "* TODO x\nSCHEDULED: <2026-09-24 " + "Mon>\n"   # 2026-09-24 is a Thursday


@pytest.fixture
def hook(tmp_path):
    dc = tmp_path / ".datacore"
    (dc / "adapters" / "antigravity").mkdir(parents=True)
    (dc / "lib" / "hooks").mkdir(parents=True)
    shutil.copy(HOOK, dc / "adapters" / "antigravity" / "hook.py")
    for name in ("org_date_prewrite.py", "restricted_hosts_guard.py"):
        shutil.copy(LIB / "hooks" / name, dc / "lib" / "hooks" / name)
    shutil.copy(LIB / "date_utils.py", dc / "lib" / "date_utils.py")
    (dc / "lib" / "hooks" / "restricted_hosts.json").write_text(
        json.dumps({"hosts": [], "networks": ["203.0.113."], "note": "Test range is off-limits."})
    )

    def run(payload):
        data = payload if isinstance(payload, str) else json.dumps(payload)
        r = subprocess.run(
            [sys.executable, str(dc / "adapters" / "antigravity" / "hook.py")],
            input=data,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = r.stdout.strip()
        return r.returncode, (json.loads(out) if out else None)

    return run


def test_run_command_to_restricted_host_is_denied(hook):
    rc, out = hook(
        {
            "hookEventName": "PreToolUse",
            "cwd": "/tmp",
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "ssh root@203.0.113.7 uptime"},
            },
        }
    )
    assert rc == 0 and out["decision"] == "deny"
    assert "off-limits" in out["reason"]


def test_wrong_weekday_in_write_file_is_denied(hook):
    rc, out = hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": "/tmp/x/inbox.org", "Content": WRONG_DAY},
            },
        }
    )
    assert rc == 0 and out["decision"] == "deny"
    assert "Thu" in out["reason"]


def test_wrong_weekday_in_edit_file_edits_array_is_denied(hook):
    rc, out = hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": "/tmp/x/inbox.org",
                    "Edits": [{"Target": "old", "Replacement": WRONG_DAY}],
                },
            },
        }
    )
    assert rc == 0 and out["decision"] == "deny"
    assert "Thu" in out["reason"]


def test_wrong_weekday_in_multi_replace_is_denied(hook):
    rc, out = hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "multi_replace_file_content",
                "args": {
                    "TargetFile": "/tmp/x/notes.md",
                    "ReplacementChunks": [
                        {"TargetContent": "a", "ReplacementContent": WRONG_DAY}
                    ],
                },
            },
        }
    )
    assert rc == 0 and out["decision"] == "deny"
    assert "Thu" in out["reason"]


def test_benign_calls_say_nothing(hook):
    assert hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la"}},
        }
    ) == (0, None)
    assert hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "write_file", "args": {"Path": "/tmp/a.md", "Content": "hello"}},
        }
    ) == (0, None)
    assert hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "datacore_status"}},
        }
    ) == (0, None)


def test_malformed_input_never_blocks_or_crashes(hook):
    assert hook("not json") == (0, None)
    assert hook([1, 2]) == (0, None)


def test_unreadable_shell_event_is_refused(hook):
    rc, out = hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": None}},
        }
    )
    assert rc == 0 and out["decision"] == "deny"


def test_every_event_is_audited_without_its_content(hook, tmp_path):
    hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la /secret-dir"}},
        }
    )
    hook(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ssh root@203.0.113.7"}},
        }
    )
    log = tmp_path / ".datacore" / "state" / "antigravity-hook.log"
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(e["event"], e["tool"], e["kind"], e["decision"]) for e in entries] == [
        ("PreToolUse", "run_command", "shell", "allow"),
        ("PreToolUse", "run_command", "shell", "deny"),
    ]
    assert "secret-dir" not in log.read_text()
