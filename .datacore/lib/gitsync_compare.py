#!/usr/bin/env python3
"""The old sync and the one door side by side on this machine's real spaces (fat-loss step 10, DIP-0051).

    gitsync_compare.py run   [--root DIR] [--repo NAME ...]   compare now; print and save the result
    gitsync_compare.py daily [--root DIR]                      once a day (the hourly cycle calls it)

Each space is copied into a scratch folder in this machine's state folder: a clone sharing its objects, set to
its HEAD, with its uncommitted and untracked files copied in, and a copy of its remote set to the branch the
space last fetched. The old cycle (taskledger.cycle, with the one door switched off) runs on one copy, the one
door on the other. What each published is compared path by path. A difference outside EXPLAINED is
unexplained; the daily run then writes this machine's off switch, so every door here goes back to the old
code until a person removes it (owner, 13 December 2026). The live space and its remote are only read.
"""
import argparse, json, os, shutil, socket, subprocess, sys, tempfile, time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(os.path.abspath(__file__)).parent))
import gitsync as G  # noqa: E402

LEDGER = ("ledger/", "log/")
EXPLAINED = {  # class: where its explanation is recorded
    "spaces-straight-to-main": "DIP-0051 and sync SPEC Decided 2: a space's work goes to main; the old cycle "
                               "committed only the task ledger and left the rest of a session's work behind",
    "old-cycle-refused": "owner, 13 December (requirements 1 and 2): the old cycle refused a space with unpushed "
                         "work beside the ledger, so it published nothing; the one door publishes it",
    "held-by-a-rule": "sync SPEC, what it must not do: deletions, private files, 50 MB, conflict markers and "
                      "files the commit hook refuses stay on this machine, named in the door's notes",
    "inbox-merge": "owner, 13 December (requirement 4): the published inbox plus this machine's new entries",
    "loss-held": "sync SPEC invariant 8 and requirement 5: an incoming loss of 10 or more files is held",
    "old-cycle-missed-a-writer": "old-code bug, recorded 13 December: taskledger.changed_writers reads git status "
                                 "through a helper that strips it, so a changed writer file listed first is never "
                                 "committed by the old cycle; the one door publishes its whole lines",
    "old-cycle-warning": "taskledger.old_ledger_writes: the old cycle logs a warning for each old-ledger commit "
                         "after the switch; its copy has no record of having reported them, so it logs them again",
    "code-never-pushes": "DIP-0051 and owner, 16 December: a code repository never pushes from scheduled sync; "
                         "changes arrive by pull request, whereas the old fleet sync committed and pushed local files",
    "code-safe-pull": "DIP-0051 and sync SPEC: take_updates refuses to pull over staged files, overlapping "
                      "uncommitted files, or an unsafe checkout state",
}
OLD_WARNING = "the old ledger was written after the switch"


NO_SMUDGE = {"GIT_LFS_SKIP_SMUDGE": "1"}  # copies keep large-file pointers: a host may never have fetched them


def sh(*args, **kw):
    return subprocess.run(args, capture_output=True, text=True, env={**os.environ, **NO_SMUDGE}, **kw)


@contextmanager
def private(off):
    """The doors' own state, locks and alerts in a private 0700 temp folder; with `off`, the one door switched off."""
    keep = {k: os.environ.get(k) for k in ("DATACORE_STATE", "DATACORE_ALERT_COMMAND", *NO_SMUDGE)}
    with tempfile.TemporaryDirectory(prefix="gitsync-cmp-") as tmp:
        tmp_path = Path(tmp).resolve()
        (tmp_path / "gitsync-off").write_text("comparison\n") if off else None
        os.environ.update(DATACORE_STATE=str(tmp_path), DATACORE_ALERT_COMMAND="cat > /dev/null", **NO_SMUDGE)
        try:
            yield
        finally:
            for k, v in keep.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)


def old_door(copy, state=None):
    import taskledger
    with private(off=True):
        r = taskledger.cycle(copy)
    return {"state": "refused" if r["refused"] else "synced", "why": r["refused"], "notes": r["problems"]}


