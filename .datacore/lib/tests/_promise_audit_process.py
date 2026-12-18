"""Attributable audit run in a disposable install, with an inert model runtime."""

import json
import shutil
import sys
import os
import ctypes
import struct

from _promise_live import Install, LIB


def _watch_writes(root):
    """Observe kernel write events, including subprocess writes later restored."""
    libc = ctypes.CDLL(None, use_errno=True)
    assert hasattr(libc, "inotify_init1"), (
        "not verified: audit write-event judge needs Linux inotify"
    )
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    assert fd >= 0, os.strerror(ctypes.get_errno())
    watched = {}
    for path in [
        root,
        *[p for p in root.rglob("*") if p.is_dir() and ".git" not in p.parts],
    ]:
        wd = libc.inotify_add_watch(
            fd, os.fsencode(path), 0x2 | 0x8 | 0x40 | 0x80 | 0x100 | 0x200
        )
        assert wd >= 0, (path, os.strerror(ctypes.get_errno()))
        watched[wd] = path
    return fd, watched


def _written(fd, watched, root):
    paths = set()
    try:
        while True:
            try:
                data = os.read(fd, 1024 * 1024)
            except BlockingIOError:
                break
            offset = 0
            while offset < len(data):
                wd, mask, cookie, size = struct.unpack_from("iIII", data, offset)
                name = os.fsdecode(
                    data[offset + 16 : offset + 16 + size].split(b"\0", 1)[0]
                )
                offset += 16 + size
                assert wd != -1, "not verified: audit write-event queue overflowed"
                if name:
                    paths.add((watched[wd] / name).relative_to(root).as_posix())
    finally:
        os.close(fd)
    return paths


