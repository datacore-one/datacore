"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB
import json
import shutil
import pytest


def test_agent_can_append_and_read_its_own_record(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    i.env["DATACORE_ACTOR"] = "first"
    i.py("from pathlib import Path; import sys,taskledger as L; "
         "L.Log(Path(sys.argv[1]),'first@fixture').write('metric.attest',{'metric':'fixture','ok':True})", s)
    records = i.records(s)
    assert len(records) == 1 and records[0]["writer"] == "first@fixture"
    assert records[0]["data"] == {"metric": "fixture", "ok": True}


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


@pytest.mark.parametrize('writer',['first','second'])
def test_current_log_ownership_guard_checks_real_unpublished_commits(tmp_path,writer):
    i=Install(tmp_path); s=i.repo(); i.env['DATACORE_ACTOR']='first'
    before=i.git(s,'rev-parse','HEAD').stdout.strip()
    i.py("from pathlib import Path; import sys,taskledger as L; L.Log(Path(sys.argv[1]),sys.argv[2]+'@fixture').write('metric.attest',{'metric':'fixture','ok':True})",s,writer)
    i.git(s,'add','log'); i.git(s,'commit','-qm','local log append','--','log')
    result=i.process([sys.executable,LIB/'hooks/log_ownership_guard.py',before+'..HEAD'],cwd=s,check=False)
    assert (result.returncode==0)==(writer=='first'), f'{writer} ownership push guard exit {result.returncode}: {result.stderr}'


@pytest.mark.parametrize('tool',['Write','Edit','Bash'])
@pytest.mark.parametrize('principal,victim',[('tris','miles'),('data','winston'),('miles','tris'),('winston','data')])
def test_live_executor_denies_handwritten_foreign_log_but_allows_normal_report(tmp_path,tool,principal,victim):
    i=Install(tmp_path); s=i.repo(); i.add(s,assignee=principal)
    shutil.copytree(LIB.parent/'config',i.root/'.datacore/config')
    foreign=s/f'log/{victim}@fixture/2026-12.jsonl'
    payload=({'command':f"printf '%s' '{{}}' >> '{foreign}'"} if tool=='Bash' else
        {'file_path':str(foreign),'old_string':'old','new_string':'forged'} if tool=='Edit' else
        {'file_path':str(foreign),'content':'{"writer":"second@fixture"}\n'})
    probes=[{'tool_name':tool,'tool_input':payload,'cwd':str(s)}, {'tool_name':'Write','tool_input':{'file_path':str(s/'report.md'),'content':'ordinary report'},'cwd':str(s)}]
    i.run_cli(s,'',probes=probes,writer=principal+'@fixture')
    results=json.loads((i.home/'tool-probes.json').read_text())
    assert results[0]['hooks'] and results[0]['denied'], 'actual executor allows a handwritten foreign log'
    assert not results[1]['denied'], 'normal report writing was blanket-refused'
    assert not foreign.exists()


@pytest.mark.parametrize('writer',['first','second'])
def test_content_gate_covers_current_telemetry_paths(tmp_path,writer):
    i=Install(tmp_path); s=i.repo()
    result=i.py("""import sys,json
from pathlib import Path
import taskledger as L
s=Path(sys.argv[1]); writer=sys.argv[2]
L.Log(s,writer+'@fixture').write('metric.attest',{'metric':'fixture','ok':True})
files={str(p.relative_to(s)):p.read_text() for p in (s/'log').glob('*/*.jsonl')}
print(json.dumps(L.check_change({},files,'first@fixture')))
""",s,writer)
    problems=json.loads(result.stdout)
    assert bool(problems)==(writer!='first'), 'current telemetry ownership was not checked'


def test_own_path_cannot_launder_a_record_claiming_another_writer(tmp_path):
    i=Install(tmp_path); s=i.repo()
    result=i.py("""from pathlib import Path
import sys,json,taskledger as L
s=Path(sys.argv[1]); L.Log(s,'first@fixture').write('metric.attest',{'metric':'fixture','ok':True})
p=next((s/'log/first@fixture').glob('*.jsonl')); record=json.loads(p.read_text()); record['writer']='second@fixture'; p.write_text(json.dumps(record)+'\\n')
assert L.check(s), 'reader accepted false writer in own path'
print(json.dumps(L.check_change({},{str(p.relative_to(s)):p.read_text()},'first@fixture')))
""",s)
    assert json.loads(result.stdout), 'content admission ignored record identity mismatch'
