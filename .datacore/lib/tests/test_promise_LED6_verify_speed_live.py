"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import time
import json
import shutil
from _promise_live import Install, ROOT


def test_cli_and_reader_agree_within_ten_seconds(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    i.py(
        "from pathlib import Path; import sys; import taskledger as L; "
        "l=L.Ledger(Path(sys.argv[1]),'owner@fixture'); "
        "[l.add('Task '+str(n)) for n in range(300)]",
        s,
    )
    started = time.monotonic()
    p = i.ledger(s, "check")
    elapsed = time.monotonic() - started
    assert elapsed < 10, f"full check took {elapsed:.2f}s"
    assert not i.state(s)[1] and p.stdout.strip() == "ok"
    with next((s / "ledger").glob("*.jsonl")).open("a") as h:
        h.write("{bad\n")
    assert i.ledger(s, "check", check=False).returncode != 0
    assert i.state(s)[1], "state reader hid the checker's corrupt record"


def test_full_installed_history_agrees_across_real_checking_entrypoints(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    # Read-only source; every check and subsequent corruption runs on the copy.
    source = ROOT / "2-datacore"
    assert (source / "ledger").is_dir(), "not verified: installed system-space history unavailable"
    shutil.copytree(source / "ledger", s / "ledger")
    if (source / "log").is_dir():
        shutil.copytree(source / "log", s / "log")
    counts = [len(p.read_bytes().splitlines()) for p in (s / "ledger").glob("*.jsonl")]
    assert sum(counts) >= 300, "full-history fixture is unexpectedly empty/small"
    for corrupt in (False, True):
        if corrupt:
            with next((s / "ledger").glob("*.jsonl")).open("a") as stream:
                stream.write("{broken-full-history-fixture\n")
        started = time.monotonic()
        cli = i.ledger(s, "check", check=False)
        assert time.monotonic() - started < 10, "full CLI verification exceeded ten seconds"
        outcomes = json.loads(i.py("""import json,subprocess,sys,time
from pathlib import Path
import jobcheck as J,ledger_health as H,taskledger as L
root,space=map(Path,sys.argv[1:])
start=time.monotonic(); problems=L.check(space); direct_time=time.monotonic()-start
start=time.monotonic(); health=H.check(root); health_time=time.monotonic()-start
start=time.monotonic()
report_proc=subprocess.run([sys.executable,str(root/'.datacore/lib/ledger_health.py'),'--root',str(root),'--report'],
                           capture_output=True,text=True,timeout=30)
log_path=Path.home()/'.datacore/state/ledger-health.log'
log_path.parent.mkdir(parents=True,exist_ok=True)
log_path.write_text(report_proc.stdout)
jobs,_=J.load_list(root/'.datacore/lib/jobs/manifest.yaml')
ledger_job=next(j for j in jobs if j['name']=='box-ledger-health')
job_failures=J.check_job(ledger_job)
scheduled_time=time.monotonic()-start
assert (report_proc.returncode==0)==(not job_failures),(report_proc.returncode,report_proc.stdout,job_failures)
print(json.dumps({'direct_ok':not problems,'direct_seconds':direct_time,
                  'health_ok':health['ok'],'health_seconds':health_time,
                  'scheduled_ok':report_proc.returncode==0 and not job_failures,'scheduled_seconds':scheduled_time,
                  'health_verified':health['spaces_verified'],'health_broken':health['spaces_broken']}))
""", i.root, s).stdout)
        assert all(outcomes[key] < 10 for key in ('direct_seconds','health_seconds','scheduled_seconds')), outcomes
        assert (cli.returncode == 0) == outcomes["direct_ok"] == outcomes["health_ok"] == outcomes['scheduled_ok'], outcomes
        assert outcomes["health_verified"] + outcomes["health_broken"] == 1, outcomes
        if corrupt:
            assert cli.returncode != 0 and not outcomes["direct_ok"] and outcomes["health_ok"] is False
