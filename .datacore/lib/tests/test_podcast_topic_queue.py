"""Daily topic podcasts (owner, 2026-12-06): /tomorrow and /wrap-up recommend
tomorrow's podcast topics and queue them; Winston's 05:30 research run builds
every queued topic file dated today or earlier.

Done when: on a morning after /tomorrow or /wrap-up queued topics, a notebook
with completed audio exists for each topic and the owner got the links.
"""
from pathlib import Path
import importlib.util
import sys
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[3]
QUEUE = "0-personal/content/podcasts/queue/"


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_tomorrow_has_a_podcast_topic_step_that_writes_the_queue():
    text = _read(".datacore/commands/tomorrow.md")
    assert "### 9b. Tomorrow's Podcast Topics" in text
    step = text.split("### 9b. Tomorrow's Podcast Topics", 1)[1].split("\n### ", 1)[0]
    assert QUEUE in step and "-topics.json" in step
    assert "topic_podcasts.py" in step  # the queue file is that runner's input format


def test_wrap_up_recommends_podcast_topics_into_the_same_queue():
    text = _read(".datacore/commands/wrap-up.md")
    assert "Tomorrow's podcast topics" in text
    assert QUEUE in text


def test_morning_research_run_builds_the_queue():
    text = _read(".datacore/modules/chief-of-staff/server/lib/cos_research.sh")
    assert "PQ=0-personal/content/podcasts/queue" in text
    assert "topic_podcasts.py" in text


def test_daily_news_tasks_use_a_valid_org_tag():
    # A hyphen voids every tag on the heading, and the commit check then refuses
    # the autosave: Winston's personal space stopped syncing (2026-12-01..06).
    text = _read(".datacore/modules/research/lib/research_orchestrator.py")
    assert ":daily-news:" not in text
    assert ":daily_news:research:" in text


def test_pipeline_finds_the_documented_venv_client(tmp_path, monkeypatch):
    venv_bin = tmp_path / ".local/share/notebooklm-venv/bin"
    venv_bin.mkdir(parents=True)
    exe = venv_bin / "notebooklm"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.delenv("NOTEBOOKLM_BIN", raising=False)
    for name in ("claude_agent_sdk", "claude_agent_sdk.types"):  # as the research harness does
        monkeypatch.setitem(sys.modules, name, MagicMock())
    spec = importlib.util.spec_from_file_location(
        "ro_under_test", ROOT / ".datacore/modules/research/lib/research_orchestrator.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_SETTINGS", {}, raising=False)
    path, kind = mod._resolve_notebook_client()
    assert (path, kind) == (str(exe), "notebooklm-py")
