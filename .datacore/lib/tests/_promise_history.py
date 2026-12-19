"""Exercise the ratified migration/archive contract using the original Git tools.

No replacement legacy reader lives in the judge. A full Git checkout containing
the pre-deletion commit is required; missing history fails explicitly, never skips.
Only disposable histories and identities are used, with no network or live state.
"""
import io
import json
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

from _promise_live import Install, LIB, ROOT

REVISION = "7e9079d791f3cb82319a8a60210b3eeeb53f5d23"
ARCHIVED = {
    "LED4": "test_promise_LED4_no_side_list.py",
    "LED5": "test_promise_LED5_void_authority.py",
    "LED14": "test_promise_LED14_every_machine_same_state.py",
    "LED15": "test_promise_LED15_corrections_are_forward_only.py",
    "LED19": "test_promise_LED19_lost_answer_same_on_retry.py",
}
ARCHIVED_COUNTS = {"LED4": 6, "LED5": 9, "LED14": 1, "LED15": 8, "LED19": 4}


def historical_install(tmp_path):
    install = Install(tmp_path)
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", REVISION, ".datacore/lib", ".datacore/conftest.py"],
        env=install.env, capture_output=True, timeout=60,
    )
    assert archive.returncode == 0, (
        "Historical access requires the pre-deletion Git commit " + REVISION + ": "
        + archive.stderr.decode(errors="replace")
    )
    snapshot = install.home / "original-tools"
    snapshot.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
        source.extractall(snapshot, filter="data")
    old_lib = snapshot / ".datacore/lib"
    install.env.update(PYTHONPATH=str(old_lib), PROMISE_EVALS_ALL="1", DATACORE_AGENT_EVALS="0",
                       DATACORE_KEYS_DIR=str(install.home / "synthetic-keys"))
    return install, old_lib


def archived_judge(tmp_path, promise):
    install, old_lib = historical_install(tmp_path)
    junit = install.home / "archived-judge.xml"
    result = install.process(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
         "--junitxml", junit, old_lib / "tests" / ARCHIVED[promise]], timeout=180,
    )
    assert "passed" in result.stdout and "skipped" not in result.stdout, result.stdout
    cases = ET.parse(junit).findall(".//testcase")
    assert len(cases) == ARCHIVED_COUNTS[promise] and all(len(case) == 0 for case in cases), result.stdout


def migration(tmp_path, scenario):
    install, old_lib = historical_install(tmp_path)
    result = install.process(
        [sys.executable, LIB / "tests/_promise_history_driver.py", old_lib, install.home / "case", scenario],
        timeout=120,
    )
    report = json.loads(result.stdout)
    assert report["revision"] == REVISION
    assert report["source_unchanged"] and report["expected"], report
    install.env["PYTHONPATH"] = str(LIB)
    for destination in report["destinations"]:
        state, problems = install.state(Path(destination))
        assert not problems, problems
        assert set(state) == set(report["expected"]), state
        for task, fields in report["expected"].items():
            assert {key: state[task].get(key) for key in fields} == fields, (task, state[task], fields)
    return report
