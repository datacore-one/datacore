"""Untrusted documents need text inference, never a tool-capable agent."""
import subprocess
from unittest.mock import Mock

import pytest


def assert_text_only(call, prompt):
    command = call.args[0]
    assert command[command.index('--tools') + 1] == ''
    assert '--safe-mode' in command and '--strict-mcp-config' in command
    assert '--no-session-persistence' in command
    assert '--dangerously-skip-permissions' not in command
    assert prompt not in command and prompt in call.kwargs['input']


def test_pr_review_is_text_only_and_failure_is_not_a_review(monkeypatch):
    import pr_review
    run = Mock(return_value=subprocess.CompletedProcess([], 0, 'review', ''))
    import process_run
    monkeypatch.setattr(process_run, 'run', run)
    assert pr_review.run_review('untrusted diff') == 'review'
    assert_text_only(run.call_args, 'untrusted diff')
    assert run.call_args.kwargs['check'] is True
    run.side_effect = subprocess.CalledProcessError(1, ['claude'])
    with pytest.raises(subprocess.CalledProcessError):
        pr_review.run_review('untrusted diff')
