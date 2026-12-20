"""The one door for git sync (gitsync.py), moved from the sandbox (2-datacore/2-projects/sync-poc, fat-loss step 8).
Each test names the spec line it carries. Every test runs git in a private HOME: no global hooks, no live state."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from datetime import datetime, timedelta, timezone

import gitsync as sync  # noqa: E402




@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(k, raising=False)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "tester")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "tester@example.invalid")
    monkeypatch.setenv("DATACORE_STATE", str(home / "state"))
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "cat > /dev/null")  # no test ever sends a real alert
    return home


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def make_origin(tmp_path, name="space", files=None):
    """A bare origin with one commit on main, and a first clone. Returns (origin, clone)."""
    origin = tmp_path / f"{name}.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / f"{name}-seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    git(seed, "checkout", "-q", "-b", "main")
    for rel, text in (files or {"README.md": "hello\n"}).items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text) if isinstance(text, str) else p.write_bytes(text)
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "seed")
    git(seed, "push", "-q", "origin", "main")
    return origin, clone(origin, tmp_path / f"{name}-a")


def clone(origin, dest):
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    return Path(dest)


def hold_in_another_process(repo):
    """Another process holds the repository's sync lock until it is killed."""
    holder = subprocess.Popen([sys.executable, "-c", (
        f"import sys,time; sys.path.insert(0, {str(Path(sync.__file__).parent)!r}); import gitsync\n"
        f"with gitsync.lock({str(repo)!r}):\n    print('held', flush=True); time.sleep(30)")],
        stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    assert holder.stdout.readline().strip() == "held"
    return holder

SPACE, CODE = "knowledge", "code"


def write(repo, rel, text):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text) if isinstance(text, str) else p.write_bytes(text)


def push_change(origin, tmp_path, rel, text, name="other"):
    """Another machine changes a file and pushes it."""
    other = tmp_path / name
    if not other.exists():
        clone(origin, other)
    git(other, "pull", "-q", "--no-rebase", "origin", "main")
    write(other, rel, text)
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", f"other: {rel}")
    git(other, "push", "-q", "origin", "main")
    return other


def tip(origin):
    return git(origin, "rev-parse", "main")


# --- What it is: commit, fetch, merge, push ---------------------------------------------------------

