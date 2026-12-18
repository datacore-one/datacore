"""The research run's failure alert to The Firm group is kept in the one sent log (MSG-12).

Review of the alert-flood fixes (18 December 2026): send_failure_alert posted to the group
and kept no copy, so the group's messages could not all be read back.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _research_harness as H  # noqa: E402


def test_a_delivered_failure_alert_is_recorded_with_its_sender(tmp_path, monkeypatch):
    R = H.load()
    tree = H.point_at(R, tmp_path, monkeypatch)
    posts = H.capture_http(monkeypatch)
    monkeypatch.setenv("ALERT_CHAT_ID", "-100200")
    monkeypatch.setattr(R, "_telegram_token", lambda: "000:research")
    failed = [{"title": "An unreadable article", "failure": "paywall"}]
    assert R.send_failure_alert(failed, []) is True
    assert len(posts) == 1
    log = tree.state / "sent-alerts.log"
    entries = log.read_text().split("=== sent ")[1:] if log.exists() else []
    assert len(entries) == 1, "a failure alert reached the group and the sent log holds no copy"
    assert "sender=research.failures" in entries[0] and "An unreadable article" in entries[0]
