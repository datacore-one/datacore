"""Every route that posts to The Firm group leaves one entry per message in the sent log (MSG-12).

Flood of 16-17 December 2026: what flooded the group could not be read back, because
most senders never wrote $DATACORE_STATE/sent-alerts.log (tg_format.record_sent). Here,
each sender of this repo that posts to the group, through its real code with Telegram
faked by the shared harness: one message accepted, one entry with its sender and text.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _msg_harness as H  # noqa: E402

LIB = Path(__file__).resolve().parents[1]
GROUP = "-100200"


def _entries(tmp_path):
    log = tmp_path / "state" / "sent-alerts.log"
    return log.read_text().split("=== sent ")[1:] if log.exists() else []


def _one_entry(tmp_path, sender, text):
    entries = _entries(tmp_path)
    assert len(H.posts(tmp_path)) == 1, H.posts(tmp_path)
    assert len(entries) == 1, (f"one message reached the group and {len(entries)} entries are in the sent "
                               f"log: {sender}'s send cannot be read back")
    assert f"sender={sender}" in entries[0] and text in entries[0], entries[0]


def test_fleet_sync_alert_records_what_it_sent(tmp_path):
    env = H.fake_env(tmp_path, TELEGRAM_BOT_TOKEN="000:fleet", ALERT_CHAT_ID=GROUP, FAKE_JOURNAL="pull conflict",
                     DATACORE_STATE=str(tmp_path / "state"))
    r = H.run_sh(LIB / "fleet_sync_alert.sh", env=env)
    assert r.returncode == 0, r.stderr
    _one_entry(tmp_path, "fleet_sync_alert", "fleet-sync needs a human")


def test_oauth_health_check_records_what_it_sent(tmp_path):
    env = H.fake_env(tmp_path, TELEGRAM_BOT_TOKEN="000:oauth", ALERT_CHAT_ID=GROUP,
                     DATACORE_STATE=str(tmp_path / "state"))
    r = H.run_py(f"import sys; sys.path.insert(0, {str(LIB)!r}); import oauth_health_check as o; "
                 f"o.send_telegram('google-work token expired')", env)
    assert r.returncode == 0, r.stderr
    _one_entry(tmp_path, "oauth_health_check", "google-work token expired")


_FAKE_BROKER = '''import json, os, sys
if sys.argv[1:2] == ["get"]:
    print(json.loads(os.environ["FAKE_CREDS"])[sys.argv[2]])
'''


def test_agent_alert_records_what_it_sent_under_its_bot(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("agent_alert.py", "tg_format.py"):
        (lib / name).symlink_to(LIB / name)
    (lib / "creds.py").write_text(_FAKE_BROKER)
    env = H.fake_env(tmp_path, FAKE_CREDS=json.dumps({"tris-bot": "000:tris", "firm-alert-chat": GROUP}),
                     DATACORE_ROOT=str(tmp_path / "no-install"), DATACORE_STATE=str(tmp_path / "state"))
    r = subprocess.run([sys.executable, str(lib / "agent_alert.py"), "--bot", "tris-bot"],
                       input="job 'hermes-creds-sync' FAILED", env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    _one_entry(tmp_path, "tris-bot", "hermes-creds-sync")


def test_promise_nightly_tells_its_alert_command_that_it_keeps_the_record(tmp_path):
    """Its alert command on the box is Winston's sender, which records too: one entry, not two."""
    seen = tmp_path / "env-seen"
    env = H.fake_env(tmp_path, DATACORE_STATE=str(tmp_path / "state"),
                     DATACORE_ALERT_COMMAND=f'printf %s "$DATACORE_SENT_RECORDED" > {seen}; cat > /dev/null')
    r = H.run_py(f"import sys; sys.path.insert(0, {str(LIB)!r}); import promise_nightly as p; "
                 f"print(p.send_to_firm('Promise scoreboard, 2026-12-18'))", env)
    assert "True" in r.stdout, r.stderr
    assert seen.read_text() == "promise_nightly", (
        "the scoreboard records its own send and did not tell its alert command so; Winston's sender "
        "would record the same message a second time")
    assert len(_entries(tmp_path)) == 1