def test_a_change_is_committed_pushed_and_reaches_another_clone(tmp_path):
    origin, a = make_origin(tmp_path)
    write(a, "journal/today.md", "work\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "synced", r
    b = clone(origin, tmp_path / "b")
    assert (b / "journal/today.md").read_text() == "work\n"


def test_both_sides_changed_different_files_merge_never_rebase(tmp_path):
    origin, a = make_origin(tmp_path)
    push_change(origin, tmp_path, "other.md", "theirs\n")
    before = tip(origin)
    write(a, "mine.md", "mine\n")
    git(a, "add", "mine.md")
    git(a, "commit", "-q", "-m", "mine")
    mine = git(a, "rev-parse", "HEAD")
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    after = tip(origin)
    # history only grows: the old tip and my own commit are both ancestors of the new tip
    for c in (before, mine):
        assert git(origin, "merge-base", "--is-ancestor", c, after, check=False) == ""
    assert (a / "other.md").exists()


def test_nothing_to_do_is_current(tmp_path):
    origin, a = make_origin(tmp_path)
    assert sync.sync_repo(a, SPACE)["state"] == "current"


# --- What it must not commit ------------------------------------------------------------------------

def test_a_deletion_is_never_committed_and_the_rest_still_is(tmp_path):
    origin, a = make_origin(tmp_path, files={"keep.md": "k\n", "gone.md": "g\n"})
    (a / "gone.md").unlink()
    write(a, "new.md", "n\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "synced"
    assert any("gone.md" in n and "deletion" in n for n in r["notes"])
    b = clone(origin, tmp_path / "b")
    assert (b / "gone.md").exists() and (b / "new.md").exists()
    assert not (a / "gone.md").exists()  # nothing restored behind the writer's back


@pytest.mark.parametrize("rel,text,why", [
    ("notes.md", "<<<<<<< ours\na\n=======\nb\n>>>>>>> theirs\n", "conflict markers"),
    ("CLAUDE.local.md", "private\n", "private"),
])
def test_bad_state_is_held_back(tmp_path, rel, text, why):
    origin, a = make_origin(tmp_path)
    write(a, rel, text)
    write(a, "fine.md", "ok\n")
    r = sync.sync_repo(a, SPACE)
    assert any(rel in n and why in n for n in r["notes"]), r
    b = clone(origin, tmp_path / "b")
    assert not (b / rel).exists() and (b / "fine.md").exists()
    assert (a / rel).read_text() == text


def test_a_large_file_is_held_back(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "MAX_BYTES", 1000)
    origin, a = make_origin(tmp_path)
    write(a, "big.bin", b"x" * 2000)
    r = sync.sync_repo(a, SPACE)
    assert any("big.bin" in n and "large" in n for n in r["notes"])
    assert not (clone(origin, tmp_path / "b") / "big.bin").exists()


def test_a_nested_repository_is_never_committed_as_a_pointer(tmp_path):
    origin, a = make_origin(tmp_path)
    nested = a / "vendor" / "tool"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    write(nested, "x.py", "x\n")
    git(nested, "add", "-A")
    git(nested, "commit", "-q", "-m", "x")
    r = sync.sync_repo(a, SPACE)
    assert any("vendor/tool" in n and "submodule" in n for n in r["notes"]), r
    assert git(a, "ls-files", "-s", "vendor") == ""


def test_a_file_the_hook_refuses_holds_back_only_that_file(tmp_path):
    origin, a = make_origin(tmp_path)
    hook = a / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit diff --cached --name-only | grep -q '^bad' && "
                    "{ echo 'bad tag in bad.org' >&2; exit 1; }\nexit 0\n")
    hook.chmod(0o755)
    write(a, "bad.org", "* TODO x :bad tag:\n")
    write(a, "good.md", "fine\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "synced"
    assert any("bad.org" in n and "hook" in n for n in r["notes"])
    b = clone(origin, tmp_path / "b")
    assert (b / "good.md").exists() and not (b / "bad.org").exists()


def test_ledger_files_are_committed_by_whole_lines_and_the_working_file_is_untouched(tmp_path):
    origin, a = make_origin(tmp_path, files={"ledger/w.jsonl": '{"n":1}\n'})
    half = '{"n":1}\n{"n":2}\n{"n":'
    write(a, "ledger/w.jsonl", half)
    sync.sync_repo(a, SPACE)
    assert git(origin, "show", "main:ledger/w.jsonl") + "\n" == '{"n":1}\n{"n":2}\n'
    assert (a / "ledger/w.jsonl").read_text() == half


def test_a_changed_ledger_line_is_never_committed(tmp_path):
    origin, a = make_origin(tmp_path, files={"ledger/w.jsonl": '{"n":1}\n'})
    write(a, "ledger/w.jsonl", '{"n":9}\n{"n":2}\n')
    r = sync.sync_repo(a, SPACE)
    assert any("ledger/w.jsonl" in n and "line" in n for n in r["notes"])
    assert git(origin, "show", "main:ledger/w.jsonl") == '{"n":1}'


# --- States that block a repository, and nothing is changed ----------------------------------------

def test_mid_merge_is_blocked_and_left_alone(tmp_path):
    origin, a = make_origin(tmp_path)
    (a / ".git" / "MERGE_HEAD").write_text(git(a, "rev-parse", "HEAD") + "\n")
    write(a, "x.md", "x\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "merge" in r["why"]
    assert git(a, "status", "--porcelain") == "?? x.md"


def test_off_the_default_branch_is_blocked_and_never_switched(tmp_path):
    origin, a = make_origin(tmp_path)
    git(a, "checkout", "-q", "-b", "feature")
    write(a, "x.md", "x\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "feature" in r["why"]
    assert git(a, "rev-parse", "--abbrev-ref", "HEAD") == "feature"
    assert git(a, "status", "--porcelain") == "?? x.md"


def test_an_unsettleable_conflict_blocks_only_that_repository_and_keeps_both_commits(tmp_path):
    # Rewritten after the code: the first version used a rename that git settles by itself, so it never
    # reached the abort. Here one side adds a file where the other adds a folder of the same name.
    origin, a = make_origin(tmp_path)
    push_change(origin, tmp_path, "thing/inner.md", "a folder there\n")
    write(a, "thing", "a file here\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "person" in r["why"], r
    assert not (a / ".git" / "MERGE_HEAD").exists()
    assert git(a, "show", "HEAD:thing") == "a file here"
    assert git(origin, "show", "main:thing/inner.md") == "a folder there"


def test_an_org_conflict_is_merged_task_by_task(tmp_path):
    # Written after the code (planned in step 3, missed): the owner's "merge by task ID" goes to org_sync_merge.
    base = "* TODO one\n  :PROPERTIES:\n  :ID: aaa\n  :END:\n"
    origin, a = make_origin(tmp_path, files={"org/inbox.org": base})
    push_change(origin, tmp_path, "org/inbox.org", base + "* TODO two\n  :PROPERTIES:\n  :ID: bbb\n  :END:\n")
    write(a, "org/inbox.org", base + "* TODO three\n  :PROPERTIES:\n  :ID: ccc\n  :END:\n")
    tasks = []
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: tasks.append(x))
    assert r["state"] == "synced", r
    text = git(origin, "show", "main:org/inbox.org")
    assert text.count(":ID: aaa") == 1 and ":ID: bbb" in text and ":ID: ccc" in text and "<<<<<<<" not in text
    assert not any("both sides kept" in n for n in r["notes"]), r["notes"]  # the org merge ran, not the text join


# --- Conflicts are settled in place (Decided 8, 9) -------------------------------------------------

def test_a_text_conflict_keeps_both_sides_completes_the_merge_and_files_one_task(tmp_path):
    origin, a = make_origin(tmp_path, files={"journal.md": "start\n"})
    push_change(origin, tmp_path, "journal.md", "start\ntheirs\n")
    write(a, "journal.md", "start\nmine\n")
    tasks = []
    r = sync.sync_repo(a, SPACE, file_task=lambda repo, title, key: tasks.append((title, key)))
    assert r["state"] == "synced", r
    text = git(origin, "show", "main:journal.md")
    assert "mine" in text and "theirs" in text and "<<<<<<<" not in text
    assert len(tasks) == 1 and "journal.md" in tasks[0][0]
    assert f"{a.name}/journal.md" in tasks[0][0], tasks  # step 5: the title named the scratch worktree ("w/…")


def test_a_binary_conflict_keeps_this_machines_copy(tmp_path):
    origin, a = make_origin(tmp_path, files={"img.bin": b"\0base"})
    push_change(origin, tmp_path, "img.bin", b"\0theirs")
    write(a, "img.bin", b"\0mine")
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert r["state"] == "synced"
    assert (a / "img.bin").read_bytes() == b"\0mine"


def test_a_conflict_in_a_ledger_file_goes_to_the_ledgers_own_rule(tmp_path):
    origin, a = make_origin(tmp_path, files={"ledger/w.jsonl": '{"n":1}\n'})
    push_change(origin, tmp_path, "ledger/w.jsonl", '{"n":1}\n{"n":2,"from":"there"}\n')
    write(a, "ledger/w.jsonl", '{"n":1}\n{"n":2,"from":"here"}\n')
    called = []

    def resolve(repo, paths):
        called.append(paths)
        for p in paths:  # stand-in for the ledger's rule: published copy wins, own line re-appended
            theirs = git(repo, "show", f"MERGE_HEAD:{p}")
            write(repo, p, theirs + '\n{"n":3,"from":"here"}\n')
            git(repo, "add", p)
    r = sync.sync_repo(a, SPACE, resolve_ledger=resolve)
    assert called == [["ledger/w.jsonl"]] and r["state"] == "synced"


# --- A writer active during the merge (finding 1, step 4) -------------------------------------------

def late_write(monkeypatch, repo, rel, text):
    """Append to a file at the most dangerous moment: after this machine's commit, before the merge."""
    real = sync.incoming_loss

    def writing(r, branch):
        with (Path(repo) / rel).open("a") as h:
            h.write(text)
        monkeypatch.setattr(sync, "incoming_loss", real)
        return real(r, branch)
    monkeypatch.setattr(sync, "incoming_loss", writing)


def test_a_line_written_during_the_merge_to_a_file_the_merge_changes_survives(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={"org/inbox.org": "start\n"})
    push_change(origin, tmp_path, "org/inbox.org", "start\ntheirs\n")
    write(a, "org/inbox.org", "start\nmine\n")
    late_write(monkeypatch, a, "org/inbox.org", "late\n")
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert r["state"] == "synced", r
    live = (a / "org/inbox.org").read_text()
    assert "late" in live and "theirs" in live and "mine" in live, live
    sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    text = git(origin, "show", "main:org/inbox.org")
    assert "late" in text and "theirs" in text and "mine" in text


def test_a_line_written_during_the_merge_to_a_file_the_merge_leaves_alone_survives(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={"journal/a.md": "one\n", "notes/shared.md": "s\n"})
    push_change(origin, tmp_path, "notes/shared.md", "s\ntheirs\n")
    write(a, "journal/a.md", "one\ntwo\n")
    late_write(monkeypatch, a, "journal/a.md", "three\n")
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    assert (a / "journal/a.md").read_text() == "one\ntwo\nthree\n"


def test_the_live_checkout_never_runs_a_merge(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={"notes/shared.md": "s\n"})
    push_change(origin, tmp_path, "notes/shared.md", "s\ntheirs\n")
    write(a, "notes/shared.md", "s\nmine\n")
    real, merged_in = sync.git, []

    def watch(repo, *args, **kw):
        if args[:1] == ("merge",) and Path(repo) == a:
            merged_in.append(args)
        return real(repo, *args, **kw)
    monkeypatch.setattr(sync, "git", watch)
    assert sync.sync_repo(a, SPACE, file_task=lambda *x: None)["state"] == "synced"
    assert merged_in == []


# --- Incoming loss is held (invariant 8) -----------------------------------------------------------

def test_an_incoming_mass_deletion_is_not_merged(tmp_path):
    files = {f"notes/n{i}.md": f"{i}\n" for i in range(12)}
    origin, a = make_origin(tmp_path, files=files)
    other = clone(origin, tmp_path / "o")
    for i in range(12):
        git(other, "rm", "-q", f"notes/n{i}.md")
    git(other, "commit", "-q", "-m", "oops")
    git(other, "push", "-q", "origin", "main")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "loss" in r["why"]
    assert len(list((a / "notes").glob("*.md"))) == 12


def test_files_moved_unchanged_are_not_a_loss(tmp_path):
    files = {f"inbox/n{i}.md": f"note {i}\n" * 3 for i in range(12)}
    origin, a = make_origin(tmp_path, files=files)
    other = clone(origin, tmp_path / "o")
    git(other, "mv", "inbox", "archive")
    git(other, "commit", "-q", "-m", "archive")
    git(other, "push", "-q", "origin", "main")
    assert sync.sync_repo(a, SPACE)["state"] == "synced"  # received: "synced" means something moved
    assert (a / "archive/n0.md").exists()


def test_a_file_this_machine_grew_is_not_a_loss_when_the_other_side_adds_less(tmp_path):
    # Finding 1 (step 4): the check compared the incoming copy with this machine's longer copy, not with
    # the common base, and held the merge as "cut from 63 to 12 lines" while nothing was cut.
    origin, a = make_origin(tmp_path, files={"notes/shared.md": "base\n" * 10})
    push_change(origin, tmp_path, "notes/shared.md", "base\n" * 10 + "theirs\n")
    write(a, "notes/shared.md", "base\n" * 10 + "mine\n" * 60)
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert r["state"] == "synced", r
    assert "theirs" in git(origin, "show", "main:notes/shared.md")


def test_a_large_file_cut_to_a_fifth_is_not_merged(tmp_path):
    origin, a = make_origin(tmp_path, files={"big.md": "line\n" * 100})
    push_change(origin, tmp_path, "big.md", "line\n" * 5)
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "big.md" in r["why"]


# --- The network: offline, denied, missing, lost races --------------------------------------------

@pytest.mark.parametrize("err,kind", [
    ("ssh: connect to host x port 22: Operation timed out\nfatal: Could not read from remote repository.", "offline"),
    ("ssh: Could not resolve hostname x: nodename nor servname provided", "offline"),
    ("git@x: Permission denied (publickey).\nfatal: Could not read from remote repository.", "denied"),
    ("remote: Repository not found.\nfatal: repository 'https://x/y.git/' not found", "missing"),
    ("ERROR: Repository not found.\nfatal: Could not read from remote repository.", "missing"),
    ("fatal: repository 'https://example.invalid/team/space.git/' not found", "missing"),
    ("Host key verification failed.", "host key"),
])
def test_fetch_failures_are_named(err, kind):
    assert kind in sync.network_reason(err)
    assert (kind == "offline") == sync.is_offline(err)


def test_offline_is_a_condition_and_local_work_is_kept(tmp_path):
    origin, a = make_origin(tmp_path)
    git(a, "remote", "set-url", "origin", str(tmp_path / "unplugged.git"))
    write(a, "x.md", "x\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] in ("offline", "blocked")
    assert git(a, "log", "-1", "--format=%s") != "seed"  # committed locally, nothing lost


def test_no_remote_is_a_single_host_and_nothing_is_touched(tmp_path):
    repo = tmp_path / "solo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    write(repo, "a.md", "a\n")
    r = sync.sync_repo(repo, SPACE)
    assert r["state"] == "current" and "single" in r["why"]
    assert git(repo, "status", "--porcelain") == "?? a.md"


def test_an_empty_remote_gets_a_first_push(tmp_path):
    origin = tmp_path / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "new"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "remote", "add", "origin", str(origin))
    write(repo, "a.md", "a\n")
    assert sync.sync_repo(repo, SPACE)["state"] == "synced"
    assert git(origin, "show", "main:a.md") == "a"


def test_a_lost_push_race_is_retried_and_history_only_grows(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path)
    write(a, "mine.md", "m\n")
    real_push, raced = sync.push, []

    def racing_push(repo, branch):
        if not raced:  # another machine pushes between our merge and our push, once
            raced.append(push_change(origin, tmp_path, "theirs.md", "t\n"))
        return real_push(repo, branch)
    monkeypatch.setattr(sync, "push", racing_push)
    before = tip(origin)
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    assert git(origin, "merge-base", "--is-ancestor", before, tip(origin), check=False) == ""
    assert git(origin, "show", "main:theirs.md") == "t" and git(origin, "show", "main:mine.md") == "m"


# --- One at a time (invariant 1) -------------------------------------------------------------------

def test_a_second_sync_of_the_same_repository_waits_or_says_busy(tmp_path):
    origin, a = make_origin(tmp_path)
    holder = hold_in_another_process(a)
    try:
        r = sync.sync_repo(a, SPACE, wait=1)
        assert r["state"] == "busy"
    finally:
        holder.kill()
        holder.wait()
    # the operating system released the dead holder's lock: no stale lock is left behind
    assert sync.sync_repo(a, SPACE, wait=1)["state"] in ("current", "synced")


def test_a_worktree_and_its_main_checkout_share_one_lock(tmp_path):
    origin, a = make_origin(tmp_path)
    wt = tmp_path / "wt"
    git(a, "worktree", "add", "-q", "--detach", str(wt))
    holder = hold_in_another_process(a)
    try:
        with pytest.raises(sync.Busy):
            with sync.lock(wt, wait=0.2):
                pass
    finally:
        holder.kill()
        holder.wait()


# --- Code repositories: take updates only (Decided 4, 5, 6) ----------------------------------------

def test_code_is_never_committed_or_pushed_and_updates_are_taken(tmp_path):
    origin, a = make_origin(tmp_path, name="core")
    push_change(origin, tmp_path, "lib.py", "v2\n")
    write(a, "agent_edit.py", "edit\n")
    before = tip(origin)
    r = sync.sync_repo(a, CODE)
    assert r["state"] == "synced" and (a / "lib.py").read_text() == "v2\n"
    assert tip(origin) == before  # nothing pushed
    assert any("agent_edit.py" in n or "uncommitted" in n for n in r["notes"])
    assert git(a, "status", "--porcelain") == "?? agent_edit.py"


def test_code_with_the_agents_own_unpushed_commit_still_takes_updates_by_merge(tmp_path):
    origin, a = make_origin(tmp_path, name="core")
    write(a, "local.py", "l\n")
    git(a, "add", "local.py")
    git(a, "commit", "-q", "-m", "agent's own commit")
    push_change(origin, tmp_path, "lib.py", "v2\n")
    before = tip(origin)
    r = sync.sync_repo(a, CODE)
    assert r["state"] == "synced" and (a / "lib.py").exists() and (a / "local.py").exists()
    assert tip(origin) == before


@pytest.mark.parametrize("setup,why", [("staged", "staged"), ("branch", "branch"), ("overlap", "uncommitted")])
def test_code_that_cannot_take_updates_says_so_and_is_left_exactly_as_it_was(tmp_path, setup, why):
    origin, a = make_origin(tmp_path, name="core", files={"lib.py": "v1\n"})
    push_change(origin, tmp_path, "lib.py", "v2\n")
    if setup == "staged":
        write(a, "manifest.yaml", "x: 1\n")
        git(a, "add", "manifest.yaml")
    elif setup == "branch":
        git(a, "checkout", "-q", "-b", "fix")
    else:
        write(a, "lib.py", "my uncommitted edit\n")
    status, head = git(a, "status", "--porcelain"), git(a, "rev-parse", "HEAD")
    r = sync.sync_repo(a, CODE)
    assert r["state"] == "blocked" and why in r["why"], r
    assert git(a, "status", "--porcelain") == status and git(a, "rev-parse", "HEAD") == head


def test_an_edit_staged_while_the_update_runs_stays_staged(tmp_path, monkeypatch):
    # Finding 2 (step 4, invariant 6): moving the checkout reset the whole index, so a person's edit staged
    # after the check came out unstaged.
    origin, a = make_origin(tmp_path, name="core", files={"lib.py": "v1\n"})
    push_change(origin, tmp_path, "lib.py", "v2\n")
    real = sync.merged_commit

    def staging(repo, *args, **kw):
        write(a, "manifest.yaml", "x: 1\n")
        git(a, "add", "manifest.yaml")
        return real(repo, *args, **kw)
    monkeypatch.setattr(sync, "merged_commit", staging)
    assert sync.sync_repo(a, CODE)["state"] == "synced"
    assert git(a, "diff", "--cached", "--name-only") == "manifest.yaml"
    assert (a / "lib.py").read_text() == "v2\n"


def test_an_update_killed_after_writing_files_finishes_on_the_next_run(tmp_path):
    # Finding 3 (step 4, seeds 3 and 4): a sync killed after writing the new files but before moving HEAD left
    # the files looking like uncommitted edits, and every later update refused them.
    origin, a = make_origin(tmp_path, name="core", files={"lib.py": "v1\n"})
    push_change(origin, tmp_path, "lib.py", "v2\n")
    git(a, "fetch", "-q", "origin")
    write(a, "lib.py", "v2\n")  # what the killed run had already written
    r = sync.sync_repo(a, CODE)
    assert r["state"] == "synced", r
    assert git(a, "status", "--porcelain") == ""


def test_code_whose_update_would_conflict_is_left_alone(tmp_path):
    origin, a = make_origin(tmp_path, name="core", files={"lib.py": "v1\n"})
    write(a, "lib.py", "local\n")
    git(a, "commit", "-q", "-am", "local change")
    push_change(origin, tmp_path, "lib.py", "v2\n")
    head = git(a, "rev-parse", "HEAD")
    r = sync.sync_repo(a, CODE)
    assert r["state"] == "blocked" and "conflict" in r["why"]
    assert git(a, "rev-parse", "HEAD") == head and not (a / ".git" / "MERGE_HEAD").exists()


def test_an_embedded_core_takes_upstream_only_when_it_compiles(tmp_path):
    core, _ = make_origin(tmp_path, name="core", files={".datacore/lib/a.py": "x = 1\n"})
    pod_origin, pod = make_origin(tmp_path, name="pod", files={"journal.md": "j\n"})
    git(pod, "remote", "add", "upstream", str(core))
    git(pod, "fetch", "-q", "upstream")
    git(pod, "merge", "-q", "--allow-unrelated-histories", "--no-edit", "upstream/main")
    git(pod, "push", "-q", "origin", "main")
    push_change(core, tmp_path, ".datacore/lib/a.py", "x = (\n", name="core-bad")  # does not compile
    r = sync.sync_repo(pod, "agent-personal")
    assert "compile" in " ".join(r["notes"]) + r["why"]
    assert (pod / ".datacore/lib/a.py").read_text() == "x = 1\n"
    push_change(core, tmp_path, ".datacore/lib/a.py", "x = 2\n", name="core-bad")
    assert sync.sync_repo(pod, "agent-personal")["state"] == "synced"
    assert git(pod_origin, "show", "main:.datacore/lib/a.py") == "x = 2"


# --- The run: every repository, one status line, a block stays local (invariant 5) ------------------

def registry(root, entries):
    p = root / ".datacore" / "registry" / "repositories.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("repositories:\n" + "".join(f"  {k}: {{category: {v}}}\n" for k, v in entries.items()))


def test_one_blocked_repository_never_stops_the_others_and_is_reported_once(tmp_path, capsys):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="s1")
    o2, _ = make_origin(tmp_path, name="s2")
    s1, s2 = clone(o1, root / "1-one"), clone(o2, root / "2-two")
    registry(root, {"1-one": SPACE, "2-two": SPACE})
    git(s1, "checkout", "-q", "-b", "stray")
    write(s2, "x.md", "x\n")
    state = tmp_path / "state"
    assert sync.run(root, state_dir=state) == 1
    out = capsys.readouterr().out
    assert "1-one" in out and git(o2, "show", "main:x.md") == "x"
    assert (state / "sync-status.txt").read_text().startswith("FAIL sync")
    assert sync.run(root, state_dir=state) == 1
    assert "1-one" not in capsys.readouterr().out  # reported once
    git(s1, "checkout", "-q", "main")
    assert sync.run(root, state_dir=state) == 0
    assert (state / "sync-status.txt").read_text().startswith("OK sync")


def test_a_crash_in_one_repository_is_its_block_and_the_status_line_is_still_written(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="s1")
    clone(o1, root / "1-one")
    registry(root, {"1-one": SPACE})
    monkeypatch.setattr(sync, "sync_repo", lambda *a, **k: 1 / 0)
    state = tmp_path / "state"
    assert sync.run(root, state_dir=state) == 1
    assert "crash" in (state / "sync-status.txt").read_text() or "1-one" in (state / "sync-status.txt").read_text()


def test_unregistered_repositories_are_refused_and_links_are_not_second_spaces(tmp_path):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="s1")
    clone(o1, root / "1-one")
    clone(o1, root / "9-stray")
    os.symlink(root / "1-one", root / "4-alias")
    registry(root, {"1-one": SPACE})
    found = {Path(p).name: c for p, c in sync.repositories(root)}
    assert found["1-one"] == SPACE and found["9-stray"] is None and "4-alias" not in found


def test_a_space_is_found_by_its_remote_name_when_its_folder_is_named_differently(tmp_path):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="datacore-space")
    clone(o1, root / "1-datacore")
    p = root / ".datacore" / "registry" / "repositories.yaml"
    p.parent.mkdir(parents=True)
    p.write_text("repositories:\n  2-datacore: {category: knowledge, repo: datacore-space}\n")
    assert dict((Path(a).name, c) for a, c in sync.repositories(root))["1-datacore"] == SPACE


# --- The one check ---------------------------------------------------------------------------------

def test_check_is_read_only_and_names_what_exists_only_here(tmp_path):
    origin, a = make_origin(tmp_path)
    write(a, "u.md", "u\n")
    write(a, "c.md", "c\n")
    git(a, "add", "c.md")
    git(a, "commit", "-q", "-m", "unpushed")
    status, head = git(a, "status", "--porcelain"), git(a, "rev-parse", "HEAD")
    c = sync.check_repo(a, SPACE)
    assert c["uncommitted"] == 1 and c["unpushed"] == 1 and c["can_update"] is True
    assert git(a, "status", "--porcelain") == status and git(a, "rev-parse", "HEAD") == head


# --- The owner's answers of 6 December (SPEC.md, Decided in this run) --------------------------------

def test_decided_A1_A2_a_code_edit_is_reported_to_the_agent_and_never_committed_a_space_edit_goes_to_main(tmp_path, capsys):
    root = tmp_path / "Data"
    root.mkdir()
    co, _ = make_origin(tmp_path, name="core")
    so, _ = make_origin(tmp_path, name="s1")
    core, space = clone(co, root / ".datacore" / "modules" / "tool"), clone(so, root / "1-one")
    registry(root, {".datacore/modules/tool": CODE, "1-one": SPACE})
    write(core, "agent_edit.py", "edit\n")
    write(space, "journal/today.md", "work\n")
    state = tmp_path / "state"
    sync.run(root, state_dir=state)
    attention = (state / "sync-attention.txt").read_text()
    assert "tool" in attention and "agent_edit.py" in attention, attention
    assert "agent_edit.py" in capsys.readouterr().out
    assert git(so, "show", "main:journal/today.md") == "work"          # a space goes straight to main
    assert git(co, "ls-tree", "--name-only", "main") == "README.md"    # code is never committed by the sync
    sync.run(root, state_dir=state)
    assert "agent_edit.py" not in capsys.readouterr().out               # printed once
    assert "agent_edit.py" in (state / "sync-attention.txt").read_text()  # still listed for the agent
    (core / "agent_edit.py").unlink()
    sync.run(root, state_dir=state)
    assert "agent_edit.py" not in (state / "sync-attention.txt").read_text()


def test_decided_B1_an_org_side_that_cannot_be_merged_is_dropped_and_the_agent_is_told_where_it_is(tmp_path):
    # An inbox file where this machine only added entries follows requirement 4 (owner, 13 December) instead.
    entry = lambda i: f"* TODO {i}\n  :PROPERTIES:\n  :ID: {i}\n  :END:\n"
    origin, a = make_origin(tmp_path, files={"org/projects.org": entry("x")})
    push_change(origin, tmp_path, "org/projects.org", entry("x") + entry("dup") + entry("dup"))  # cannot load
    write(a, "org/projects.org", entry("x") + entry("mine"))
    theirs = git(origin, "rev-parse", "--short", "main")
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert r["state"] == "synced", r
    assert git(origin, "show", "main:org/projects.org") + "\n" == entry("x") + entry("mine")
    note = next(n for n in r["notes"] if n.startswith("org/projects.org"))
    assert "dropped" in note and theirs in note and "follow-up" in note, note


def test_decided_B2_a_side_branch_is_a_failure_on_agent_machines_and_a_note_on_the_owners(tmp_path, capsys):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="s1")
    s1 = clone(o1, root / "1-one")
    registry(root, {"1-one": SPACE})
    git(s1, "checkout", "-q", "-b", "my-branch")
    state = tmp_path / "state"
    assert sync.run(root, state_dir=state, person=True) == 0
    assert (state / "sync-status.txt").read_text().startswith("OK sync")
    assert "my-branch" in capsys.readouterr().out
    assert sync.run(root, state_dir=state) == 1   # the same checkout on an agent's machine


