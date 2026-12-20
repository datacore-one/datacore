"""Ten failing checks are not a pass.

The version check's job contract read its log for `0 FAIL`. The summary line
is "N check(s): X ok, F FAIL, ...", so `10 FAIL`, `20 FAIL` and `100 FAIL`
matched as well: a run with exactly ten failures read as healthy (found by the
second reviewer, 2026-11-22).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

LIB = Path(__file__).resolve().parents[1]


def _contract() -> str:
    jobs = yaml.safe_load((LIB / "jobs" / "manifest.yaml").read_text())["jobs"]
    job = next(j for j in jobs if j["name"] == "box-ledger-health")
    art = next(a for a in job["artifacts"] if a["path"].endswith("ledger-health.log"))
    assert art["check"] == "last_line_regex"
    return art["arg"]


def _log(failed: int) -> str:
    return f"FAIL {failed} broken space(s)" if failed else "OK 42 space(s) verified"


def test_a_run_with_no_failures_passes():
    assert re.search(_contract(), _log(0), re.MULTILINE)


def test_ten_twenty_or_a_hundred_failures_do_not_pass():
    for failed in (1, 10, 20, 30, 40, 100):
        assert not re.search(_contract(), _log(failed), re.MULTILINE), f"{failed} FAIL read as a pass"


def test_zero_checked_and_unknown_are_not_success():
    for line in ("OK 0 space(s) verified", "NOT CHECKED 1 space(s) could not be checked"):
        assert not re.fullmatch(_contract(), line)
