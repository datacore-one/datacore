"""The active gate must not silently count retired implementation models."""
import hashlib
import json
from pathlib import Path
import tomllib

import yaml

PROJECT = Path(__file__).resolve().parents[1]


def test_active_models_have_live_sources_and_no_legacy_imports():
    config = yaml.safe_load((PROJECT / "verify.yaml").read_text())
    assert config["libraries"] == ["DatacoreSpec"]
    models = {row["model"] for row in config["models"]}
    compatibility = PROJECT / "DatacoreSpec" / "Projector.lean"
    assert compatibility.is_symlink()
    assert compatibility.resolve() == PROJECT / "historical/v2/DatacoreSpec/Projector.lean"
    assert models == {str(p.relative_to(PROJECT)) for p in (PROJECT / "DatacoreSpec").glob("*.lean")
                      if p != compatibility}
    for row in config["models"]:
        assert row["covers"], row["model"]
        assert all((PROJECT.parents[2] / path).is_file() for path in row["covers"])
    root = (PROJECT / "DatacoreSpec.lean").read_text()
    assert {line.split()[1].replace(".", "/") + ".lean" for line in root.splitlines()
            if line.startswith("import ")} == models
    assert not any("import LedgerSpec" in p.read_text() for p in PROJECT.glob("*.lean"))
    assert not any("import LedgerSpec" in p.read_text() for p in (PROJECT / "DatacoreSpec").glob("*.lean"))
    assert tomllib.loads((PROJECT / "lakefile.toml").read_text())["defaultTargets"] == ["DatacoreSpec"]


def test_historical_snapshot_is_complete_and_byte_preserved():
    archive = PROJECT / "historical" / "v2"
    manifest = json.loads((archive / "source-manifest.json").read_text())
    assert manifest["commit"] == "7ba586cf727a8a05adc8351b7b67fbdf48eb61ac"
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((archive / name).read_bytes()).hexdigest() == digest, name
    assert {"LedgerSpec/Hlc.lean", "LedgerSpec/Item.lean", "LedgerSpec/Converge.lean",
            "LedgerSpec/Chain.lean", "LedgerSpec/Author.lean", "LedgerSpec/HubFinality.lean",
            "DatacoreSpec/Projector.lean", "lean-toolchain", "lakefile.toml", "AuditAll.lean"} <= manifest["files"].keys()
