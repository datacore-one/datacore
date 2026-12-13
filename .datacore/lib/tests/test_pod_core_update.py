"""The agent pods keep the core embedded in their own space repository; nothing updated it for six weeks (owner,
6 December 2026). pod_core_update merges core main in only when it is clean, touches none of the agent's
uncommitted files and passes the checks in a scratch worktree; otherwise the pod is left exactly as it was."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pod_core_update as U  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def write(repo, rel, text):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def setup(tmp_path):
    core = tmp_path / "core"
    core.mkdir()
    git(core, "init", "-q", "-b", "main")
    git(core, "config", "user.email", "t@t")
    git(core, "config", "user.name", "t")
    write(core, ".datacore/lib/a.py", "A = 1\n")
    git(core, "add", "-A")
    git(core, "commit", "-q", "-m", "core")
    pod = tmp_path / "pod"
    subprocess.run(["git", "clone", "-q", "-o", "upstream", str(core), str(pod)], check=True)
    git(pod, "config", "user.email", "p@p")
    git(pod, "config", "user.name", "p")
    write(pod, "0-personal/notes.md", "agent notes\n")
    git(pod, "add", "-A")
    git(pod, "commit", "-q", "-m", "agent work")
    return core, pod


def core_commit(core, rel, text):
    write(core, rel, text)
    git(core, "add", "-A")
    git(core, "commit", "-q", "-m", f"core: {rel}")


def snapshot(pod):
    return git(pod, "rev-parse", "HEAD"), git(pod, "status", "--porcelain"), git(pod, "worktree", "list")


def run(pod):
    return U.update_local(pod, push=False)


def test_a_clean_update_merges_the_core(tmp_path):
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    out = run(pod)
    assert out["result"] == "merged", out
    assert (pod / ".datacore/lib/b.py").read_text() == "B = 2\n"
    assert git(pod, "rev-list", "--count", "HEAD..upstream/main") == "0"
    assert run(pod)["result"] == "current"


def test_an_overlap_with_the_agents_uncommitted_work_changes_nothing(tmp_path):
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/a.py", "A = 2\n")
    write(pod, ".datacore/lib/a.py", "A = 'agent edit'\n")
    before = snapshot(pod)
    out = run(pod)
    assert out["result"] == "refused" and "uncommitted" in out["why"], out
    assert snapshot(pod) == before


def test_a_conflict_changes_nothing(tmp_path):
    core, pod = setup(tmp_path)
    write(pod, ".datacore/lib/a.py", "A = 'pod'\n")
    git(pod, "commit", "-q", "-am", "pod edit")
    core_commit(core, ".datacore/lib/a.py", "A = 'core'\n")
    before = snapshot(pod)
    out = run(pod)
    assert out["result"] == "refused" and "conflict" in out["why"], out
    assert snapshot(pod) == before


def test_a_failing_check_changes_nothing(tmp_path):
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/bad.py", "def broken(:\n")
    before = snapshot(pod)
    out = run(pod)
    assert out["result"] == "refused" and "check" in out["why"], out
    assert snapshot(pod) == before
    assert not (pod / ".datacore/lib/bad.py").exists()


def test_something_staged_changes_nothing(tmp_path):
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    write(pod, "0-personal/staged.md", "x\n")
    git(pod, "add", "0-personal/staged.md")
    before = snapshot(pod)
    out = run(pod)
    assert out["result"] == "refused" and "staged" in out["why"], out
    assert snapshot(pod) == before


def test_the_update_keeps_the_callers_environment_so_a_pod_can_fetch_through_its_proxy(tmp_path, monkeypatch):
    """In a pod the fetch goes through HTTPS_PROXY; a minimal environment made every in-pod run refuse
    with 'could not fetch upstream' (2026-12-13, tris and data pods)."""
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    seen = tmp_path / "seen"
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))       # a caller's git context never redirects it
    monkeypatch.setattr(U, "SCRIPT", f'echo "$HTTPS_PROXY|${{GIT_DIR:-}}" > {seen}\nunset HTTPS_PROXY\n' + U.SCRIPT)
    assert run(pod)["result"] == "merged"
    assert seen.read_text().strip() == "http://proxy.invalid:3128|"


def test_a_merge_that_could_not_be_pushed_is_not_a_success_and_is_retried(tmp_path):
    """Review, 13 December: 'merged but the push failed' exited 0, and the next day said 'current'."""
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    assert U.update_local(pod, push=True)["result"] == "unpushed"          # the pod has no origin to push to
    assert U.update_local(pod, push=True)["result"] == "unpushed"


def test_here_updates_this_machines_own_checkout_and_says_so(tmp_path, monkeypatch, capsys):
    """A pod runs its own daily update (`--here`): the box can reach no pod (its egress refuses ssh to
    the box login, and its roster copy predates the pods)."""
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    assert U.main(["--here", str(pod), "--apply"]) == 0
    assert '"result": "merged"' in capsys.readouterr().out
    git(pod, "reset", "-q", "--hard", "HEAD~1")
    git(pod, "remote", "set-url", "upstream", str(tmp_path / "nowhere"))
    assert U.main(["--here", str(pod), "--apply"]) == 1


def test_main_fails_when_the_push_failed(tmp_path):
    core, pod = setup(tmp_path)
    core_commit(core, ".datacore/lib/b.py", "B = 2\n")
    assert U.main(["--here", str(pod), "--apply", "--push"]) == 1


def test_the_pods_come_from_the_roster_never_from_the_code(tmp_path, monkeypatch):
    """INS-3: shipped code names no machine of ours; the pods are the roster's machines reached through another."""
    roster = tmp_path / "infrastructure.yaml"
    roster.write_text("servers:\n  a: {access: {k8s: {via: b, deployment: a}}}\n  b: {access: {k8s: {via: b, deployment: b}}}\n"
                      "  c: {ssh_alias: c}\n")
    monkeypatch.setenv("DATACORE_ROSTER", str(roster))
    assert U.pods(roster) == ["a"]
