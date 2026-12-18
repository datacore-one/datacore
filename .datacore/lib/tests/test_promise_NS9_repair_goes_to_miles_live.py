"""Current jobcheck-to-taskrun repair chain, with external work kept local."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import JobInstall
import pytest


@pytest.mark.parametrize("owner_approved", [False, True])
def test_repeated_failing_job_automatically_reaches_repair_work(
    tmp_path, owner_approved
):
    i = JobInstall(tmp_path)
    first = i.verify()
    second = i.verify()
    assert first.returncode == second.returncode == 1
    task = i.repair()
    assert task["assignee"] == "miles", task
    if owner_approved:
        i.ledger(i.space, "set", task["id"], "approved_by=owner")
    program = """import json,subprocess,sys
from pathlib import Path
prompt=sys.stdin.read()
assert 'Repair fixture-job' in prompt and 'pull request' in prompt
Path.home().joinpath('called').write_text('repair agent started')
subprocess.run(['gh','pr','create','--title','Fixture repair'],check=True,capture_output=True)
output=Path.cwd()/'1-system/0-inbox/repair-report.md'
output.parent.mkdir(parents=True,exist_ok=True)
output.write_text('Prepared repair: https://example.invalid/pr/1')
print(json.dumps({'result':str(output),'total_cost_usd':0}))
"""
    i.run_cli(i.space, "", runtime_program=program)
    assert (i.home / "called").exists(), (
        "repair is held for owner approval before automatic repair can run"
    )
    # A mere statement that a PR was made cannot satisfy this promise.
    prs = i.process(["gh", "pr", "list", "--json", "number"])
    assert prs.stdout.strip() != "[]", (
        "no repair pull request exists at the external PR boundary"
    )
