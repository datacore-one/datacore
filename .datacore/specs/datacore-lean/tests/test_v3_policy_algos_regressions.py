"""Owner-approved policy regressions, collected by the normal pytest run."""
from dataclasses import replace

import pytest

from test_v3_policy_algos_replay import dynamic_host_replay, host_rules, pe


def test_restricted_dynamic_host_must_not_be_allowed(tmp_path):
    actual, _, verdict = dynamic_host_replay(tmp_path)
    assert actual == "blocked.invalid"
    assert verdict.effect == "DENY"


def test_malformed_url_must_produce_deny():
    decision = pe.evaluate(pe.Action("Bash", command="curl http://[bad"), host_rules())
    assert decision.effect == "DENY"


@pytest.mark.parametrize("command", [
    'ssh "$HOST"', 'sudo -u nobody ssh "$HOST"',
    'curl "https://${HOST}/health"', 'scp local "$HOST:/tmp/x"',
    'ssh safe.invalid && ssh "$OTHER"', 'ssh $(printf blocked.invalid)',
    'ssh `printf blocked.invalid`', 'ssh -o "HostName=$HOST" alias',
    'git push "$REMOTE"', 'git -c core.sshCommand="ssh -o HostName=$HOST" fetch origin',
    'env -S \'ssh "$HOST"\'',
])
def test_unresolved_network_arguments_are_refused(command):
    result = pe.evaluate(pe.Action("Bash", command=command), host_rules())
    assert result.effect == "DENY"
    assert result.rule_id == "restricted"


@pytest.mark.parametrize("command", [
    'ssh safe.invalid', 'curl https://safe.invalid/health',
    'echo "$HOST"', "echo 'ssh $HOST'", 'git status -- "$FILE"',
])
def test_literals_and_local_prose_remain_allowed(command):
    assert pe.evaluate(pe.Action("Bash", command=command), host_rules()).effect == "ALLOW"


@pytest.mark.parametrize("overrides", [
    {"tools": ("Write",)}, {"actors": ("other",)},
    {"require_env": {"ENFORCE": "1"}}, {"path_globs": ("/restricted/**",)},
    {"git_subcommands": ("push",)}, {"layer": "capability"},
    {"enforce_space_isolation": True},
])
def test_unresolved_refusal_respects_nonhost_rule_scope(overrides):
    restricted, allow = host_rules()
    action = pe.Action("Bash", command='ssh "$HOST"', actor="human", path="/safe/file")
    assert pe.evaluate(action, [replace(restricted, **overrides), allow]).effect == "ALLOW"


def test_no_host_restriction_keeps_existing_dynamic_behavior():
    assert pe.evaluate(pe.Action("Bash", command='ssh "$HOST"'), host_rules()[1:]).effect == "ALLOW"


@pytest.mark.parametrize("effect", ["DENY", "ASK", "ALLOW"])
def test_unresolved_host_never_grants_a_host_scoped_rule(effect):
    restricted, allow = host_rules()
    assert pe.evaluate(pe.Action("Bash", command='ssh "$HOST"'),
                       [replace(restricted, effect=effect), allow]).effect == "DENY"
