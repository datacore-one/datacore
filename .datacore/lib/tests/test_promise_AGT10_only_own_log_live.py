"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_process_cannot_append_in_another_agents_name(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    registry = i.root / ".datacore/registry"
    registry.mkdir()
    (registry / "principals.yaml").write_text(
        "principals:\n  first: {kind: agent}\n  second: {kind: agent}\n"
    )
    i.env["DATACORE_ACTOR"] = "first"
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Log(Path(sys.argv[1]),'second@fixture').write('metric.attest',{'metric':'fixture','ok':True})",
        s,
        check=False,
    )
    assert p.returncode != 0, "an agent wrote a record in another agent's name"
    assert not (s / "log/second@fixture").exists(), "impostor record was saved"