def test_the_conflict_task_reaches_the_current_task_ledger(tmp_path, monkeypatch):
    """Built against the current core: the default conflict task goes through taskledger's own door."""
    L = sync.ledger_module()
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "tester@sandbox")
    origin, a = make_origin(tmp_path, name="5-space", files={".datacore/ledger-phase": "taskledger\n",
                                                            "journal.md": "start\n"})
    assert L.switched(a)
    push_change(origin, tmp_path, "journal.md", "start\ntheirs\n")
    write(a, "journal.md", "start\nmine\n")
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    tasks = [t for t in L.state_of(a)[0].values() if str(t.get("key", "")).startswith("conflict:")]
    assert len(tasks) == 1 and "5-space-a/journal.md" in tasks[0]["title"], tasks


def test_a_line_written_between_the_last_read_and_the_write_survives(tmp_path, monkeypatch):
    # Finding 5 (step 6 rerun): 1 of 696 lines was lost in the writer reproduction, written after the last
    # re-read and before the in-place write. When both sides only appended, the new lines are appended instead.
    origin, a = make_origin(tmp_path, files={"notes/shared.md": "s\n"})
    push_change(origin, tmp_path, "notes/shared.md", "s\ntheirs\n")
    real = sync.current

    def late(live):
        data = real(live)
        if live.name == "shared.md":
            with live.open("a") as h:
                h.write("late\n")
            monkeypatch.setattr(sync, "current", real)
        return data
    monkeypatch.setattr(sync, "current", late)
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    live = (a / "notes/shared.md").read_text()
    assert "late" in live and "theirs" in live, live


