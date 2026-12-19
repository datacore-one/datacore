"""Antigravity transcript archiving & wrap_up_mechanics integration tests."""
import json
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import session_archive  # noqa: E402
import wrap_up_mechanics  # noqa: E402


def _write_ag_transcript(brain_dir: Path, sid: str, root: Path) -> Path:
    tpath = brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    journal_path = str(root / "5-plur" / "journal" / "2026-12-06.md")
    records = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-06T11:00:00Z",
            "content": "<USER_REQUEST>\nAudit PLUR evals\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nfoo\n</ADDITIONAL_METADATA>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-06T11:00:10Z",
            "input_tokens": 1000,
            "cache_read_tokens": 200,
            "output_tokens": 150,
            "tool_calls": [
                {
                    "name": "edit_file",
                    "args": {"Path": json.dumps(journal_path), "Replacement": json.dumps("ok")},
                },
                {
                    "name": "invoke_subagent",
                    "args": {"Role": json.dumps("Security Auditor"), "TypeName": json.dumps("self")},
                },
            ],
        },
        {
            "step_index": 2,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "created_at": "2026-12-06T12:00:00Z",
            "input_tokens": 500,
            "cache_read_tokens": 100,
            "output_tokens": 50,
            "content": "# Resuming",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-06T12:05:00Z",
            "input_tokens": 400,
            "cache_read_tokens": 50,
            "output_tokens": 100,
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("python3 .datacore/lib/wrap_up_mechanics.py preflight")
                    },
                }
            ],
        },
    ]
    tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return tpath


def test_session_archive_reads_and_archives_antigravity_transcript(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    (root / "5-plur" / "journal").mkdir(parents=True)
    brain = tmp_path / "ag-brain"
    sid = "ag-conv-1234"
    tpath = _write_ag_transcript(brain, sid, root)

    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setattr(session_archive, "DATACORE_ROOT", root)
    monkeypatch.setattr(session_archive, "PROJECTS_DIR", tmp_path / "no-claude")
    monkeypatch.setattr(session_archive, "ANTIGRAVITY_BRAIN_DIRS", (brain,))
    monkeypatch.setattr(session_archive, "ARCHIVE_DIR", root / ".datacore" / "state" / "sessions" / "archive")
    monkeypatch.setattr(session_archive, "STATE_DIR", root / ".datacore" / "state" / "sessions")

    assert session_archive.find_transcript(sid) == tpath
    res = session_archive.archive(sid)
    assert res["status"] == "archived"
    assert res["turns"] == 2
    assert res["output_tokens"] == 300

    meta = json.loads((Path(res["path"]) / "meta.json").read_text())
    assert meta["first_prompt"] == "Audit PLUR evals"
    assert meta["user_turns"] == 1
    assert meta["compactions"] == 1
    assert meta["wrapped"] is True
    assert meta["tokens"]["input_tokens"] == 1900
    assert meta["tokens"]["cache_read_input_tokens"] == 350
    assert meta["tokens"]["output_tokens"] == 300
    assert meta["agents_spawned"] == {"Security Auditor": 1}
    assert str(root / "5-plur" / "journal" / "2026-12-06.md") in meta["files_modified"]
    assert meta["spaces_touched"] == ["5-plur"]

    # Backfill discovers Antigravity transcripts too.
    rows = session_archive.backfill(days=7, status="backfilled")
    assert any(r["session_id"] == sid and r["status"] == "archived" for r in rows)


def test_wrap_up_mechanics_meta_and_harness_for_antigravity(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    (root / "5-plur" / "journal").mkdir(parents=True)
    brain = tmp_path / "ag-brain"
    sid = "ag-conv-5678"
    _write_ag_transcript(brain, sid, root)

    archive_dir = root / ".datacore" / "state" / "sessions" / "archive"
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setattr(session_archive, "DATACORE_ROOT", root)
    monkeypatch.setattr(session_archive, "PROJECTS_DIR", tmp_path / "no-claude")
    monkeypatch.setattr(session_archive, "ANTIGRAVITY_BRAIN_DIRS", (brain,))
    monkeypatch.setattr(session_archive, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(session_archive, "STATE_DIR", root / ".datacore" / "state" / "sessions")

    monkeypatch.setattr(wrap_up_mechanics, "DATACORE_ROOT", root)
    monkeypatch.setattr(wrap_up_mechanics, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(wrap_up_mechanics, "STEP_STATE_DIR", root / ".datacore" / "state" / "wrap_up")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("DATACORE_SESSION_ID", sid)

    assert wrap_up_mechanics.detect_harness() == "antigravity"
    assert wrap_up_mechanics.has_archivable_transcript(sid) is True

    # Before archiving, meta tells you to run preflight (not n/a).
    before = wrap_up_mechanics.cmd_meta()
    assert not before.get("not_applicable")
    assert "preflight" in before["error"]

    # After archiving, meta returns real counts and session_files reads files_modified.
    session_archive.archive(sid)
    after = wrap_up_mechanics.cmd_meta()
    assert after["turns"] == 2
    assert after["output_tokens"] == 300
    assert after["compactions"] == 1

    files, err = wrap_up_mechanics.session_files()
    assert err is None
    assert str(root / "5-plur" / "journal" / "2026-12-06.md") in files

    # A harness with no transcript still gets not_applicable cleanly.
    monkeypatch.setenv("DATACORE_SESSION_ID", "codex-no-transcript-999")
    assert wrap_up_mechanics.detect_harness() == "other"
    other_meta = wrap_up_mechanics.cmd_meta()
    assert other_meta.get("not_applicable") is True
