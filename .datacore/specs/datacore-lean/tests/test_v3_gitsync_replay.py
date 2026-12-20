"""Correspondence checks and replay for V3GitSync.lean; no real service access."""
from itertools import product
from pathlib import Path
from types import SimpleNamespace
import sys
import subprocess

LIB = Path(__file__).resolve().parents[3] / "lib"
sys.path.insert(0, str(LIB))

from algos import org_tree_merge as org
from algos.sync_fsm import SyncAction, SyncInput, decide_sync
import gitsync
from gitsync_ops import merge, sync


def block(ident, title):
    return f"** TODO {title}\n:PROPERTIES:\n:ID: {ident}\n:END:\n"


def test_fsm_priority_and_oid_does_not_hide_unpushed_history():
    expected = (
        SyncAction.NOOP, SyncAction.PUSH, SyncAction.FAST_FORWARD,
        SyncAction.MERGE_AND_PUSH, SyncAction.COMMIT_AND_SYNC, SyncAction.HOLD_FOR_HUMAN,
    )
    seen = set()
    for ahead, behind, dirty, conflict in product((False, True), repeat=4):
        for same in (False, True):
            inp = SyncInput(int(ahead), int(behind), dirty, conflict, "same", "same" if same else "other")
            action = decide_sync(inp).action
            want = (expected[5] if conflict else expected[4] if dirty else expected[3]
                    if ahead and behind else expected[1] if ahead else expected[2]
                    if behind else expected[0])
            assert action == want
            seen.add(action)
    assert seen == set(expected)


def test_normal_sync_attempt_refuses_hold_loss_and_failed_merge(monkeypatch):
    """Exercise the actual orchestration branches, replacing external effects only."""
    for held, loss, merge_ok, ahead, push_ok, rejected, moved, adopted in product((False, True), repeat=8):
        pushes = []
        saved = []
        make_res = lambda _repo, state, why, notes: {"state": state, "why": why, "notes": notes}
        fake = SimpleNamespace(
            _fetch_and_plan=lambda *_: ("blocked", "held", []) if held else None,
            _check_stranded=lambda _repo, _branch, result: result,
            incoming_loss=lambda *_: "loss" if loss else "",
            LIB=LIB,
            ahead=lambda *_: ahead,
            _save_last_tree=lambda *_: saved.append(True),
            push=lambda *_: (pushes.append(True) or SimpleNamespace(returncode=0 if push_ok else 1, stderr="error")),
            rejected=lambda *_: rejected,
            network_result=lambda *_: {"state": "unreachable"},
        )
        monkeypatch.setattr(sync, "_gs", lambda: fake)
        monkeypatch.setattr(sync, "_merge_origin_into_head", lambda *_: (merge_ok, adopted, "merge failed"))
        result, _ = sync._sync_space_attempt(Path("unused"), "main", None, None, moved, [], make_res)
        should_push = not held and not loss and merge_ok and ahead
        assert bool(pushes) == should_push
        if held or loss or not merge_ok:
            assert result["state"] == "blocked"
        if should_push and result is not None and result["state"] == "synced":
            assert push_ok
        if not held and not loss and merge_ok and not ahead:
            assert result["state"] == ("synced" if moved or adopted else "current")
        if should_push and not push_ok and rejected:
            assert result is None  # retry, not a reported success


def test_scalar_and_delete_modify_correspondence():
    for b, o, t in product(range(4), repeat=3):
        conflicts = []
        result = org._merge_scalar("id", "field", str(b), str(o), str(t), conflicts)
        assert bool(conflicts) == (o != t and t != b and o != b)
        if o == b:
            assert result == str(t)
    for b, s in product(range(4), repeat=2):
        base = org.OrgNode("id", "*", str(b))
        survivor = org.OrgNode("id", "*", str(s))
        conflicts = []
        result = org._merge_one_sided("id", base, survivor, "ours", conflicts)
        assert result == ([] if b == s else [org._render_node(survivor)])
        assert bool(conflicts) == (b != s)