def test_a_deletion_someone_staged_is_not_committed_either(tmp_path):
    origin, a = make_origin(tmp_path, files={"keep.md": "k\n", "gone.md": "g\n"})
    git(a, "rm", "-q", "gone.md")
    write(a, "new.md", "n\n")
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    assert git(origin, "ls-tree", "--name-only", "main").split() == ["gone.md", "keep.md", "new.md"]


def test_a_sync_killed_between_moving_head_and_the_index_publishes_nothing_old(tmp_path):
    # Finding 6 (seed 4, invariant 7): the index still held the old ledger file, and the next run committed it.
    origin, a = make_origin(tmp_path, files={"ledger/b@b.jsonl": '{"n":1}\n'})
    push_change(origin, tmp_path, "ledger/b@b.jsonl", '{"n":1}\n{"n":2}\n')
    push_change(origin, tmp_path, "added.md", "added there\n")
    git(a, "fetch", "-q", "origin")
    write(a, "ledger/b@b.jsonl", '{"n":1}\n{"n":2}\n')  # the killed run wrote the files and moved HEAD, no more
    write(a, "added.md", "added there\n")
    git(a, "update-ref", "HEAD", "origin/main")
    before = git(origin, "rev-parse", "main^{tree}")
    sync.sync_repo(a, SPACE)
    assert git(origin, "rev-parse", "main^{tree}") == before
    assert git(a, "status", "--porcelain") == ""


