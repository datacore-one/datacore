"""The Mac's pulls from the box read where the box's work is written (16 December 2026).

Since the move into pods (25 October) the box's jobs write inside Winston's pod. mac-mail-state-pull kept
rsync-ing the box host's home, where the mail state stopped changing on 25 October; its exit line stayed
`exit=0` and only the freshness check on audit.jsonl said anything was wrong.
"""
from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "jobs" / "manifest.yaml"


def _job(name):
    return next(j for j in yaml.safe_load(MANIFEST.read_text())["jobs"] if j["name"] == name)


def test_the_mail_state_pull_reads_the_pod_through_the_roster():
    cmd = _job("mac-mail-state-pull")["cmd"]
    assert "fleet_reach.py pull box Data/.datacore/state/mail/ ~/Data/.datacore/state/mail/" in cmd
    assert "ssh-alias box" not in cmd