def test_inbox_unique_ids_do_not_resurrect_processed_entries():
    base = "* Inbox\n" + block("old-a", "Old A") + block("old-b", "Old B")
    ours = base + block("new-c", "New C")
    theirs = "* Inbox\n" + block("old-b", "Old B")
    merged = gitsync.inbox_merge(base, ours, theirs)
    assert ":ID: old-a" not in merged
    assert merged.count(":ID: old-b") == 1
    assert merged.count(":ID: new-c") == 1


def test_duplicate_id_resurrection_counterexample_is_current_behavior():
    """Observed counterexample, NOT a regression expectation endorsing the behavior."""
    base = "* Inbox\n" + block("task-a", "Process me")
    ours = base + block("task-a", "Process me again")
    theirs = "* Inbox\n"
    merged = gitsync.inbox_merge(base, ours, theirs)
    assert merged == theirs + block("task-a", "Process me again")
    assert ":ID: task-a" in merged
    assert gitsync._has_duplicate_ids(ours)


def test_semantic_org_duplicate_ids_hold_for_review(monkeypatch):
    base = "* Inbox\n" + block("task-a", "First")
    ours = base + block("task-a", "Second")
    result, why, human = gitsync._settle_org(Path("unused"), base.encode(), ours.encode(), b"* Inbox\n")
    assert result == ours.encode()
    assert human and why == "kept this host's copy"


def test_independent_staging_is_preserved(monkeypatch):
    fake = SimpleNamespace(names=lambda *_: ["100644 staged 0\tchanged", "100644 old 0\tuntouched"])
    monkeypatch.setattr(merge, "_gs", lambda: fake)
    was = {p: ("100644", "old", b"old") for p in ("changed", "untouched")}
    now = {p: ("100644", "new", b"new") for p in ("changed", "untouched")}
    assert merge._compute_index_entries(None, ["changed", "untouched"], was, now) == ["100644 new\tuntouched\0"]


def test_append_after_final_carry_over_counterexample(tmp_path, monkeypatch):
    """A deterministic writer interleaving in a disposable Git repository."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Audit fixture")
    git("config", "user.email", "audit@example.invalid")
    live = repo / "journal.txt"
    live.write_text("old\n")
    git("add", "journal.txt")
    git("commit", "-q", "-m", "old")
    old = git("rev-parse", "HEAD")
    # Build the new commit using a separate index; the live inode remains old.
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
                          input="remote\n", capture_output=True, text=True, check=True).stdout.strip()
    git("update-index", "--cacheinfo", f"100644,{blob},journal.txt")
    tree = git("write-tree")
    new = git("commit-tree", tree, "-p", old, "-m", "new")
    git("update-index", "--cacheinfo", f"100644,{git('rev-parse', old + ':journal.txt')},journal.txt")
    removed = []
    real_rmtree = gitsync.shutil.rmtree
    with live.open("a") as writer:
        def append_after_final_scan(path, *args, **kwargs):
            if Path(path).name.startswith("sync-aside-"):
                writer.write("late-writer-line\n")
                writer.flush()
                removed.append(Path(path))
            return real_rmtree(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(gitsync.shutil, "rmtree", append_after_final_scan)
            notes = gitsync.adopt(repo, old, new)
    assert notes == []
    assert live.read_text() == "remote\n"
    assert removed and all(not path.exists() for path in removed)
    assert "late-writer-line" not in git("show", "HEAD:journal.txt")


def test_append_before_scan_is_carried_over(tmp_path):
    live, spare = tmp_path / "live", tmp_path / "spare"
    live.write_text("remote\n")
    spare.write_text("old\nlate-writer-line\n")
    moved = [(live, spare, b"old\n")]
    assert gitsync.carry_over(moved) == []
    assert live.read_text() == "remote\nlate-writer-line\n"
    assert moved[0][2] == b"old\nlate-writer-line\n"