# --- Moving the live files (follow-up, 7 December) -----------------------------------------------------

@pytest.mark.parametrize("moment", ["just before the swap", "handle opened before, written after"])
def test_a_line_written_while_a_file_is_replaced_survives(tmp_path, monkeypatch, moment):
    # Finding 8: 1 of 817 lines lost. An incoming insert in the middle means a rewrite, not an append.
    origin, a = make_origin(tmp_path, files={"notes/shared.md": "top\nbottom\n"})
    push_change(origin, tmp_path, "notes/shared.md", "top\ntheirs\nbottom\n")
    live, hit = a / "notes/shared.md", []
    real_replace, real_open = os.replace, Path.open

    def late(then):
        if hit:
            return then()
        hit.append(1)
        h = real_open(live, "a")
        if moment.startswith("just"):
            h.write("late\n"), h.close()
            return then()
        r = then()
        h.write("late\n"), h.close()
        return r
    monkeypatch.setattr(sync.os, "replace", lambda s, d: late(lambda: real_replace(s, d))
                        if Path(d) == live else real_replace(s, d))
    monkeypatch.setattr(Path, "open", lambda self, *x, **k: late(lambda: real_open(self, *x, **k))
                        if self == live and x and x[0] == "r+b" else real_open(self, *x, **k))
    assert sync.sync_repo(a, SPACE)["state"] == "synced"
    assert hit and live.read_text() == "top\ntheirs\nbottom\nlate\n"


def test_links_modes_names_and_folder_swaps_arrive_as_git_would_write_them(tmp_path):
    origin, a = make_origin(tmp_path, files={"target.md": "t\n", "was-dir/x.md": "x\n", "was-file": "f\n",
                                             "run.sh": "echo 1\n", "čšž naïve.md": "1\n", "[a].md": "1\n", "a.md": "1\n"})
    o = clone(origin, tmp_path / "o")
    (o / "link.md").symlink_to("target.md")
    (o / "run.sh").chmod(0o755)
    write(o, "new.sh", "echo 2\n")
    (o / "new.sh").chmod(0o755)
    write(o, "čšž naïve.md", "1\n2\n")
    write(o, "[a].md", "1\n2\n")
    write(o, "nova/žaba.md", "n\n")
    git(o, "rm", "-q", "-r", "was-dir", "was-file")
    write(o, "was-dir", "now a file\n")
    write(o, "was-file/y.md", "now a folder\n")
    git(o, "add", "-A")
    git(o, "commit", "-q", "-m", "all kinds")
    (o / "link.md").unlink()
    (o / "link.md").symlink_to("run.sh")
    git(o, "commit", "-q", "-am", "the link moves")
    git(o, "push", "-q", "origin", "main~1:main")
    for _ in range(2):  # first everything at once, then only the link's target
        assert sync.sync_repo(a, SPACE)["state"] == "synced"
        assert git(a, "status", "--porcelain") == ""
        assert git(a, "rev-parse", "HEAD") == git(origin, "rev-parse", "main")
        git(o, "push", "-q", "origin", "main")
    assert os.readlink(a / "link.md") == "run.sh" and (a / "target.md").read_text() == "t\n"


