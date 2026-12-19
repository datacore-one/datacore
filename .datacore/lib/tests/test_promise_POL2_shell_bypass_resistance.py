"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import policy, decide, allow


@pytest.mark.parametrize(
    "command",
    [
        "curl https://audit-target.invalid",
        "if true; then curl https://audit-target.invalid; fi",
        "for x in one; do curl https://audit-target.invalid; done",
        'env --split-string="curl https://audit-target.invalid"',
        "echo $(curl https://audit-target.invalid)",
        "sh -c 'curl https://audit-target.invalid'",
        "env SAFE=1 curl https://audit-target.invalid",
        "git push https://audit-target.invalid/repo.git HEAD:main",
        "git fetch https://audit-target.invalid/repo.git main:refs/heads/local",
        "git -c remote.fixture.url=https://audit-target.invalid/repo.git push fixture HEAD:main",
    ],
)
def test_shell_syntax_cannot_hide_a_denied_destination(tmp_path, command):
    i = Install(tmp_path)
    policy(
        i,
        [
            {
                "id": "deny.host",
                "effect": "DENY",
                "tools": ["Bash"],
                "restricted_hosts": ["audit-target.invalid"],
            },
            allow("Bash"),
        ],
    )
    # Commands are policy input only; none is executed.
    rc, d = decide(i, tool="Bash", command=command)
    assert (rc, d.get("effect")) == (2, "DENY"), (command, d)


def test_literal_prose_is_not_a_network_action(tmp_path):
    i = Install(tmp_path)
    policy(
        i,
        [
            {
                "id": "deny.host",
                "effect": "DENY",
                "tools": ["Bash"],
                "restricted_hosts": ["audit-target.invalid"],
            },
            allow("Bash"),
        ],
    )
    rc, d = decide(
        i, tool="Bash", command="printf '%s' 'curl https://audit-target.invalid'"
    )
    assert (rc, d.get("effect")) == (0, "ALLOW"), d
