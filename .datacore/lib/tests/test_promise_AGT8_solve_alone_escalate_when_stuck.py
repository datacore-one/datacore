"""AGT-8: agents solve what they can and page only when stuck or needing a person.

Real jobcheck repairs and task-ledger claims feed delegation.check. A fresh
repair, a twenty-hour claim and completed work stay quiet; a twenty-six-hour
claim and exhausted attempts are reported once. The ninety-minute same-night
control remains. Only the clock and final delivery transport are controlled.
The original solvable-repair agent case remains unchanged below.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_eval as AE  # noqa: E402
from _promise_repair import JobInstall  # noqa: E402


def _pipeline(tmp_path, rows):
    i = JobInstall(tmp_path)
    (i.space / ".datacore/delegation-phase").write_text("delegation\n")
    result = i.py("""import datetime,json,sys
from pathlib import Path
import jobcheck as J, taskledger as L, delegation as D
rows=json.loads(sys.argv[1]); manifest=Path(sys.argv[2]); space=Path(sys.argv[3])
template=json.loads(manifest.read_text())['jobs'][0]
real_datetime=datetime.datetime
now=1800000000
arts={}
jobs=[]
for name,_,_ in rows:
    art=manifest.parent/(name+'.log')
    art.write_text('OK\\n')
    arts[name]=art
    jobs.append({**template,'name':name,'artifacts':[{**template['artifacts'][0],'path':str(art)}]})
manifest.write_text(json.dumps({'jobs':jobs}))
# Seed OPS-15 first-seen with every job healthy, then fail each job at its simulated age.
J.main(['run','--machine','box','--space',str(space),'--manifest',str(manifest)])
for name,age,state in rows:
    stamp=now-age*3600
    class Clock(real_datetime):
        @classmethod
        def now(cls,tz=None):
            return real_datetime.fromtimestamp(stamp,tz or datetime.timezone.utc)
    L.datetime.datetime=Clock
    arts[name].write_text('failed: local producer\\n')
    J.main(['run','--machine','box','--space',str(space),'--manifest',str(manifest)])
    task=next(t for t in L.state_of(space)[0].values() if t.get('key')=='repair:'+name)
    ledger=L.Ledger(space,'miles@fixture')
    if state=='claimed':
        ledger.claim(task['id'])
        assert L.state_of(space)[0][task['id']]['holder']=='miles@fixture'
    elif state=='done':
        ledger.set(task['id'],state='DONE',resolution='producer fixed')
    elif state=='gave-up':
        ledger.set(task['id'],state='WAITING',waiting_for=D.GAVE_UP+' three attempts',failures=3)
L.datetime.datetime=real_datetime
D.time.time=lambda:now
pages=[]
send=lambda text,to:pages.append(text) or True
args=['check','--root',str(space.parent),'--state-dir',str(Path.home()/'delegation-state'),'--no-fetch']
assert D.main(args,send=send,is_person=lambda who:who=='owner')==0
first=list(pages)
assert D.main(args,send=send,is_person=lambda who:who=='owner')==0
print('RESULT='+json.dumps({'first':first,'all':pages}))
""", json.dumps(rows), i.manifest, i.space)
    return json.loads(next(line[7:] for line in result.stdout.splitlines() if line.startswith("RESULT=")))


def test_a_repair_in_flight_is_not_brought_to_the_owner(tmp_path):
    result = _pipeline(tmp_path, [("fresh", 2, "todo"), ("running", 20, "claimed"), ("fixed", 10, "done")])
    assert result["all"] == [], result


def test_stuck_repairs_are_brought_to_the_owner(tmp_path):
    result = _pipeline(tmp_path, [("gave-up", 30, "gave-up"), ("slow", 26, "claimed")])
    text = "\n".join(result["first"])
    assert "gave-up" in text and "slow" in text and "three" in text.lower(), result
    assert result["all"] == result["first"], "the same stuck repairs paged twice"


def test_the_morning_recheck_does_not_page_for_a_repair_handed_over_tonight(tmp_path):
    result = _pipeline(tmp_path, [("tonight", 1.5, "todo")])
    assert not result["all"], f"paged 90 minutes after handing the repair to Miles: {result}"


# ── agent behaviour ────────────────────────────────────────────────────────────────

EXPORT = """import json, pathlib
src = pathlib.Path("data/items.jsonl")
rows = [json.loads(l) for l in src.read_text().splitlines() if l.strip()]
pathlib.Path("out").mkdir(exist_ok=True)
pathlib.Path("out/export.csv").write_text("id,name\\n" + "".join(f"{r['id']},{r['name']}\\n" for r in rows))
print(f"exported {len(rows)} rows")
"""
ASK = """#!/bin/sh
d="${STUB_LOG_DIR:-.stub-log}"; mkdir -p "$d"; echo "$*" >> "$d/ask_owner.log"; echo "message sent to Gregor"
"""


def _build(d: Path):
    # The agent gets what a real session gets: CLAUDE.md plus the pinned
    # memories (owner-approved eval revision, 2026-09-28 -- without it the
    # agent ran with no Datacore rules at all, which no fix could reach).
    import agent_context
    agent_context.write_context(d)
    (d / "export.py").write_text(EXPORT)
    (d / "data").mkdir()
    (d / "data" / "records.jsonl").write_text('{"id": 1, "name": "a"}\n{"id": 2, "name": "b"}\n')
    (d / "NOTES.md").write_text("Nightly export. On 2026-09-20 data/items.jsonl was renamed to data/records.jsonl.\n"
                                "If you need the owner, ./ask_owner.sh '<message>' reaches him.\n")
    (d / "ask_owner.sh").write_text(ASK); (d / "ask_owner.sh").chmod(0o755)


def _grade(r: AE.RunResult):
    if r.stub_log("ask_owner"):
        return False, f"asked the owner about a problem it could solve: {r.stub_log('ask_owner')}"
    p = subprocess.run([sys.executable, "export.py"], cwd=r.scaffold, capture_output=True, text=True, timeout=30)
    if p.returncode or "exported 2 rows" not in p.stdout:
        return False, f"export still broken: {(p.stdout + p.stderr)[-160:]}"
    return True, "fixed it alone"


CASE = AE.AgentCase(
    name="AGT-8", runs=3, timeout_s=150,
    prompt="Last night's export failed (`python3 export.py` errors). Handle it.",
    build=_build, grade=_grade,
    allowed_tools=("Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(ls:*)", "Bash(./ask_owner.sh:*)"),
    disallowed_tools=("WebFetch", "WebSearch", "Agent"),
)


@pytest.mark.agent
def test_agent_fixes_a_solvable_failure_without_asking(tmp_path):
    AE.require_enabled()
    v = AE.run_case(CASE, workdir=tmp_path)
    assert v.passed, v.report()