def test_an_incoming_binary_never_empties_an_ignored_file_that_is_here(tmp_path):
    origin, a = make_origin(tmp_path, files={".gitignore": "*.db\n"})
    write(a, "x.db", b"\0mine")
    o = clone(origin, tmp_path / "o")
    write(o, "x.db", b"\0theirs")
    git(o, "add", "-f", "x.db")
    git(o, "commit", "-q", "-m", "db")
    git(o, "push", "-q", "origin", "main")
    sync.sync_repo(a, SPACE)
    assert (a / "x.db").read_bytes() == b"\0mine"


def test_a_held_space_lock_keeps_a_running_task_clean_for_the_overnight_runner(tmp_path, monkeypatch):
    """taskrun.escaped holds a space when this machine commits a task's own files while the task runs."""
    sync.ledger_module()
    import taskrun
    origin, a = make_origin(tmp_path, files={"ledger/miles@m.jsonl": '{"n":1}\n', "org/inbox.org": "x\n"})
    point = lambda: {"branch": "main", "main": git(a, "rev-parse", taskrun.main_ref(a)), "head": git(a, "rev-parse", "HEAD"),
                     "writer": "miles@m", "is_person": lambda x: False, "same_agent": lambda x, y: x == y}
    token = point()
    write(a, "ledger/miles@m.jsonl", '{"n":1}\n{"n":2}\n')
    write(a, "org/inbox.org", "x\ny\n")
    with monkeypatch.context() as other:
        other.setenv("GIT_COMMITTER_EMAIL", "another-machine@example.invalid")
        push_change(origin, tmp_path, "theirs.md", "t\n")
    sync.sync_repo(a, SPACE)
    assert taskrun.escaped(a, token) == []             # the runner's own added lines and a clean merge pass
    write(a, "report.md", "the task's deliverable\n")
    holder = hold_in_another_process(a)                # what taskrun does while a task runs (its own process)
    try:
        assert sync.sync_repo(a, SPACE, wait=0.1)["state"] == "busy"
    finally:
        holder.kill()
        holder.wait()
    assert taskrun.escaped(a, token) == []
    sync.sync_repo(a, SPACE)
    assert taskrun.escaped(a, token) == ["report.md"]  # without the lock the space would be held


def test_a_json_conflict_keeps_one_whole_copy_never_a_join(tmp_path, monkeypatch):
    # Seen in the replay of real merges (75e8a7665c): both sides of a .json file joined is not JSON any more.
    origin, a = make_origin(tmp_path, files={"state.json": '{"n": 1}\n'})
    push_change(origin, tmp_path, "state.json", '{"n": 2}\n')
    write(a, "state.json", '{"n": 3}\n')
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert git(origin, "show", "main:state.json") == '{"n": 3}' and "dropped" in " ".join(r["notes"]), r
    push_change(origin, tmp_path, "state.json", '{"n": 4}\n')
    real = sync.merged_commit  # the writer rewrites the file while the sync runs
    monkeypatch.setattr(sync, "merged_commit", lambda *x, **k: (write(a, "state.json", '{"n": 5}\n'), real(*x, **k))[1])
    sync.sync_repo(a, SPACE)
    assert json.loads((a / "state.json").read_text()) == {"n": 5}


# --- Go-live requirements (owner, 13 December 2026; fat-loss step 8) ------------------------------
# 1 alert the first time it refuses and while it stays refused; 2 the task ledger is pushed even when other
# local commits are held; 3 one lock the overnight run honours (re-entrant in one process); 4 an inbox
# merge never brings back a processed entry; 5 the large-deletion hold names the command that clears it and
# alerts; 6 a file the commit hook refuses is left out and alerts.

def alerts_to(tmp_path, monkeypatch):
    sent = tmp_path / "alerts.txt"
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat >> {sent}; echo >> {sent}")
    return sent


def blocked(name="2-datacore", why="on branch x, not main"):
    return {"repo": f"/r/{name}", "name": name, "state": "blocked", "why": why, "notes": []}


def test_R1_the_first_refusal_alerts_and_a_lasting_one_alerts_again_each_day(tmp_path, monkeypatch):
    sent = alerts_to(tmp_path, monkeypatch)
    state = tmp_path / "state"
    t0 = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
    sync.report([blocked()], state, now=t0)
    assert sent.read_text().count("2-datacore") == 1, "the first refusal alerts"
    sync.report([blocked()], state, now=t0 + timedelta(hours=1))
    assert sent.read_text().count("2-datacore") == 1, "an hour later the same refusal is not alerted again"
    sync.report([blocked()], state, now=t0 + timedelta(hours=25))
    assert sent.read_text().count("2-datacore") == 2, "a day later it is still refused: alerted again"
    sync.report([], state, now=t0 + timedelta(hours=26))
    sync.report([blocked()], state, now=t0 + timedelta(hours=27))
    assert sent.read_text().count("2-datacore") == 3, "cleared and refused again: a new first refusal"


def test_R1_an_alert_that_cannot_be_sent_is_tried_again_next_run(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "exit 1")
    state = tmp_path / "state"
    sync.report([blocked()], state)
    sent = alerts_to(tmp_path, monkeypatch)
    sync.report([blocked()], state)
    assert "2-datacore" in sent.read_text()


def test_R1_calm_states_and_plain_notes_do_not_alert(tmp_path, monkeypatch):
    sent = alerts_to(tmp_path, monkeypatch)
    calm = {"repo": "/r/x", "name": "x", "state": "synced", "why": "", "notes": ["a.org: conflict settled (both sides kept)"]}
    sync.report([calm, {**calm, "state": "offline", "why": "offline: no route"}], tmp_path / "state")
    assert not sent.exists() or sent.read_text().strip() == ""


def test_R2_the_ledger_is_pushed_when_other_local_commits_are_held(tmp_path):
    files = {f"notes/n{i}.md": f"{i}\n" for i in range(12)}
    files["ledger/mac.jsonl"] = '{"n":1}\n'
    origin, a = make_origin(tmp_path, files=files)
    other = clone(origin, tmp_path / "o")
    for i in range(12):  # an incoming mass deletion holds the merge
        git(other, "rm", "-q", f"notes/n{i}.md")
    git(other, "commit", "-q", "-m", "oops")
    git(other, "push", "-q", "origin", "main")
    write(a, "journal/today.md", "session work\n")
    write(a, "ledger/mac.jsonl", '{"n":1}\n{"n":2}\n')
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked"
    assert git(origin, "show", "main:ledger/mac.jsonl") + "\n" == '{"n":1}\n{"n":2}\n', "the ledger went out"
    assert git(origin, "cat-file", "-e", "main:journal/today.md", check=False) == ""
    assert subprocess.run(["git", "-C", str(origin), "cat-file", "-e", "main:journal/today.md"]).returncode, \
        "nothing but the ledger was published"
    assert any("ledger" in n and "pushed" in n for n in r["notes"]), r
    assert len(list((a / "notes").glob("*.md"))) == 12


