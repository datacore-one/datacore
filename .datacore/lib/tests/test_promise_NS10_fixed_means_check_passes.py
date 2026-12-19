"""NS-10: a repair is fixed only after the failing job's own check passes.

Use a real jobcheck repair and runner lifecycle with external PR/model transports
local. An open PR may be handed to the owner, but must not become DONE. A merged
PR with bad output still fails; a falsely closed repair is reopened and reported.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import JobInstall, RepairInstall


def _install(tmp_path, state=None):
    i = JobInstall(tmp_path)
    assert i.verify().returncode == 1
    task = i.repair()
    pr = {"number":7, "state":state, "files":[{"path":"producer.py"}],
          "body":task["id"], "url":"https://example.invalid/pr/7"}
    RepairInstall.program(i.bin / "gh", "import json,sys\nfrom pathlib import Path\n"
        + "with (Path.home()/'pr-queries.jsonl').open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
        + "pr=json.loads(" + repr(json.dumps(pr)) + ")\na=sys.argv[1:]\n"
        + "if a[:2]==['pr','list']:\n"
        + "    state=a[a.index('--state')+1] if '--state' in a else 'open'\n"
        + "    print(json.dumps([pr] if pr['state'] and (state=='all' or state.upper()==pr['state']) else []))\n"
        + "elif a[:2]==['pr','view']: print(json.dumps(pr))\n"
        + "else: raise SystemExit('unsupported PR command')\n")
    return i, task


def _pr_only(tmp_path, state):
    i, task = _install(tmp_path, state)
    ran = i.run([i.space])
    assert [c["id"] for c in ran["calls"]] == [task["id"]] and not ran["calls"][0]["plan_only"], ran
    assert ["taskrun.py", "check"] in ran["trace"], "the runner never checked the repair"
    current = i.state(i.space)[0][task["id"]]
    assert current["state"] != "DONE", f"{state} PR was called fixed"
    if state == "OPEN":
        assert current["state"] == "REVIEW", current
    else:
        assert current.get("failures", 0) >= 1, current
    assert (i.home / "pr-queries.jsonl").exists(), "the runner did not query the PR service"
    result = i.verify()
    assert result.returncode == 1, f"{state} PR hid the still-failing producer: {result.stdout}"
    verdicts = [e["data"] for e in i.records(i.space) if e["type"] == "metric.attest" and e["data"].get("metric") == "job.verify"]
    assert verdicts and verdicts[-1]["ok"] is False
    return i


def test_an_open_pull_request_alone_does_not_count_as_fixed(tmp_path):
    _pr_only(tmp_path, "OPEN")


def test_a_merged_pull_request_alone_does_not_count_as_fixed(tmp_path):
    _pr_only(tmp_path, "MERGED")


def test_the_jobs_own_check_decides(tmp_path):
    i, task = _install(tmp_path)
    assert i.verify().returncode == 1
    i.artifact.write_text("OK\n")
    assert i.verify().returncode == 0
    assert i.state(i.space)[0][task["id"]]["state"] == "DONE"


def test_a_repair_closed_done_while_its_job_still_fails_is_not_fixed(tmp_path):
    i, task = _install(tmp_path)
    i.py("import sys,taskledger as L;L.Ledger(sys.argv[1],'owner@fixture').set(sys.argv[2],state='DONE',resolution='PR ready')",
         i.space, task["id"])
    assert i.verify().returncode == 1
    reopened = i.state(i.space)[0][task["id"]]
    assert reopened["state"] == "TODO", reopened
    (i.space / ".datacore/delegation-phase").write_text("delegation\n")
    result = i.py("""import json,sys,time
from pathlib import Path
import delegation as D
now=time.time()+3*3600
D.time.time=lambda:now
pages=[]
assert D.main(['check','--root',sys.argv[1],'--state-dir',str(Path.home()/'delegation-state'),'--no-fetch'],
              send=lambda text,to:pages.append(text) or True,is_person=lambda who:who=='owner')==0
print('PAGES='+json.dumps(pages))
""", i.root)
    pages = json.loads(next(line[6:] for line in result.stdout.splitlines() if line.startswith("PAGES=")))
    assert any("fixture-job" in text for text in pages), "falsely completed repair was never reported"
