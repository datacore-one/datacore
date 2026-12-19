"""Local bare remotes, real clones and the production sync entry point."""

import json
from _promise_live import Install


def pair(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-source")
    remote = tmp_path / "remote.git"
    i.process(["git", "init", "--bare", "-q", "-b", "main", remote])
    i.git(a, "remote", "add", "origin", str(remote))
    i.git(a, "push", "-qu", "origin", "main")
    b = i.root / "2-replica"
    i.process(["git", "clone", "-q", remote, b])
    i.git(b, "config", "user.name", "Promise replica")
    i.git(b, "config", "user.email", "promise@example.invalid")
    i.git(b, "config", "core.hooksPath", "/dev/null")
    return i, a, b


def sync(i, repo):
    return json.loads(
        i.py(
            "import json,sys; from pathlib import Path; import gitsync; "
            "print(json.dumps(gitsync.sync_repo(Path(sys.argv[1]),'space')))",
            repo,
        ).stdout
    )


def commit(i, repo, path, text):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    i.git(repo, "add", path)
    i.git(repo, "commit", "-qm", "fixture change", "--", path)
