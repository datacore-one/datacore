"""The owner's priorities file lives in the personal space, nowhere else.

On 15 December 2026 the morning briefing ranked work against a priorities list
52 days old. The file sat in `.datacore/cos/`, which git ignores, so the sync
never carried the owner's edit from the Mac to the box that writes the
briefing. The owner decided to move it to `0-personal/org/priorities.yaml`,
the private personal space every machine already syncs. One path, no fallback:
a reader that still looked in the old place would quietly rank against a stale
copy again.
"""
import importlib
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
CORE = LIB.parents[1]
sys.path.insert(0, str(LIB))
from priority_score import IntentGraph  # noqa: E402

NEW = Path("0-personal") / "org" / "priorities.yaml"
OLD = Path(".datacore") / "cos" / "priorities.yaml"

ORG = """\
* Vision
  :PROPERTIES:
  :INTENT_ID: vision
  :END:
** Cash flow
   :PROPERTIES:
   :INTENT_ID: cash
   :LEVEL: 1
   :END:
"""
SPOT = "priorities:\n  - id: cash\n    rank: 1\n    priority: Positive cash flow\n"


@pytest.fixture
def root(tmp_path):
    (tmp_path / ".datacore").mkdir()
    (tmp_path / ".datacore" / "intents.org").write_text(ORG)
    return tmp_path


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_spotlight_is_read_from_the_personal_space(root):
    write(root / NEW, SPOT)
    spot = IntentGraph.load(root).spotlight
    assert [s["id"] for s in spot] == ["cash"]


def test_a_copy_left_at_the_old_path_is_not_read(root):
    write(root / OLD, SPOT)
    assert IntentGraph.load(root).spotlight == []


def test_venture_coverage_reads_the_personal_space():
    import venture_coverage
    importlib.reload(venture_coverage)
    assert venture_coverage.PRIORITIES == venture_coverage.REPO / NEW


def test_fresh_install_template_sits_beside_the_other_personal_org_templates():
    assert (CORE / ".datacore/templates/org/priorities.yaml.example").is_file()
    assert not (CORE / ".datacore/cos/priorities.yaml.example").exists()
    install = (CORE / "INSTALL.md").read_text()
    assert ("cp .datacore/templates/org/priorities.yaml.example "
            "0-personal/org/priorities.yaml") in install


def test_no_live_core_reader_names_the_old_path():
    sources = [p for p in (LIB.glob("*.py")) if p.is_file()]
    sources += list((CORE / ".datacore/agents").glob("*.md"))
    sources += list((CORE / ".datacore/commands").glob("*.md"))
    hits = [str(p.relative_to(CORE)) for p in sources if "cos/priorities.yaml" in p.read_text()]
    assert hits == []