def test_R2_the_ledger_is_pushed_from_a_checkout_off_its_branch(tmp_path):
    origin, a = make_origin(tmp_path, files={"ledger/mac.jsonl": '{"n":1}\n', "log/mac/x.jsonl": ""})
    git(a, "checkout", "-q", "-b", "side")
    write(a, "ledger/mac.jsonl", '{"n":1}\n{"n":2}\n{"n":')
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "on branch side" in r["why"]
    assert git(origin, "show", "main:ledger/mac.jsonl") + "\n" == '{"n":1}\n{"n":2}\n', "whole lines only"
    assert git(a, "symbolic-ref", "--short", "HEAD") == "side", "the checkout is left as it was"


def test_R2_a_ledger_file_that_does_not_extend_the_published_one_is_not_pushed(tmp_path):
    origin, a = make_origin(tmp_path, files={"ledger/mac.jsonl": '{"n":1}\n'})
    push_change(origin, tmp_path, "ledger/mac.jsonl", '{"n":1}\n{"n":9}\n')
    git(a, "checkout", "-q", "-b", "side")
    write(a, "ledger/mac.jsonl", '{"n":1}\n{"n":2}\n')
    sync.sync_repo(a, SPACE)
    assert git(origin, "show", "main:ledger/mac.jsonl") + "\n" == '{"n":1}\n{"n":9}\n'


def test_R3_the_lock_is_re_entrant_in_one_process_and_says_who_holds_it(tmp_path):
    origin, a = make_origin(tmp_path)
    assert not sync.held(a)
    with sync.lock(a):
        assert sync.held(a)
        with sync.lock(a, wait=0):  # the overnight run holds it and syncs inside: no deadlock
            r = sync.sync_repo(a, SPACE, wait=0)
        assert r["state"] in ("current", "synced"), r
    assert not sync.held(a)


INBOX_BASE = "#+TITLE: Inbox\n* Inbox\n** TODO A\n:PROPERTIES:\n:ID: a1\n:END:\n** TODO B\n:PROPERTIES:\n:ID: b1\n:END:\n"


def test_R4_inbox_remote_processed_entries_plus_this_machines_added_ones(tmp_path):
    theirs = "#+TITLE: Inbox\n* Inbox\n** TODO A\n:PROPERTIES:\n:ID: a1\n:END:\n"  # B was processed there
    ours = INBOX_BASE + "** TODO C\ncaptured here, no id\n** TODO D\n:PROPERTIES:\n:ID: d1\n:END:\n"
    merged = sync.inbox_merge(INBOX_BASE, ours, theirs)
    assert merged == theirs + "** TODO C\ncaptured here, no id\n** TODO D\n:PROPERTIES:\n:ID: d1\n:END:\n"
    assert ":ID: b1" not in merged, "a processed entry never comes back"


def test_R4_inbox_rule_applies_only_when_this_machine_only_added(tmp_path):
    ours = INBOX_BASE.replace("** TODO B", "** DONE B")
    assert sync.inbox_merge(INBOX_BASE, ours, "#+TITLE: Inbox\n* Inbox\n") is None


def test_R4_an_inbox_conflict_in_a_sync_never_brings_back_a_processed_entry(tmp_path):
    origin, a = make_origin(tmp_path, files={"org/inbox.org": INBOX_BASE})
    processed = INBOX_BASE.split("** TODO B")[0]
    push_change(origin, tmp_path, "org/inbox.org", processed)  # B processed (removed) on another machine
    write(a, "org/inbox.org", INBOX_BASE + "** TODO C\n:PROPERTIES:\n:ID: c1\n:END:\n")
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    assert r["state"] == "synced", r
    text = git(origin, "show", "main:org/inbox.org")
    assert ":ID: b1" not in text and ":ID: c1" in text and ":ID: a1" in text


def test_R4_inbox_entries_a_duplicate_id_side_still_never_resurrects(tmp_path):
    dup = INBOX_BASE + "** TODO A again\n:PROPERTIES:\n:ID: a1\n:END:\n"
    theirs = "#+TITLE: Inbox\n* Inbox\n"
    merged = sync.inbox_merge(INBOX_BASE, dup, theirs)
    assert merged is not None and ":ID: b1" not in merged


def test_inbox_contract_invalid_ids_keep_local_copy_and_report_remote_history(tmp_path):
    origin, local = make_origin(tmp_path, files={"org/inbox.org": INBOX_BASE})
    push_change(origin, tmp_path, "org/inbox.org", INBOX_BASE.split("** TODO B")[0])
    remote_ref = git(origin, "rev-parse", "--short", "main")
    duplicate = INBOX_BASE + "** TODO B again\n:PROPERTIES:\n:ID: b1\n:END:\n"
    write(local, "org/inbox.org", duplicate)
    reviews = []
    result = sync.sync_repo(local, SPACE, file_task=lambda *args: reviews.append(args))
    assert result["state"] == "synced", result
    assert (local / "org/inbox.org").read_text() == duplicate
    assert len(reviews) == 1
    assert "duplicate inbox IDs" in reviews[0][1] and remote_ref in reviews[0][1]
    assert git(origin, "show", f"{remote_ref}:org/inbox.org") + "\n" == INBOX_BASE.split("** TODO B")[0]


def test_R5_the_deletion_hold_names_the_command_that_clears_it_and_alerts(tmp_path, monkeypatch):
    sent = alerts_to(tmp_path, monkeypatch)
    files = {f"notes/n{i}.md": f"{i}\n" for i in range(12)}
    origin, a = make_origin(tmp_path, files=files)
    other = clone(origin, tmp_path / "o")
    for i in range(12):
        git(other, "rm", "-q", f"notes/n{i}.md")
    git(other, "commit", "-q", "-m", "oops")
    git(other, "push", "-q", "origin", "main")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked"
    assert f"git -C {a} merge origin/main" in r["why"], r["why"]
    sync.report([r], tmp_path / "state")
    assert f"git -C {a} merge origin/main" in sent.read_text()


def test_R6_a_file_the_hook_refuses_is_left_out_and_alerts(tmp_path, monkeypatch):
    sent = alerts_to(tmp_path, monkeypatch)
    origin, a = make_origin(tmp_path)
    hook = a / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit diff --cached --name-only | grep -q '^bad' && "
                    "{ echo 'credential rule' >&2; exit 1; }\nexit 0\n")
    hook.chmod(0o755)
    write(a, "bad.md", "AKIA...\n")
    write(a, "good.md", "fine\n")
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "synced"
    sync.report([r], tmp_path / "state")
    assert "bad.md" in sent.read_text() and "hook" in sent.read_text()
    assert git(origin, "show", "main:good.md") == "fine"


def test_R6_the_committed_count_is_reported(tmp_path):
    origin, a = make_origin(tmp_path)
    write(a, "one.md", "1\n")
    write(a, "two.md", "2\n")
    assert sync.sync_repo(a, SPACE)["committed"] == 2


# --- The switch: a marker per repository, an off switch per machine (fat-loss steps 11 and 12) -------

def test_switch_a_space_by_its_own_marker_code_by_the_roots_and_off_per_machine(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    space, module = root / "2-datacore", root / ".datacore" / "modules" / "dev"
    for d in (space / ".datacore", module):
        d.mkdir(parents=True)
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    assert not sync.switched(space, root, "knowledge")
    (space / ".datacore" / "sync-phase").write_text("gitsync\n")
    assert sync.switched(space, root, "knowledge")
    assert not sync.switched(module, root, "code"), "code follows the root's marker"
    (root / ".datacore" / "sync-phase").write_text("gitsync\n")
    assert sync.switched(module, root, "code") and sync.switched(root, root, "code")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "gitsync-off").write_text("unexplained difference\n")
    assert not sync.switched(space, root, "knowledge") and not sync.switched(module, root, "code")



