"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_sync import pair, sync, commit


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_edits_survive_or_have_a_visible_conflict(tmp_path, conflict):
    i, a, b = pair(tmp_path)
    commit(i, a, "shared.md", "base\n")
    sync(i, a)
    sync(i, b)
    commit(i, a, "shared.md", "alpha\n")
    commit(i, b, "shared.md" if conflict else "other.md", "beta\n")
    sync(i, a)
    result = sync(i, b)
    sync(i, a)
    if conflict:
        report = json.dumps(result) + json.dumps(i.state(b)[0])
        assert "conflict" in report.lower(), report
        # Both authored commits remain reachable, even when one version is selected.
        all_text = i.git(b, "log", "--all", "-p", "--", "shared.md").stdout
        assert "alpha" in all_text and "beta" in all_text
    else:
        assert (a / "shared.md").read_text() == "alpha\n"
        assert (a / "other.md").read_text() == "beta\n"
