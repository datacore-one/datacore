"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import policy, decide, allow


@pytest.mark.parametrize(
    "effects,expected",
    [
        ([], "DENY"),
        (["ALLOW"], "ALLOW"),
        (["ALLOW", "ASK"], "ASK"),
        (["ASK", "DENY", "ALLOW"], "DENY"),
        (["DENY", "ASK", "ALLOW"], "DENY"),
    ],
)
def test_precedence_and_default_have_exact_cli_contract(tmp_path, effects, expected):
    i = Install(tmp_path)
    policy(
        i,
        [
            {"id": f"fixture.{n}", "effect": e, "tools": ["Write"]}
            for n, e in enumerate(effects)
        ],
    )
    rc, d = decide(i, tool="Write", path=str(i.root / "file"))
    assert (rc, d.get("effect")) == (0 if expected == "ALLOW" else 2, expected), d


@pytest.mark.parametrize(
    "broken", ["malformed", "duplicate", "encoding", "missing", "missing-target", "unreadable"]
)
def test_untrusted_policy_returns_structured_deny(tmp_path, broken):
    i = Install(tmp_path)
    p = policy(i, [allow("Write")])
    if broken == "malformed":
        p.write_text("rules: [")
    elif broken == "duplicate":
        p.write_text(
            "rules: [{id: first, effect: DENY}]\nrules: [{id: second, effect: ALLOW}]\n"
        )
    elif broken == "encoding":
        p.write_bytes(b"rules: \xff")
    elif broken == "missing":
        p.unlink()
    elif broken == "missing-target":
        p.unlink()
        p.symlink_to(i.root / "missing-policy")
    else:
        p.chmod(0)
        with pytest.raises(PermissionError):
            p.read_bytes()  # establish a real read failure, not another absent path
    rc, d = decide(i, tool="Write", path=str(i.root / "file"))
    assert (rc, d.get("effect")) == (2, "DENY"), d
    assert d.get("rule_id") or d.get("id"), "deny must name its deciding rule"
