"""The side-by-side comparison of the old sync and the one door on this machine's real spaces (fat-loss step 10).

Each space is copied into a scratch folder (its uncommitted files included) with its own copy of the remote;
the old cycle runs on one copy, the one door on the other, and what each published is compared path by path.
A difference outside the registry of explained classes is unexplained: the daily run then writes this
machine's off switch (owner, 13 December 2026)."""
import json
from pathlib import Path
import subprocess

import pytest

import gitsync
import gitsync_compare as C
from tests.test_gitsync import clone, git, make_origin, private_home, push_change, write  # noqa: F401


@pytest.fixture
def root(tmp_path, monkeypatch):
    origin, a = make_origin(tmp_path, files={".datacore/config.yaml": "name: x\n", ".datacore/ledger-phase": "taskledger\n",
                                             "ledger/w@mac.jsonl": '{"n":1}\n', "org/inbox.org": "* Inbox\n"})
    r = tmp_path / "Data"
    r.mkdir()
    space = r / "2-space"
    a.rename(space)
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "cat > /dev/null")
    return r, space, origin


def snapshot(space):
    return (git(space, "rev-parse", "HEAD"), git(space, "status", "--porcelain"), (space / "ledger/w@mac.jsonl").read_text())


def test_the_comparison_leaves_the_live_space_and_its_remote_untouched(root, tmp_path):
    r, space, origin = root
    write(space, "journal/today.md", "session\n")
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    before, remote = snapshot(space), git(origin, "rev-parse", "main")
    C.compare_space(space, tmp_path / "work")
    assert snapshot(space) == before and git(origin, "rev-parse", "main") == remote


def test_session_work_the_old_cycle_leaves_is_an_explained_difference(root, tmp_path):
    r, space, origin = root
    write(space, "journal/today.md", "session\n")
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [], out
    assert any(d["path"] == "journal/today.md" and d["class"] == "spaces-straight-to-main" for d in out["differences"])


def test_a_ledger_line_only_one_side_published_is_unexplained(root, tmp_path, monkeypatch):
    r, space, origin = root
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    real = gitsync.sync_repo
    monkeypatch.setattr(C, "new_door", lambda copy, state: (subprocess.run(["git", "-C", str(copy), "checkout", "--", "ledger"]),
                                                           real(copy, "knowledge"))[1])
    out = C.compare_space(space, tmp_path / "work")
    assert [d["path"] for d in out["unexplained"]] == ["ledger/w@mac.jsonl"], out


