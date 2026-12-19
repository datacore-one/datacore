"""Actual executor refusal, persisted retry block and independent job recheck."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB
from _promise_repair import JobInstall
import os
import shutil
import time
import pytest


def test_blocked_runtime_is_not_called_again_before_known_reset(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    reset = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert (i.home / "called").exists()
    (i.home / "called").unlink()
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert not (i.home / "called").exists(), (
        "unchanged blocked job invoked the runtime again"
    )
    assert not i.state(s)[0][tid].get("failures"), (
        "a run that never reached a model consumed a repair attempt"
    )
    block = Path(i.env["DATACORE_STATE"]) / "claim-access-block-miles.json"
    data = json.loads(block.read_text())
    data["last_failure"] = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    block.write_text(json.dumps(data))
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert not (i.home / "called").exists(), (
        "six-hour probe ignored the later known reset"
    )


def test_repair_does_not_close_before_a_new_real_producer_result(tmp_path):
    i = JobInstall(tmp_path)
    assert i.verify().returncode == 1
    task = i.repair()
    i.ledger(i.space, "set", task["id"], "state=REVIEW", writer="miles@fixture")
    assert i.verify().returncode == 1 and i.repair()["state"] != "DONE"
    i.artifact.write_text("OK\n")
    assert i.verify().returncode == 0 and i.repair()["state"] == "DONE"


def isolated_job_library(i):
    # Copy unchanged drivers so their documented beside-code manifest is local.
    library=i.home/'driver-lib'
    shutil.copytree(LIB,library,ignore=shutil.ignore_patterns('tests','__pycache__','*.pyc'))
    link=i.root/'.datacore/lib'
    assert link.is_symlink()
    link.unlink(); link.symlink_to(library,target_is_directory=True)
    i.env['PYTHONPATH']=str(library)
    return library


def test_unchanged_arrival_job_gets_only_one_spaced_retry(tmp_path):
    i=Install(tmp_path); library=isolated_job_library(i)
    called=i.home/'arrival-calls'
    command=f"{sys.executable} -c \"from pathlib import Path; p=Path({str(called)!r}); p.write_text(p.read_text()+'called\\n' if p.exists() else 'called\\n'); raise SystemExit(1)\""
    manifest={'version':1,'jobs':[{'name':'fixture-arrival','machine':'owner','schedule':'arrival','trigger':'arrival','cmd':command,'artifacts':[{'path':str(called),'check':'nonempty'}]}]}
    (library/'jobs/manifest.yaml').write_text(json.dumps(manifest))
    (library/'jobs/manifest.local.yaml').write_text(json.dumps(manifest))
    state=Path(i.env['DATACORE_STATE']); state.mkdir(parents=True)
    now=time.time()
    (state/'join.json').write_text(json.dumps({'joined_at':now-8000}))
    (state/'join-duties.json').write_text(json.dumps({'fixture-arrival':{'at':now-7300,'rc':1}}))
    first=i.py('import visitor_join as V; print(V.retry_failed())')
    assert called.exists(), first.stdout+first.stderr
    assert called.read_text().splitlines()==['called']
    i.py('import visitor_join as V,time; assert V.retry_failed(now=time.time()+8000)=={}')
    assert called.read_text().splitlines()==['called'], 'unchanged arrival retried repeatedly'


@pytest.mark.parametrize('fresh,ok',[(False,False),(True,False),(True,True)])
@pytest.mark.parametrize('switched',[False,True])
def test_fix_check_waits_for_fresh_output_then_judges_real_artifact(tmp_path,fresh,ok,switched):
    i=JobInstall(tmp_path); library=isolated_job_library(i)
    if not switched: (i.space/'.datacore/jobcheck-phase').unlink()
    manifest=json.loads(i.manifest.read_text()); manifest['version']=1
    i.manifest.write_text(json.dumps(manifest))
    for name in ('manifest.yaml','manifest.local.yaml'):
        (library/'jobs'/name).write_text(json.dumps(manifest))
    probe=i.process([sys.executable,library/'job_verify.py','--machine','box','--no-emit','--alert','log'],check=False)
    assert probe.returncode==1, probe.stdout+probe.stderr
    sha=i.py('from pathlib import Path; import sys; from jobs.fix_check import contract_sha; print(contract_sha("fixture-job",Path(sys.argv[1])))',i.manifest).stdout.strip()
    os.utime(i.artifact,(time.time()-30,time.time()-30))
    i.py('from pathlib import Path; import sys; from jobs.fix_check import _judgeable; assert not _judgeable("fixture-job",sys.argv[2],Path(sys.argv[1]))[0]',i.manifest,sha)
    if fresh:
        i.artifact.write_text('OK\n' if ok else 'failed after repair\n')
        os.utime(i.artifact,(time.time()+1,time.time()+1))
    result=i.process([sys.executable,library/'jobs/fix_check.py','--job','fixture-job','--machine','box','--manifest',i.manifest,'--contract-sha',sha],check=False)
    assert result.returncode==(0 if ok else 1 if fresh else 4), result.stdout+result.stderr


def test_incomplete_hermes_provider_answer_does_not_consume_attempt(tmp_path):
    i=Install(tmp_path); s=i.repo(); tid=i.add(s)
    i.run_cli(s,'',executor='hermes',runtime_program="import sys; from pathlib import Path; Path.home().joinpath('incomplete-provider-called').write_text('called'); print('partial provider answer'); print('provider returned an incomplete response',file=sys.stderr); print('hermes_oneshot: cost_usd=0',file=sys.stderr); raise SystemExit(1)")
    assert (i.home/'incomplete-provider-called').exists(), 'incomplete provider scenario never executed'
    assert 'incomplete response' in json.dumps(i.records(s)), 'actual provider failure was not preserved'
    task=i.state(s)[0][tid]
    assert not task.get('failures') and task['state'] not in {'DONE','REVIEW'}, task


def test_known_quota_reset_allows_later_successful_execution(tmp_path):
    i=Install(tmp_path); s=i.repo(); (s/'0-inbox').mkdir()
    tid=i.add(s,check='test -s 0-inbox/report.md',properties={'SURFACE':'1-team/0-inbox/','DONE_WHEN':'saved report'})
    reset=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    i.run_cli(s,"You've hit your usage limit. Resets at "+reset,executor='hermes')
    block=Path(i.env['DATACORE_STATE'])/'claim-access-block-miles.json'
    data=json.loads(block.read_text())
    # Existing persisted backoff schema, not a new runner setting.
    for key in ('reset_at','next_probe_at','last_failure'):
        if key in data: data[key]=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    block.write_text(json.dumps(data))
    program="from pathlib import Path; Path.home().joinpath('successful-runtime-called').write_text('called'); Path('1-team/0-inbox/report.md').write_text('Saved complete report'); print('1-team/0-inbox/report.md')"
    i.run_cli(s,'',executor='hermes',runtime_program=program)
    assert (i.home/'successful-runtime-called').exists(), 'reset expired but held attempt prevented execution'
    assert i.state(s)[0][tid]['state']=='REVIEW', 'known reset did not permit new execution'


def test_hermes_success_runtime_reaches_checked_owner_review(tmp_path):
    i=Install(tmp_path); s=i.repo(); (s/'0-inbox').mkdir()
    tid=i.add(s,check='test -s 0-inbox/report.md',properties={'SURFACE':'1-team/0-inbox/','DONE_WHEN':'saved report'})
    program="from pathlib import Path; Path.home().joinpath('successful-runtime-called').write_text('called'); Path('1-team/0-inbox/report.md').write_text('Saved complete report'); print('1-team/0-inbox/report.md')"
    i.run_cli(s,'',executor='hermes',runtime_program=program)
    assert (i.home/'successful-runtime-called').exists()
    assert i.state(s)[0][tid]['state']=='REVIEW'