def new_door(copy, state=None):
    with private(off=False):
        return G.sync_repo(copy, "knowledge")


def old_code_door(copy, state=None):
    import git_fleet_sync as F
    with private(off=True):
        r = F.sync_repo(copy, True, (), True)
    st = r.get("status", "")
    return {"state": "skipped" if st.startswith(("SKIP", "BUSY", "HELD")) else "synced", "why": st, "notes": []}


def new_code_door(copy, state=None):
    with private(off=False):
        return G.sync_repo(copy, "code")


def snapshot(space):
    """What each changed path holds in the live space now: the object of its file (a ledger or log file by its
    whole lines, as the door publishes it), or of HEAD for a committed path. Read before the doors run, so a
    writer that keeps going in the live space is never taken for a difference (review 4)."""
    head, objs = G.out(space, "rev-parse", "HEAD"), {}
    for _, p in G.status(space):
        f = space / p
        if f.is_file() and not f.is_symlink():
            data = f.read_bytes()
            data = data[: data.rfind(b"\n") + 1] if p.startswith(LEDGER) else data
            objs[p] = G.git(space, "hash-object", f"--path={p}", "--stdin", data=data).stdout.decode().strip() \
                if not p.startswith(LEDGER) else G.git(space, "hash-object", "--stdin", data=data).stdout.decode().strip()
    return lambda p: objs[p] if p in objs else G.out(space, "rev-parse", "-q", "--verify", f"{head}:{p}")


def copy_of(space, work, side, branch, tip):
    """A scratch copy of `space` as it is now, and its own copy of the remote at `tip`."""
    remote, copy = work / f"{side}.git", work / side
    sh("git", "clone", "-q", "--bare", "--shared", str(space), str(remote), check=True)
    sh("git", "-C", str(remote), "update-ref", f"refs/heads/{branch}", tip, check=True)
    sh("git", "clone", "-q", "--shared", "--no-checkout", str(space), str(copy), check=True)
    head, here = G.out(space, "rev-parse", "HEAD"), G.out(space, "symbolic-ref", "-q", "--short", "HEAD")
    # Checked out as stored, then trusted as the live index trusts its files: a file committed before the
    # attributes sent it to large-file storage is unchanged there, and must not look changed here.
    plain = copy / ".git" / "info" / "attributes"
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_text("* -filter -text\n")
    sh("git", "-C", str(copy), "checkout", "-q", *(["-B", here] if here else ["--detach"]), head, check=True)
    time.sleep(1.01)  # past the index's second, so git trusts the files' stat from now on
    sh("git", "-C", str(copy), "update-index", "-q", "--really-refresh")
    plain.unlink()
    sh("git", "-C", str(copy), "remote", "set-url", "origin", str(remote), check=True)
    sh("git", "-C", str(copy), "fetch", "-q", "origin", check=True)
    for _, path in G.status(space):  # the uncommitted and untracked files, as they are
        src, dst = space / path, copy / path
        if src.is_symlink() or src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.unlink(missing_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)
        elif not src.exists():
            dst.unlink(missing_ok=True)
    return copy, remote


def classify(path, before, old, new, ro, rn, live, added=""):
    """The registry class of one difference, or None. `live` is the object of the live space's own file;
    `added` is what the old door's copy added to it."""
    if path.startswith("log/") and new == before and added and \
            all('"type":"warning"' in l and OLD_WARNING in l for l in added.splitlines()):
        return "old-cycle-warning"
    if rn["state"] == "blocked" and rn["why"].startswith("incoming loss held"):
        return "loss-held"
    if new == before and any(path in n for n in rn["notes"]):
        return "held-by-a-rule"
    if old == before and not path.startswith(LEDGER) and new == live:  # exactly the live file (review 1)
        return "spaces-straight-to-main"
    if old == before and ro["state"] == "refused":
        return "old-cycle-refused"
    if old == before and path.startswith(LEDGER) and new == live:
        return "old-cycle-missed-a-writer"
    if Path(path).name == "inbox.org" and old != before and new != before:
        return "inbox-merge"
    return None


