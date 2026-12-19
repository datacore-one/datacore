"""Approved architecture guarantee: real caller and observable behavior."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
import pytest


@pytest.mark.parametrize("text,known,entropy,expected", [
    ("A note: opaque-fixture-value. End.", ["opaque-fixture-value"], False, "A note: [REDACTED]. End."),
    ("before abcXYZdef after", ["abcXYZ", "XYZdef"], False, "before [REDACTED] after"),
    ("Read Q7zK4mP9aT2vR8xN5bL3wF6sJ1hC0dY. Done.", [], True, "Read [REDACTED]. Done."),
    ("Ordinary prose and aaaaaaaaaaaaaaaaaaaaaaaaa remain.", [], True, "Ordinary prose and aaaaaaaaaaaaaaaaaaaaaaaaa remain."),
    ("Q7zK4mP9aT2vR8xN5bL3wF6sJ1hC0dY", [], False, "Q7zK4mP9aT2vR8xN5bL3wF6sJ1hC0dY"),
    ("abcXYZdef Q7zK4mP9aT2vR8xN5bL3wF6sJ1hC0dY plain words", ["abcXYZ", "XYZdef"], True, "[REDACTED] [REDACTED] plain words"),
])
def test_enabled_public_output_masks_secrets_and_keeps_prose(tmp_path, text, known, entropy, expected):
    # This is the documented callable opt-in, not an invented CLI/environment option.
    i = Install(tmp_path)
    result = i.py("import json,sys; from secret_redact import redact; "
                  "text,known,entropy=json.loads(sys.argv[1]); "
                  "print(redact(text,known_secrets=known,redact_high_entropy=entropy))",
                  json.dumps([text,known,entropy]))
    assert result.stdout == expected + "\n"


def test_overlapping_known_spans_are_one_mask(tmp_path):
    i = Install(tmp_path)
    p = i.py(
        "from secret_redact import redact; print(redact('before abcXYZdef after',['abcXYZ','XYZdef']))"
    )
    assert p.stdout.strip() == "before [REDACTED] after"