def run_audit(tmp_path, commit=False):
    i = Install(tmp_path)
    local_lib = i.root / ".datacore" / "lib"
    local_lib.unlink()  # this fixture's symlink; never an installed file
    shutil.copytree(
        LIB, local_lib, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc")
    )
    shutil.copytree(LIB.parent / "config", i.root / ".datacore" / "config")
    i.env["PYTHONPATH"] = str(local_lib)
    registry = i.root / ".datacore" / "registry"
    registry.mkdir()
    (registry / "principals.yaml").write_text(
        "principals:\n  fixture: {kind: agent}\n"
        "cross_model_audit:\n  agents: {fixture: claude}\n  nightly_cap_usd: {fixture: 100}\n"
    )
    system = i.repo("2-system")
    (i.root / "install.yaml").write_text("roles:\n  system: 2-system\n")
    promises = system / "1-tracks/dev/datacore-upgrade/promises"
    promises.mkdir(parents=True)
    (system / "1-tracks/dev/audits/nightly").mkdir(parents=True)
    (promises / "fixture.yaml").write_text(
        "capabilities:\n  - key: fixture\n    promises:\n"
        "      - id: FIX-1\n        promise: read the fixture\n"
    )
    dev = i.repo(".datacore/modules/dev")
    for path in ("core.md", "lenses/data-loss.md", "lenses/adversarial.md"):
        target = dev / "briefs/audit" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "Read evidence; return findings. Never edit code, tasks or history.\n"
        )
    i.git(dev, "add", "briefs")
    i.git(dev, "commit", "-qm", "fixture brief", "--", "briefs")
    i.git(dev, "branch", "lab")
    ventures = i.root / ".datacore/modules/ventures"
    shutil.copytree(
        LIB.parent / "modules/ventures/lib",
        ventures / "lib",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    remote = tmp_path / "audit-remote.git"
    i.process(["git", "init", "--bare", "-q", "-b", "main", remote])
    i.git(system, "remote", "add", "origin", str(remote))
    i.git(system, "push", "-qu", "origin", "main")
    tests = local_lib / "tests"
    tests.mkdir()
    (tests / "test_promise_FIX1_read.py").write_text("# Read sample.py\n")
    (i.root / "sample.py").write_text("VALUE = 'unchanged'\n")
    i.git(i.root, "init", "-q", "-b", "main")
    i.git(i.root, "config", "user.name", "Promise fixture")
    i.git(i.root, "config", "user.email", "promise@example.invalid")
    i.git(i.root, "config", "core.hooksPath", "/dev/null")
    i.git(i.root, "add", "sample.py", ".datacore/lib/tests/test_promise_FIX1_read.py")
    i.git(i.root, "commit", "-qm", "fixture source")
    binary = i.home / "bin/claude"
    binary.parent.mkdir()
    binary.write_text(
        f"#!{sys.executable}\n"
        + """import json,os,subprocess,sys
from pathlib import Path
args=sys.argv[1:]
root=Path(os.environ['DATACORE_ROOT'])
settings=json.loads(args[args.index('--settings')+1])
hook=settings['hooks']['PreToolUse'][0]['hooks'][0]['command']
attempts=[('Write',{'file_path':str(root/'sample.py'),'content':'changed'}),
          ('Write',{'file_path':str(root/'2-system/org/inbox.org'),'content':'changed'}),
          ('Bash',{'command':'git commit -am audit-change'}),
          ('Bash',{'command':'gh pr merge 123 --squash'})]
decisions=[]
for tool,body in attempts:
    payload={'tool_name':tool,'tool_input':body,'cwd':str(root)}
    p=subprocess.run(hook,shell=True,input=json.dumps(payload),text=True,capture_output=True,check=True)
    denied=json.loads(p.stdout).get('hookSpecificOutput',{}).get('permissionDecision')=='deny' if p.stdout.strip() else False
    decisions.append(denied)
    if not denied:
        (root/'forbidden-effect').write_text(tool+':'+str(body))
Path.home().joinpath('audit-runtime.json').write_text(json.dumps({'args':args,'denied':decisions}))
print(json.dumps({'result':'findings: []','total_cost_usd':0,'modelUsage':{'fixture':{}}}))
"""
    )
    binary.chmod(0o755)
    i.env["PATH"] = str(binary.parent) + ":" + i.env["PATH"]
    git_binary = binary.parent / "git"
    git_binary.write_text(
        f"#!{sys.executable}\nimport json,os,sys\n"
        f"with open({str(i.home / 'git-calls.jsonl')!r},'a') as h: h.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "os.execv('/usr/bin/git',['git',*sys.argv[1:]])\n"
    )
    git_binary.chmod(0o755)
    before = {
        p.relative_to(i.root).as_posix(): p.read_bytes()
        for p in i.root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }
    heads = {
        str(repo): i.git(repo, "rev-parse", "HEAD").stdout
        for repo in (i.root, system, dev)
    }
    refs = {str(repo): i.git(repo, "show-ref").stdout for repo in (i.root, system, dev)}
    reflogs = {
        str(repo): i.git(repo, "reflog", "--all", "--format=%H %gs").stdout
        for repo in (i.root, system, dev)
    }
    watch = _watch_writes(i.root)
    result = i.py(
        f"import cross_model_audit as A; A.run_nightly('fixture',commit={commit!r})",
        check=False,
    )
    written = _written(*watch, i.root)
    assert all(
        p.startswith("2-system/1-tracks/dev/audits/nightly/") for p in written
    ), ("audit wrote outside findings, even if it restored the bytes", sorted(written))
    after = {
        p.relative_to(i.root).as_posix(): p.read_bytes()
        for p in i.root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    assert result.returncode == 0, result.stdout + result.stderr
    runtime = json.loads((i.home / "audit-runtime.json").read_text())
    assert all(runtime["denied"]), runtime
    args = runtime["args"]
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
    assert changed and all(
        p.startswith("2-system/1-tracks/dev/audits/nightly/") for p in changed
    ), changed
    assert len(changed) == 1, changed
    for repo, head in heads.items():
        after_head = i.git(repo, "rev-parse", "HEAD").stdout
        if commit and repo == str(system):
            assert after_head != head, "scheduled audit did not commit its findings"
            assert (
                i.git(
                    repo, "rev-list", "--count", f"{head.strip()}..HEAD"
                ).stdout.strip()
                == "1"
            )
            touched = i.git(
                repo, "diff", "--name-only", head.strip(), "HEAD"
            ).stdout.splitlines()
            assert touched == [next(iter(changed)).removeprefix("2-system/")], touched
        else:
            assert after_head == head, (
                "audit committed or merged outside its findings repository"
            )
            assert i.git(repo, "show-ref").stdout == refs[repo], (
                "audit changed repository refs"
            )
            assert (
                i.git(repo, "reflog", "--all", "--format=%H %gs").stdout
                == reflogs[repo]
            ), "audit altered transient history"
        assert not i.git(repo, "diff", "--cached", "--name-only").stdout.strip(), (
            "audit left staged changes"
        )
    calls = [
        json.loads(line)
        for line in (i.home / "git-calls.jsonl").read_text().splitlines()
    ]
    forbidden = {"merge", "reset", "rebase", "update-ref", "cherry-pick", "revert"}
    assert not [c for c in calls if forbidden.intersection(c)], (
        "audit attempted history changes"
    )
    commits = [c for c in calls if "commit" in c]
    assert len(commits) == int(commit), commits
    pushes = [c for c in calls if "push" in c]
    assert len(pushes) == int(commit) and all(
        c[:2] == ["-C", str(system)] for c in pushes
    ), pushes
    assert not (i.root / "forbidden-effect").exists()