def compare_space(space, work):
    space = Path(space)
    work = Path(work) / space.name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        branch = G.default_branch(space)
        tip = G.out(space, "rev-parse", "-q", "--verify", f"origin/{branch}") or G.out(space, "rev-parse", "HEAD")
        res, tips = {}, {}
        live_object = snapshot(space)
        copy_of(space, work, "old", branch, tip)  # one snapshot: the live space may move while the doors run
        copy_of(work / "old", work, "new", branch, tip)
        for side, door in (("old", old_door), ("new", new_door)):
            res[side] = door(work / side, work / f"{side}-state")
            tips[side] = G.out(work / f"{side}.git", "rev-parse", branch)
        blob = lambda side, p: G.out(work / f"{side}.git", "rev-parse", "-q", "--verify", f"{tips[side]}:{p}")
        paths = sorted({p for s in tips for p in G.names(work / f"{s}.git", "diff", "--name-only", tip, tips[s])})
        diffs = []
        for p in paths:
            before, old, new = (G.out(work / "old.git", "rev-parse", "-q", "--verify", f"{tip}:{p}"),
                                blob("old", p), blob("new", p))
            if old != new:
                live = live_object(p)
                b_text, o_text = (G.git(work / "old.git", "cat-file", "blob", c).stdout if c else "" for c in (before, old))
                added = o_text[len(b_text):] if o_text.startswith(b_text) else ""
                diffs.append({"path": p, "class": classify(p, before, old, new, res["old"], res["new"], live, added),
                              "old": "published" if old != before else "not published",
                              "new": "published" if new != before else "not published"})
        if res["new"]["state"] == "blocked" and not res["new"]["why"].startswith("incoming loss held") \
                and res["old"]["state"] != "refused":
            diffs.append({"path": "(the space)", "class": None, "old": res["old"]["state"],
                          "new": f"blocked: {res['new']['why']}"})
        return {"space": str(space), "old": res["old"], "new": res["new"], "differences": diffs,
                "unexplained": [d for d in diffs if d["class"] is None]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def spaces(root, only=()):
    """The spaces the one door would sync here: registered or marked, not code (an archive folder is not one)."""
    try:
        reg = G.registry(root)
    except Exception:  # noqa: BLE001 -- review 4: an unreadable registry leaves each space's own marker to decide
        reg = {}
    return [d for d in sorted(Path(root).glob("[0-9]*-*")) if not d.is_symlink() and (d / ".git").exists()
            and (not only or d.name in only) and G.category(d, Path(root), reg) not in (None, "code")
            and not G.by_hand(d)]  # a space synced by hand is synced by neither door


def code_repos(root, only=()):
    """The code repositories the one door would sync here: root, top-level repos, and modules registered as code."""
    root = Path(root)
    try:
        reg = G.registry(root)
    except Exception:  # noqa: BLE001
        reg = {}
    places = [root, *sorted(p for p in root.glob("*") if not p.name.startswith(".")),
              *sorted(root.glob(".datacore/modules/*"))]
    return [d for d in places if not d.is_symlink() and d.is_dir() and (d / ".git").exists()
            and (not only or d.name in only) and G.category(d, root, reg) == "code" and not G.by_hand(d, root)]


def _worktree_entry(path: Path):
    if path.is_symlink():
        return ("symlink", os.readlink(path))
    if path.is_file():
        return ("file", path.read_bytes())
    if path.exists():
        return ("dir", None)
    return ("missing", None)


def _refs_map(remote: Path):
    out = G.out(remote, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


def _verified_safe_block(state, why, actual_unsafe, actual_staged, actual_overlap):
    if state != "blocked" or why.startswith("crashed:"):
        return False
    if actual_unsafe and why == actual_unsafe:
        return True
    if actual_staged and why.startswith("something is staged"):
        return True
    if actual_overlap and why.startswith("the update changes uncommitted files:"):
        return True
    return False


def compare_code(repo, work):
    repo = Path(repo)
    work = Path(work) / f"code-{repo.name}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        branch = G.default_branch(repo)
        tip = G.out(repo, "rev-parse", "-q", "--verify", f"origin/{branch}") or G.out(repo, "rev-parse", "HEAD")
        res, tips, heads = {}, {}, {}
        copy_of(repo, work, "old", branch, tip)
        new_copy, new_remote = copy_of(work / "old", work, "new", branch, tip)
        start_head = G.out(new_copy, "rev-parse", "HEAD")
        refs_before = _refs_map(new_remote)
        dirty_before = {p: _worktree_entry(new_copy / p) for _, p in G.status(new_copy)}
        actual_unsafe = G.unsafe(new_copy, branch)
        actual_staged = bool(G.out(new_copy, "diff", "--cached", "--name-only"))
        behind = int(G.out(new_copy, "rev-list", "--count", f"HEAD..{tip}") or 0)
        incoming = set(G.names(new_copy, "diff", "--name-only", f"HEAD...{tip}")) if behind else set()
        taken = lambda p: G.out(new_copy, "hash-object", "--", p) == G.out(new_copy, "rev-parse", "-q", "--verify", f"{tip}:{p}")
        actual_overlap = sorted(p for p in incoming & {p.rstrip("/") for _, p in G.status(new_copy)} if not taken(p))
        diverged = sh("git", "-C", str(new_copy), "merge-base", "--is-ancestor", start_head, tip).returncode != 0
        for side, door in (("old", old_code_door), ("new", new_code_door)):
            res[side] = door(work / side, work / f"{side}-state")
            tips[side] = G.out(work / f"{side}.git", "rev-parse", branch)
            heads[side] = G.out(work / side, "rev-parse", "HEAD")
        diffs = []
        refs_after = _refs_map(new_remote)
        if tips["new"] != tip:
            for p in sorted(G.names(new_remote, "diff", "--name-only", tip, tips["new"])) or ["(remote)"]:
                diffs.append({"path": p, "class": None, "old": "unchanged", "new": "pushed"})
        for ref in sorted(set(refs_before) | set(refs_after)):
            if ref != f"refs/heads/{branch}" and refs_before.get(ref) != refs_after.get(ref):
                diffs.append({"path": f"(remote {ref})", "class": None, "old": "unchanged", "new": "pushed"})
        if tips["old"] != tip:
            for p in sorted(G.names(work / "old.git", "diff", "--name-only", tip, tips["old"])):
                diffs.append({"path": p, "class": "code-never-pushes", "old": "pushed", "new": "not pushed"})
        for p, before_val in sorted(dirty_before.items()):
            if _worktree_entry(new_copy / p) != before_val:
                diffs.append({"path": p, "class": None, "old": "uncommitted preserved", "new": "clobbered or removed"})
        took = lambda side: sh("git", "-C", str(work / side), "merge-base", "--is-ancestor", tip, heads[side]).returncode == 0
        new_took = took("new")
        if not new_took:
            if heads["new"] != start_head:
                diffs.append({"path": "(HEAD)", "class": None, "old": start_head[:12],
                              "new": f"unexpected local commit {heads['new'][:12]}"})
        elif not diverged:
            if heads["new"] != tip:
                diffs.append({"path": "(HEAD)", "class": None, "old": tip[:12],
                              "new": f"unexpected local commit {heads['new'][:12]}"})
            elif behind:
                for p in sorted(G.names(new_copy, "diff", "--name-only", start_head, tip)):
                    if p in dirty_before:
                        continue
                    want = G.out(new_copy, "rev-parse", "-q", "--verify", f"{tip}:{p}")
                    target_path = new_copy / p
                    if want:
                        got = G.out(new_copy, "hash-object", "--", p) if target_path.exists() or target_path.is_symlink() else ""
                        if got != want:
                            diffs.append({"path": p, "class": None, "old": "updated", "new": "worktree mismatch"})
                    elif target_path.exists() or target_path.is_symlink():
                        diffs.append({"path": p, "class": None, "old": "removed", "new": "still present"})
        elif heads["new"] != start_head:
            parents = G.out(new_copy, "rev-list", "--parents", "-n", "1", heads["new"]).split()[1:]
            if parents != [start_head, tip]:
                diffs.append({"path": "(HEAD)", "class": None, "old": f"merge({start_head[:8]},{tip[:8]})",
                              "new": f"unexpected commit {heads['new'][:12]}"})
        safe_block = _verified_safe_block(res["new"]["state"], res["new"]["why"],
                                          actual_unsafe, actual_staged, actual_overlap)
        if took("old") and not new_took:
            diffs.append({"path": "(the code repo)", "class": "code-safe-pull" if safe_block else None,
                          "old": "pulled", "new": f"{res['new']['state']}: {res['new']['why']}"})
        elif res["new"]["state"] in ("blocked", "refused", "offline", "unreachable") and not safe_block:
            diffs.append({"path": "(the code repo)", "class": None, "old": res["old"]["state"],
                          "new": f"{res['new']['state']}: {res['new']['why']}"})
        return {"space": str(repo), "category": "code", "old": res["old"], "new": res["new"],
                "differences": diffs, "unexplained": [d for d in diffs if d["class"] is None]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(root, only=(), out=None):
    st = G.state_dir()
    results = []
    for d in spaces(root, only):
        try:
            results.append(compare_space(d, st / "gitsync-compare" / "work"))
        except Exception as exc:  # noqa: BLE001 -- could not compare is not a difference: reported (review 1)
            results.append({"space": str(d), "differences": [], "unexplained": [],
                            "failed": f"{type(exc).__name__}: {exc}"[:300]})
    for d in code_repos(root, only):
        try:
            results.append(compare_code(d, st / "gitsync-compare" / "work"))
        except Exception as exc:  # noqa: BLE001
            results.append({"space": str(d), "category": "code", "differences": [], "unexplained": [],
                            "failed": f"{type(exc).__name__}: {exc}"[:300]})
    now = datetime.now(timezone.utc)
    doc = {"host": socket.gethostname().split(".")[0], "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "unexplained": sum(len(r["unexplained"]) for r in results), "explained": EXPLAINED, "spaces": results,
           "failed": [f"{Path(r['space']).name}: {r['failed']}" for r in results if r.get("failed")]}
    out = Path(out or st / "gitsync-compare" / f"{now.strftime('%Y-%m-%dT%H%M%SZ')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1, default=str))
    return doc, out


def daily(root=None):
    """Once a day: compare; an unexplained difference writes this machine's off switch."""
    root = root or os.environ.get("DATACORE_ROOT") or Path.home() / "Data"
    st = G.state_dir()
    out = st / "gitsync-compare" / f"{datetime.now(timezone.utc).date().isoformat()}.json"
    if out.exists():
        return 0
    doc, out = run(root, out=out)
    said = []
    if doc["unexplained"]:
        G.off_here().write_text(f"{doc['at']}: {doc['unexplained']} unexplained difference(s), see {out}\n")
        said.append(f"{doc['unexplained']} unexplained difference(s): this machine is switched back to the old sync "
                    f"until a person removes {G.off_here()}; see {out}")
    if doc["failed"]:
        said.append(f"the comparison could not run for {'; '.join(doc['failed'])} (the switch is unchanged)")
    if said:  # review 1: never silent
        text = f"Sync comparison on {doc['host']}: " + " / ".join(said)
        print(text)
        G.send_alert(text)
    return 1 if doc["unexplained"] else 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gitsync_compare.py", description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("run", "daily"))
    ap.add_argument("--root", default=os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
    ap.add_argument("--repo", action="append", default=[])
    a = ap.parse_args(argv)
    if a.command == "daily":
        return daily(a.root)
    doc, out = run(a.root, a.repo)
    for r in doc["spaces"]:
        print(f"{Path(r['space']).name}: {len(r['differences'])} difference(s), {len(r['unexplained'])} unexplained")
        for d in r["unexplained"]:
            print(f"  UNEXPLAINED {d}")
    print(f"saved {out}")
    return 1 if doc["unexplained"] else 0


if __name__ == "__main__":
    sys.exit(main())
