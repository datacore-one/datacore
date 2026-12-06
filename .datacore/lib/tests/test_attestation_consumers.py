"""Verification summaries use the task-ledger log and the writer's actual identity.

A host's verifier records `metric.attest {metric: job.verify}` in a space's log under its own writer
(`actor@machine`); the reliability scoreboard's row per principal is read from those records only
(job_attestations.latest_jobs). Ported from the old ledger's version (claim_gate.absent and the old
event chain went with it on 6 December 2026).
"""
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actor_identity  # noqa: E402
import job_attestations  # noqa: E402
import reliability_scoreboard  # noqa: E402
import taskledger  # noqa: E402


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    registry = tmp_path / '.datacore/registry/principals.yaml'
    registry.parent.mkdir(parents=True)
    registry.write_text('principals:\n  worker: {kind: agent, writes_as: [runner]}\n  other: {kind: agent, writes_as: [other]}\n')
    monkeypatch.setattr(actor_identity, 'PRINCIPALS', registry)
    space = tmp_path / '1-work'
    return tmp_path, space


def _row(root, now=None):
    return next(r for r in reliability_scoreboard.principal_rows(root, now=now) if r['principal'] == 'worker')


def _append(space, *, writer='runner@box', etype='metric.attest', at=None, **fields):
    clock = (lambda: at) if at else None
    return taskledger.Log(space, writer, clock=clock).write(
        etype, {'metric': 'job.verify', 'job': 'check', 'ok': True, 'failures': [], **fields})


def test_an_attestation_from_any_machine_of_the_principals_writer_counts(fleet):
    root, space = fleet
    _append(space, writer='runner@claw')
    assert _row(root)['ok'] is True


@pytest.mark.parametrize('variant', ['wrong-type', 'truthy-string', 'future', 'inconsistent-failure'])
def test_non_evidence_cannot_report_a_verified_principal(fleet, variant):
    root, space = fleet
    future = datetime.fromtimestamp(time.time() + 10 * 86400, timezone.utc).isoformat()
    _append(space, etype='agent.checkin' if variant == 'wrong-type' else 'metric.attest',
            ok='false' if variant == 'truthy-string' else True,
            failures=['failed'] if variant == 'inconsistent-failure' else [],
            at=future if variant == 'future' else None)
    assert _row(root)['ok'] is not True


def test_another_principals_writer_is_not_this_principals_evidence(fleet):
    root, space = fleet
    _append(space, writer='other@box')
    assert _row(root)['ok'] is not True


def test_a_writer_of_no_principal_is_nobodys_evidence(fleet):
    root, space = fleet
    _append(space, writer='stranger@box')
    assert job_attestations.latest_jobs(root, time.time()) == {}


def test_latest_failure_supersedes_earlier_pass_for_the_same_contract(fleet):
    root, space = fleet
    _append(space, at='2026-12-01T08:00:00+00:00')
    _append(space, writer='runner@claw', ok=False, failures=['stale'], at='2026-12-01T09:00:00+00:00')
    assert _row(root, now=datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp())['ok'] is False


def test_zero_now_is_respected_and_future_evidence_does_not_pass(fleet):
    root, space = fleet
    _append(space)
    assert _row(root, now=0)['ok'] is not True


def test_a_malformed_attestation_is_explicitly_unverifiable(fleet):
    root, space = fleet
    _append(space, ok=1)
    with pytest.raises(job_attestations.InvalidEvidence):
        job_attestations.latest_jobs(root, time.time())
    row = _row(root)
    assert row['ok'] is None and 'invalid' in row['note']


def test_a_torn_inflight_tail_does_not_invalidate_a_complete_observation(fleet):
    root, space = fleet
    _append(space)
    (path,) = (space / 'log' / 'runner@box').glob('*.jsonl')
    with path.open('a') as f:
        f.write('{"id":')
    assert _row(root)['ok'] is True


def test_an_edited_line_ends_what_is_read_of_that_file(fleet):
    """The log's chain: a changed line stops the read of its file there (taskledger.parse), so a pass written
    after a tampered line is not evidence."""
    root, space = fleet
    _append(space, ok=False, failures=['stale'], at='2026-12-01T08:00:00+00:00')
    _append(space, at='2026-12-01T09:00:00+00:00')
    (path,) = (space / 'log' / 'runner@box').glob('*.jsonl')
    first, second = path.read_text().splitlines()
    edited = json.loads(first)
    edited['data']['ok'], edited['data']['failures'] = True, []
    path.write_text(taskledger.dump(edited) + '\n' + second + '\n')
    assert _row(root, now=datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp())['ok'] is not True
