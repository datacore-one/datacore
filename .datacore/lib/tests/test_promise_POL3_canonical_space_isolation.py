"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import policy, decide, allow


@pytest.mark.parametrize(
    "target", ["local", "traversal", "symlink", "absolute-other", "outside"]
)
def test_scoped_cli_resolves_actual_paths_before_deciding(tmp_path, target):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    (a / "linked").symlink_to(b, target_is_directory=True)
    policy(
        i,
        [
            {
                "id": "isolate",
                "effect": "DENY",
                "tools": ["Write"],
                "enforce_space_isolation": True,
            },
            allow("Write"),
        ],
    )
    paths = {
        "local": "note.md",
        "traversal": "../2-two/note.md",
        "symlink": "linked/note.md",
        "absolute-other": str(b / "note.md"),
        "outside": str(tmp_path / "outside.md"),
    }
    rc, d = decide(
        i,
        tool="Write",
        path=paths[target],
        data_root=str(i.root),
        session_root=str(a),
        cwd=str(a),
    )
    expected = "ALLOW" if target == "local" else "DENY"
    assert (rc, d.get("effect")) == (0 if expected == "ALLOW" else 2, expected), d


def test_changed_cwd_does_not_change_session_authority(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    policy(
        i,
        [
            {
                "id": "isolate",
                "effect": "DENY",
                "tools": ["Write"],
                "enforce_space_isolation": True,
            },
            allow("Write"),
        ],
    )
    rc, d = decide(
        i,
        tool="Write",
        path="note.md",
        data_root=str(i.root),
        session_root=str(a),
        cwd=str(b),
    )
    assert (rc, d.get("effect")) == (2, "DENY"), d


def test_root_started_session_can_work_in_space_but_not_escape_install(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    policy(
        i,
        [
            {
                "id": "isolate",
                "effect": "DENY",
                "tools": ["Write"],
                "enforce_space_isolation": True,
            },
            allow("Write"),
        ],
    )
    rc, d = decide(
        i,
        tool="Write",
        path=str(a / "note.md"),
        data_root=str(i.root),
        session_root=str(i.root),
        cwd=str(i.root),
    )
    assert (rc, d.get("effect")) == (0, "ALLOW"), d
    rc, d = decide(
        i,
        tool="Write",
        path=str(tmp_path / "escape.md"),
        data_root=str(i.root),
        session_root=str(i.root),
        cwd=str(i.root),
    )
    assert (rc, d.get("effect")) == (2, "DENY"), d
