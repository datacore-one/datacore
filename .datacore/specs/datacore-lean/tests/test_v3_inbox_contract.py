"""Caller-side precondition for the unchanged low-level inbox merge."""
from pathlib import Path
import sys

import pytest

LIB = Path(__file__).resolve().parents[3] / "lib"
sys.path.insert(0, str(LIB))
import gitsync
from gitsync_ops import merge


def block(ident, title, *, drawer=True):
    prop = f":ID: {ident}\n"
    return f"** TODO {title}\n" + (f":PROPERTIES:\n{prop}:END:\n" if drawer else prop)


@pytest.mark.parametrize("drawer", [True, False])
def test_conflict_caller_preserves_local_duplicate_ids_for_review(monkeypatch, drawer):
    base = "* Inbox\n" + block("task-a", "First", drawer=drawer)
    ours = base + block("task-a", "Second", drawer=drawer)

    def unchecked_merge(*_):
        pytest.fail("caller invoked inbox_merge with duplicate local IDs")

    monkeypatch.setattr(gitsync, "inbox_merge", unchecked_merge)
    merged, why, person = merge._try_special_merge(
        None, "org/inbox.org", base.encode(), ours.encode(), b"* Inbox\n", False)
    assert merged == ours.encode()
    assert person and "duplicate inbox IDs" in why


@pytest.mark.parametrize("drawer", [True, False])
def test_live_caller_uses_existing_general_merge_for_duplicate_ids(monkeypatch, drawer):
    base = "* Inbox\n" + block("task-a", "First", drawer=drawer)
    seen = base + block("task-a", "Second", drawer=drawer)
    theirs = b"* Inbox\n"
    calls = []

    def unchecked_merge(*_):
        pytest.fail("caller invoked inbox_merge with duplicate local IDs")

    def joined(repo, local, old, published):
        calls.append((local, old, published))
        return b"general merge"

    monkeypatch.setattr(gitsync, "inbox_merge", unchecked_merge)
    monkeypatch.setattr(gitsync, "joined", joined)
    assert gitsync.live_merge(None, "org/inbox.org", seen.encode(), base.encode(), theirs) == b"general merge"
    assert calls == [(seen.encode(), base.encode(), theirs)]


@pytest.mark.parametrize("caller", ["conflict", "live"])
def test_valid_callers_keep_processed_entries_removed_and_new_captures(caller):
    base = "* Inbox\n" + block("old", "Processed")
    ours = base + block("new", "Captured") + "** TODO Anonymous\n"
    theirs = b"* Inbox\n"
    if caller == "conflict":
        merged, _, person = merge._try_special_merge(None, "org/inbox.org", base.encode(), ours.encode(), theirs, False)
        assert not person
    else:
        merged = gitsync.live_merge(None, "org/inbox.org", ours.encode(), base.encode(), theirs)
    assert b":ID: old" not in merged
    assert b":ID: new" in merged and b"Anonymous" in merged
