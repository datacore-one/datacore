"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_enabled_output_route_is_not_verified_without_a_caller_contract():
    import pytest

    pytest.fail(
        "not verified: no defined CLI/output opt-in for known-secret and entropy redaction; caller eval is pending design, not a failure of an implemented option"
    )


def test_overlapping_known_spans_are_one_mask(tmp_path):
    i = Install(tmp_path)
    p = i.py(
        "from secret_redact import redact; print(redact('before abcXYZdef after',['abcXYZ','XYZdef']))"
    )
    assert p.stdout.strip() == "before [REDACTED] after"