def test_the_daily_run_writes_the_off_switch_on_an_unexplained_difference_once_a_day(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    calls = []
    monkeypatch.setattr(C, "compare_space", lambda s, w: (calls.append(s), {"space": str(s), "differences": [],
                                                                            "unexplained": [{"path": "x"}]})[1])
    assert C.daily(r) == 1
    assert (st / "gitsync-off").exists() and len(calls) == 1
    saved = list((st / "gitsync-compare").glob("*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text())["unexplained"] == 1
    assert C.daily(r) == 0 and len(calls) == 1, "once a day: the second run of the day does nothing"


def test_a_clean_daily_run_leaves_the_switch_on(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    write(space, "journal/today.md", "session\n")
    assert C.daily(r) == 0
    assert not (st / "gitsync-off").exists()


@pytest.mark.skipif(subprocess.run(["git", "lfs", "version"], capture_output=True).returncode != 0, reason="needs git-lfs")
def test_a_space_with_large_file_storage_can_be_compared(tmp_path, monkeypatch):
    # Seen on the Mac's forge space (13 December): the scratch copy's checkout ran the LFS smudge filter, which
    # cannot fetch from the live checkout, and the whole space could not be compared.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))  # the suite's own global config is empty
    for k, v in (("process", "git-lfs filter-process"), ("required", "true"), ("clean", "git-lfs clean -- %f"),
                 ("smudge", "git-lfs smudge -- %f")):
        subprocess.run(["git", "config", "--global", f"filter.lfs.{k}", v], check=True)
    origin, a = make_origin(tmp_path, files={".gitattributes": "*.png filter=lfs diff=lfs merge=lfs -text\n",
                                             ".datacore/config.yaml": "name: x\n"})
    write(a, "pic.png", b"\x89PNG not really\x00")
    git(a, "add", "pic.png")
    git(a, "commit", "-q", "-m", "lfs")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    with monkeypatch.context() as m:
        m.setenv("GIT_LFS_SKIP_PUSH", "1")  # the large file stays in this checkout's own store, as on a real host
        git(a, "push", "-q", "origin", "main")
    import shutil
    shutil.rmtree(a / ".git" / "lfs" / "objects")  # as on the Mac: the large file was never downloaded here
    out = C.compare_space(a, tmp_path / "work")
    assert out["unexplained"] == [], out


def test_both_doors_start_from_one_snapshot_even_when_the_space_moves_meanwhile(root, tmp_path, monkeypatch):
    # Seen on the Mac's plur space (13 December): the live hourly cycle committed a log line between the two
    # copies, so only one side had it to publish, an unexplained difference that was not a difference.
    r, space, origin = root
    write(space, "log/w@mac/2026-12.jsonl", '{"n":1}\n')
    real = C.old_door

    def old_then_live_moves(copy, state):
        out = real(copy, state)
        write(space, "log/w@mac/2026-12.jsonl", '{"n":1}\n{"n":2}\n')
        git(space, "add", "-A")
        git(space, "commit", "-q", "-m", "the live cycle")
        return out
    monkeypatch.setattr(C, "old_door", old_then_live_moves)
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [], out


@pytest.mark.skipif(subprocess.run(["git", "lfs", "version"], capture_output=True).returncode != 0, reason="needs git-lfs")
def test_plain_files_the_attributes_send_to_large_file_storage_are_not_a_difference(tmp_path, monkeypatch):
    # Seen on the Mac's forge and fds spaces (13 December): files committed as plain files before their
    # .gitattributes sent them to large-file storage. The copy's fresh checkout re-reads them, so the one door
    # committed them as pointers; the live checkout does not list them as changed, so the live door would not.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    for k, v in (("process", "git-lfs filter-process"), ("required", "true"), ("clean", "git-lfs clean -- %f"),
                 ("smudge", "git-lfs smudge -- %f")):
        subprocess.run(["git", "config", "--global", f"filter.lfs.{k}", v], check=True)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    origin, a = make_origin(tmp_path, files={f"art/p{i}.png": f"\x89PNG plain {i}\x00" for i in range(3)})
    import time
    time.sleep(1.1)  # as on a real host: the index was written well after the files, so git trusts their stat
    git(a, "update-index", "--really-refresh")
    write(a, ".gitattributes", "*.png filter=lfs diff=lfs merge=lfs -text\n")
    git(a, "add", ".gitattributes")
    git(a, "commit", "-q", "-m", "attributes")
    with monkeypatch.context() as m:
        m.setenv("GIT_LFS_SKIP_PUSH", "1")
        git(a, "push", "-q", "origin", "main")
    assert git(a, "status", "--porcelain") == ""
    out = C.compare_space(a, tmp_path / "work")
    assert out["unexplained"] == [] and not any(d["path"].startswith("art/") for d in out["differences"]), out



def test_review1_a_comparison_that_could_not_run_alerts_and_leaves_the_switch_on(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat >> {tmp_path / 'alerts.txt'}")
    monkeypatch.setattr(C, "compare_space", lambda s, w: 1 / 0)
    assert C.daily(r) == 0
    assert not (st / "gitsync-off").exists()
    assert "could not" in (tmp_path / "alerts.txt").read_text()


def test_review1_the_off_switch_is_alerted(root, tmp_path, monkeypatch):
    r, space, origin = root
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat >> {tmp_path / 'alerts.txt'}")
    monkeypatch.setattr(C, "compare_space", lambda s, w: {"space": str(s), "differences": [], "unexplained": [{"path": "x"}]})
    assert C.daily(r) == 1
    assert "switched back" in (tmp_path / "alerts.txt").read_text()


def test_review1_a_published_file_that_is_not_the_live_files_content_is_unexplained(root, tmp_path, monkeypatch):
    r, space, origin = root
    write(space, "journal/today.md", "session\n")
    real = C.new_door

    def door_that_changes_it(copy, state):
        write(copy, "journal/today.md", "something else\n")
        return real(copy, state)
    monkeypatch.setattr(C, "new_door", door_that_changes_it)
    out = C.compare_space(space, tmp_path / "work")
    assert [d["path"] for d in out["unexplained"]] == ["journal/today.md"], out


def test_the_old_cycles_own_warning_about_old_ledger_writes_is_explained(root, tmp_path, monkeypatch):
    # Seen on the Mac's plur space (13 December): the old cycle writes a warning line into this machine's log
    # for each old-ledger commit made after the switch. Its copy has no record of having reported them, so it
    # writes them again and publishes that log; the one door writes no such line.
    r, space, origin = root
    real = C.old_door

    def old_with_warning(copy, state):
        with (copy / "log/w@mac/2026-12.jsonl").open("a") as h:
            h.write('{"data":{"text":"the old ledger was written after the switch (a host still on an older '
                    'core?): 13c296ed4 x"},"type":"warning","writer":"w@mac"}\n')
        return real(copy, state)
    (space / "log/w@mac").mkdir(parents=True)
    write(space, "log/w@mac/2026-12.jsonl", '{"type":"run"}\n')
    git(space, "add", "-A")
    git(space, "commit", "-q", "-m", "log")
    git(space, "push", "-q", "origin", "main")
    monkeypatch.setattr(C, "old_door", old_with_warning)
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [] and [d["class"] for d in out["differences"]] == ["old-cycle-warning"], out


def test_a_repository_that_is_not_a_space_is_not_compared(root, tmp_path, monkeypatch):
    # Seen on the overnight machine (13 December): `<space>-archive` folders are git repositories with no
    # commits and no space marker; the comparison tried them and failed.
    r, space, origin = root
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    subprocess.run(["git", "init", "-q", str(r / "4-forge-archive")], check=True)
    doc, out = C.run(r)
    assert [Path(s["space"]).name for s in doc["spaces"]] == ["2-space"] and doc["failed"] == []


def test_a_writer_file_the_old_cycle_never_saw_is_an_explained_difference(root, tmp_path):
    # Seen on the overnight machine (13 December): the old cycle reads `git status` through a helper that strips
    # the output, so a modified file listed first loses its leading space and its writer is never committed
    # (taskledger.changed_writers). The one door publishes the file's whole lines.
    r, space, origin = root
    (space / "log/aaa@m").mkdir(parents=True)
    write(space, "log/aaa@m/2026-12.jsonl", '{"n":1}\n')
    git(space, "add", "-A")
    git(space, "commit", "-q", "-m", "log")
    git(space, "push", "-q", "origin", "main")
    write(space, "log/aaa@m/2026-12.jsonl", '{"n":1}\n{"n":2}\n{"n":')
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [], out
    assert [d["class"] for d in out["differences"]] == ["old-cycle-missed-a-writer"], out


def _log_space(space):
    (space / "log/aaa@m").mkdir(parents=True)
    write(space, "log/aaa@m/2026-12.jsonl", '{"n":1}\n')
    git(space, "add", "-A")
    git(space, "commit", "-q", "-m", "log")
    git(space, "push", "-q", "origin", "main")
    write(space, "log/aaa@m/2026-12.jsonl", '{"n":1}\n{"n":2}\n')


def test_review4_a_live_append_while_the_doors_run_is_not_a_difference(root, tmp_path, monkeypatch):
    r, space, origin = root
    _log_space(space)
    real = C.old_door

    def old_while_a_writer_appends(copy, state):
        with (space / "log/aaa@m/2026-12.jsonl").open("a") as h:  # the live writer keeps going
            h.write('{"n":3}\n')
        write(space, "journal/later.md", "written after the snapshot\n")
        return real(copy, state)
    monkeypatch.setattr(C, "old_door", old_while_a_writer_appends)
    out = C.compare_space(space, tmp_path / "work")
    assert out["unexplained"] == [], out


def test_review4_a_door_that_changes_a_published_log_line_is_unexplained(root, tmp_path, monkeypatch):
    r, space, origin = root
    _log_space(space)
    real = C.new_door

    def door_that_rewrites(copy, state):
        write(copy, "log/aaa@m/2026-12.jsonl", '{"n":1}\n{"n":999}\n')
        return real(copy, state)
    monkeypatch.setattr(C, "new_door", door_that_rewrites)
    out = C.compare_space(space, tmp_path / "work")
    assert [d["path"] for d in out["unexplained"]] == ["log/aaa@m/2026-12.jsonl"], out


def test_review4_a_broken_registry_still_compares_the_spaces(root, tmp_path, monkeypatch):
    r, space, origin = root
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(C.G, "registry", lambda root: 1 / 0)
    doc, out = C.run(r)
    assert [Path(s["space"]).name for s in doc["spaces"]] == ["2-space"]


def _code_env(tmp_path, monkeypatch):
    """A Data root (itself a code repo) with one code module and one manual code module."""
    root_origin, root_repo = make_origin(tmp_path / "root-src", name="core", files={
        "README.md": "core\n",
        ".datacore/registry/repositories.yaml": (
            "repositories:\n"
            "  '<root>':\n    category: code\n    repo: core\n"
            "  .datacore/modules/mod:\n    category: code\n    repo: mod\n"
            "  .datacore/modules/hand:\n    category: code\n    repo: hand\n"
        ),
    })
    r = tmp_path / "Data"
    root_repo.rename(r)
    mod_origin, mod_repo = make_origin(tmp_path / "mod-src", name="mod", files={"app.py": "v1\n"})
    mod = r / ".datacore" / "modules" / "mod"
    mod.parent.mkdir(parents=True, exist_ok=True)
    mod_repo.rename(mod)
    _, hand_repo = make_origin(tmp_path / "hand-src", name="hand", files={
        "app.py": "v1\n", ".datacore/sync-phase": "manual\n",
    })
    hand = r / ".datacore" / "modules" / "hand"
    hand_repo.rename(hand)
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "cat > /dev/null")
    return r, root_origin, mod, mod_origin


def test_code_repos_finds_root_and_modules_and_skips_by_hand(tmp_path, monkeypatch):
    r, _, mod, _ = _code_env(tmp_path, monkeypatch)
    assert C.code_repos(r) == [r, mod]
    assert C.code_repos(r, only=("mod",)) == [mod]


def test_compare_code_takes_clean_pull_without_touching_live_repo(tmp_path, monkeypatch):
    r, _, mod, mod_origin = _code_env(tmp_path, monkeypatch)
    push_change(mod_origin, tmp_path / "other", "app.py", "v2\n")
    git(mod, "fetch", "-q", "origin")
    before_head, before_remote = git(mod, "rev-parse", "HEAD"), git(mod_origin, "rev-parse", "main")
    work = tmp_path / "group-writable-work"
    work.mkdir(mode=0o775)
    work.chmod(0o775)  # simulates Ubuntu umask 0002 on ~/.datacore/state/gitsync-compare
    out = C.compare_code(mod, work)
    assert out["unexplained"] == [] and out["differences"] == [], out
    assert out["new"]["state"] == "synced", out
    assert git(mod, "rev-parse", "HEAD") == before_head and git(mod_origin, "rev-parse", "main") == before_remote


def test_compare_code_explains_old_fleet_sync_pushing_uncommitted_edits(tmp_path, monkeypatch):
    r, _, mod, _ = _code_env(tmp_path, monkeypatch)
    write(mod, "draft.py", "local work\n")
    out = C.compare_code(mod, tmp_path / "work")
    assert out["unexplained"] == [], out
    assert any(d["path"] == "draft.py" and d["class"] == "code-never-pushes" for d in out["differences"]), out


def test_compare_code_flags_new_door_push_or_missed_pull_as_unexplained(tmp_path, monkeypatch):
    r, _, mod, mod_origin = _code_env(tmp_path, monkeypatch)
    push_change(mod_origin, tmp_path / "other", "app.py", "v2\n")
    git(mod, "fetch", "-q", "origin")
    # Case 1: new door fails to pull a clean incoming commit that old took
    monkeypatch.setattr(C, "new_code_door", lambda copy, state: C.G.result(copy, "current"))
    out_missed = C.compare_code(mod, tmp_path / "work1")
    assert out_missed["unexplained"], out_missed

    # Case 2: new door pushes to origin on a code repo
    def rogue_push(copy, state):
        git(copy, "merge", "--ff-only", "origin/main")
        write(copy, "rogue.py", "oops\n")
        git(copy, "add", "rogue.py")
        git(copy, "commit", "-q", "-m", "rogue")
        git(copy, "push", "-q", "origin", "main")
        return C.G.result(copy, "synced")
    monkeypatch.setattr(C, "new_code_door", rogue_push)
    out_pushed = C.compare_code(mod, tmp_path / "work2")
    assert any(d["path"] == "rogue.py" for d in out_pushed["unexplained"]), out_pushed


def test_daily_compares_code_repos_and_trips_off_switch_on_unexplained_code_diff(tmp_path, monkeypatch):
    r, _, mod, _ = _code_env(tmp_path, monkeypatch)
    st = tmp_path / "state"
    monkeypatch.setenv("DATACORE_STATE", str(st))
    monkeypatch.setattr(C, "compare_code", lambda repo, work: {
        "space": str(repo), "category": "code", "differences": [{"path": "x", "class": None}],
        "unexplained": [{"path": "x", "class": None}],
    })
    assert C.daily(r) == 1
    assert (st / "gitsync-off").exists()


def test_private_resolves_symlinked_tmpdir(tmp_path, monkeypatch):
    import os
    import tempfile
    import file_utils
    real_tmp = tmp_path / "real_tmp"
    real_tmp.mkdir(mode=0o700)
    link_tmp = tmp_path / "link_tmp"
    link_tmp.symlink_to(real_tmp)
    monkeypatch.setenv("TMPDIR", str(link_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    with C.private(off=False):
        st = Path(os.environ["DATACORE_STATE"])
        assert st == st.resolve() and st.parent == real_tmp.resolve()
        file_utils.private_state_directory("sync")


def test_compare_code_flags_clobbered_edit_local_commit_crash_and_extra_ref(tmp_path, monkeypatch):
    r, _, mod, _ = _code_env(tmp_path, monkeypatch)
    write(mod, "draft.py", "keep me\n")

    # A: clobbers/deletes uncommitted edit
    def clobber(copy, state):
        (copy / "draft.py").unlink()
        return C.G.result(copy, "current")
    monkeypatch.setattr(C, "new_code_door", clobber)
    out_a = C.compare_code(mod, tmp_path / "wA")
    assert any(d["path"] == "draft.py" for d in out_a["unexplained"]), out_a

    # B: makes an unauthorized local commit without pushing
    def local_commit(copy, state):
        git(copy, "add", "draft.py")
        git(copy, "commit", "-q", "-m", "unauthorized")
        return C.G.result(copy, "synced")
    monkeypatch.setattr(C, "new_code_door", local_commit)
    out_b = C.compare_code(mod, tmp_path / "wB")
    assert out_b["unexplained"], out_b

    # C: crashes on an up-to-date repo (including deceptive "in progress" text)
    monkeypatch.setattr(C, "new_code_door", lambda copy, state: C.G.result(copy, "blocked", "crashed: RuntimeError: merge in progress"))
    out_c = C.compare_code(mod, tmp_path / "wC")
    assert out_c["unexplained"], out_c

    # D: pushes an extra branch to origin
    def push_side(copy, state):
        git(copy, "push", "-q", "origin", "HEAD:refs/heads/rogue")
        return C.G.result(copy, "current")
    monkeypatch.setattr(C, "new_code_door", push_side)
    out_d = C.compare_code(mod, tmp_path / "wD")
    assert out_d["unexplained"], out_d


def test_compare_code_rejects_false_safe_pull_block(tmp_path, monkeypatch):
    r, _, mod, mod_origin = _code_env(tmp_path, monkeypatch)
    push_change(mod_origin, tmp_path / "other", "app.py", "v2\n")
    git(mod, "fetch", "-q", "origin")
    # Clean repo, yet new door falsely claims uncommitted overlap -> must be UNEXPLAINED
    monkeypatch.setattr(C, "new_code_door", lambda copy, state: C.G.result(copy, "blocked", "the update changes uncommitted files: app.py"))
    out = C.compare_code(mod, tmp_path / "work")
    assert out["unexplained"], out


def test_compare_code_explains_real_safe_pull_block_on_overlapping_edit(tmp_path, monkeypatch):
    r, _, mod, mod_origin = _code_env(tmp_path, monkeypatch)
    push_change(mod_origin, tmp_path / "other", "app.py", "v2\n")
    git(mod, "fetch", "-q", "origin")
    write(mod, "app.py", "local conflicting edit\n")
    out = C.compare_code(mod, tmp_path / "work")
    assert out["unexplained"] == [], out
    assert out["new"]["state"] == "blocked", out
    assert "uncommitted files" in out["new"]["why"], out
