"""Daily topic podcasts (owner, 2026-12-06): Winston's 05:30 research run builds
every queued topic file dated today or earlier.

Split from test_podcast_topic_queue.py (2026-12-18): this one reads the
chief-of-staff module, a separate repository that a bare checkout (CI) lacks,
so it is declared in config/test-needs.yaml; the rest of that file runs anywhere.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_morning_research_run_builds_the_queue():
    text = (ROOT / ".datacore/modules/chief-of-staff/server/lib/cos_research.sh").read_text(encoding="utf-8")
    assert "PQ=0-personal/content/podcasts/queue" in text
    assert "topic_podcasts.py" in text
