"""Real local Git transport and current sync caller; no network or internal mocks."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync


def test_one_sync_cycle_delivers_changes_in_both_directions(tmp_path):
    i, a, b = pair(tmp_path)
    (a / "from-one.md").write_text("one")
    assert sync(i, a)["state"] in {"synced", "current"}
    assert sync(i, b)["state"] in {"synced", "current"}
    assert (b / "from-one.md").read_text() == "one"
    (b / "from-two.md").write_text("two")
    sync(i, b)
    sync(i, a)
    assert (a / "from-two.md").read_text() == "two"
    assert i.git(a, "rev-parse", "HEAD").stdout == i.git(b, "rev-parse", "HEAD").stdout
    third = i.root / "3-third"
    remote = i.git(a, "remote", "get-url", "origin").stdout.strip()
    i.git(i.root, "clone", "-q", remote, third)
    assert (third / "from-one.md").read_text() == "one"
    assert (third / "from-two.md").read_text() == "two"
    assert i.git(third, "rev-parse", "HEAD").stdout == i.git(a, "rev-parse", "HEAD").stdout