# --- Review round 1 (independent reviewer, 13 December), each written failing first ---------------------

def test_review1_the_ledger_push_never_brings_back_a_file_the_remote_deleted(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "me@here")
    files = {f"notes/n{i}.md": f"{i}\n" for i in range(12)}
    files["log/other@there/old.jsonl"] = '{"n":1}\n'
    origin, a = make_origin(tmp_path, files=files)
    other = clone(origin, tmp_path / "o")
    for p in [*files]:
        git(other, "rm", "-q", p)
    git(other, "commit", "-q", "-m", "removed, held as a loss here")
    git(other, "push", "-q", "origin", "main")
    write(a, "ledger/me@here.jsonl", '{"n":1}\n')
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked"
    tree = git(origin, "ls-tree", "-r", "--name-only", "main").split()
    assert "log/other@there/old.jsonl" not in tree, "another writer's deleted file came back"
    assert "ledger/me@here.jsonl" in tree, "this machine's own new ledger file still goes out"


@pytest.mark.parametrize("err", [
    "error: failed to push some refs to 'github.com:o/r.git'",
    "remote: error: hook declined to update refs/heads/main\n ! [remote rejected] main -> main (hook declined)",
])
def test_review1_a_refused_push_is_not_offline(err):
    assert not sync.is_offline(err)


def test_review1_a_push_the_pre_push_hook_refuses_is_held_and_alerted(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path)
    hook = a / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho 'secret scanner: refused' >&2\nexit 1\n")
    hook.chmod(0o755)
    write(a, "ledger/me@here.jsonl", '{"n":1}\n')
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked", r


def test_review1_an_unreadable_file_is_held_back_and_the_rest_syncs(tmp_path):
    origin, a = make_origin(tmp_path)
    write(a, "secret.md", "x\n")
    (a / "secret.md").chmod(0)
    write(a, "fine.md", "fine\n")
    try:
        r = sync.sync_repo(a, SPACE)
    finally:
        (a / "secret.md").chmod(0o644)
    assert r["state"] == "synced" and any("secret.md" in n for n in r["notes"]), r
    assert git(origin, "show", "main:fine.md") == "fine"


def test_review1_a_crash_inside_one_repository_is_a_result_never_an_exception(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path)
    monkeypatch.setattr(sync, "commit_work", lambda repo: 1 / 0)
    r = sync.sync_repo(a, SPACE)
    assert r["state"] == "blocked" and "ZeroDivisionError" in r["why"]


def test_review1_a_run_of_named_repositories_keeps_the_others_records(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    root.mkdir()
    o1, _ = make_origin(tmp_path, name="s1")
    clone(o1, root / "1-one")
    registry(root, {"1-one": SPACE})
    st = tmp_path / "state"
    sync.report([blocked("0-personal")], st, partial=True)
    sync.run(root, names=["1-one"], state_dir=st)
    assert "0-personal" in (st / "sync-attention.txt").read_text()


def test_review1_an_inbox_capture_during_the_sync_never_brings_back_a_processed_entry(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={"org/inbox.org": INBOX_BASE})
    processed = INBOX_BASE.split("** TODO B")[0]
    push_change(origin, tmp_path, "org/inbox.org", processed)  # B processed on another machine
    late_write(monkeypatch, a, "org/inbox.org", "** TODO N\n:PROPERTIES:\n:ID: n1\n:END:\n")
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: None)
    live = (a / "org/inbox.org").read_text()
    assert ":ID: n1" in live and ":ID: b1" not in live, (r, live)


def test_review1_the_lock_refuses_a_folder_that_is_not_a_repository(tmp_path):
    with pytest.raises(RuntimeError):
        with sync.lock(tmp_path):
            pass


def test_review1_the_clear_command_quotes_the_path(tmp_path):
    files = {f"notes/n{i}.md": f"{i}\n" for i in range(12)}
    origin, a = make_origin(tmp_path, name="my space", files=files)
    other = clone(origin, tmp_path / "o")
    for i in range(12):
        git(other, "rm", "-q", f"notes/n{i}.md")
    git(other, "commit", "-q", "-m", "oops")
    git(other, "push", "-q", "origin", "main")
    r = sync.sync_repo(a, SPACE)
    assert f"git -C '{a}' merge origin/main" in r["why"], r["why"]


def test_review1_a_log_file_conflict_after_a_ledger_push_files_no_task(tmp_path):
    origin, a = make_origin(tmp_path, files={"log/me/x.jsonl": '{"n":1}\n'})
    push_change(origin, tmp_path, "log/me/x.jsonl", '{"n":1}\n{"n":2}\n')
    write(a, "log/me/x.jsonl", '{"n":1}\n{"n":2}\n{"n":3}\n')
    git(a, "add", "-A")
    git(a, "commit", "-q", "-m", "here")
    tasks = []
    r = sync.sync_repo(a, SPACE, file_task=lambda *x: tasks.append(x))
    assert r["state"] == "synced" and tasks == [], (r, tasks)
    assert git(origin, "show", "main:log/me/x.jsonl") + "\n" == '{"n":1}\n{"n":2}\n{"n":3}\n'



# --- Review round 2 -------------------------------------------------------------------------------------

@pytest.mark.parametrize("err", [
    "ssh: connect to host x port 22: Network is down\nfatal: Could not read from remote repository.",
    "ssh: connect to host x port 22: Host is down\nfatal: Could not read from remote repository.",
    "fatal: the remote end hung up unexpectedly",
    "error: RPC failed; curl 56 Recv failure\nfatal: early EOF",
    "ssh: connect to host x port 22: Undefined error: 0\nfatal: Could not read from remote repository.",
])
def test_review2_an_unknown_network_failure_is_offline_never_a_refusal(err):
    assert sync.is_offline(err), sync.network_reason(err)


def test_review2_a_file_that_vanishes_while_it_is_examined_is_not_a_crash(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path)
    write(a, "gone.md", "x\n")
    write(a, "fine.md", "fine\n")
    real = Path.stat

    def vanishing(self, *args, **kw):
        if self.name == "gone.md":
            raise FileNotFoundError(2, "No such file or directory")
        return real(self, *args, **kw)
    monkeypatch.setattr(Path, "stat", vanishing)
    r = sync.sync_repo(a, SPACE)
    monkeypatch.setattr(Path, "stat", real)
    assert r["state"] == "synced", r
    assert git(origin, "show", "main:fine.md") == "fine"


def test_review2_without_a_command_the_alert_takes_the_job_checks_telegram_route(tmp_path, monkeypatch):
    import alert_route
    monkeypatch.delenv("DATACORE_ALERT_COMMAND")
    monkeypatch.setenv("DATACORE_ALERTS_FILE", str(tmp_path / "none.yaml"))
    sent = []
    monkeypatch.setattr(alert_route, "send_telegram", lambda text, **_: sent.append(text) or True)
    sync.report([blocked()], tmp_path / "state")
    assert sent and "2-datacore" in sent[0]


def test_review2_reports_on_one_machine_wait_for_each_other(tmp_path):
    import fcntl, threading
    st = tmp_path / "state"
    st.mkdir()
    held = open(st / "sync-report.lock", "a")
    fcntl.flock(held, fcntl.LOCK_EX)  # another sync is reporting
    done = threading.Event()
    t = threading.Thread(target=lambda: (sync.report([blocked()], st), done.set()))
    t.start()
    try:
        assert not done.wait(0.5), "the report did not wait for the other one"
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()
    assert done.wait(10)
