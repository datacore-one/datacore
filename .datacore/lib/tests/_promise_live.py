"""Real disk/process boundaries for the approved promise restorations.

Only the external agent is a deterministic local executable. Ledger replay,
claims, Git, checks, projection, policy and the runner are production code.
No installed state, model, credential or remote service is used by this helper.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

LIB = Path(os.environ.get("PROMISE_AUDIT_LIB", Path(__file__).resolve().parents[1]))
ROOT = LIB.parents[1]


class Install:
    def __init__(self, path):
        self.root = Path(path) / "Data"
        self.home = Path(path) / "home"
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".datacore").mkdir(exist_ok=True)
        (self.home / "Data").symlink_to(self.root, target_is_directory=True)
        (self.root / ".datacore" / "lib").symlink_to(LIB, target_is_directory=True)
        self.env = {
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "PYTHONPATH": str(LIB),
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "DATACORE_ROOT": str(self.root),
            "DATACORE_HOME": str(self.root),
            "DATACORE_STATE": str(self.home / "state"),
            "DATACORE_POLICY_SPACE": str(self.root / "policy"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "DATACORE_ACTOR": "owner",
            "DATACORE_LEDGER_WRITER": "owner@fixture",
        }

    def process(self, args, *, cwd=None, input=None, check=True, timeout=60):
        p = subprocess.run(
            [str(x) for x in args],
            cwd=cwd or self.root,
            env=self.env,
            input=input,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if check:
            assert p.returncode == 0, (
                f"{args}: exit {p.returncode}\n{p.stdout}\n{p.stderr}"
            )
        return p

    def py(self, source, *args, check=True):
        return self.process(
            [sys.executable, "-c", source, *map(str, args)], check=check
        )

    def git(self, repo, *args, check=True):
        return self.process(["git", "-C", repo, *args], check=check)

    def repo(self, name="1-team"):
        repo = self.root / name
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "config", "user.name", "Promise fixture")
        self.git(repo, "config", "user.email", "promise@example.invalid")
        self.git(repo, "config", "core.hooksPath", "/dev/null")
        (repo / ".datacore").mkdir()
        (repo / ".datacore" / "config.yaml").write_text(
            f"space:\n  name: {name}\n  type: team\n"
        )
        (repo / ".datacore" / "ledger-phase").write_text("taskledger\n")
        (repo / "org").mkdir()
        (repo / "org" / "inbox.org").write_text("#+TITLE: Inbox\n")
        self.git(
            repo,
            "add",
            ".datacore/config.yaml",
            ".datacore/ledger-phase",
            "org/inbox.org",
        )
        self.git(repo, "commit", "-qm", "fixture")
        return repo

    def ledger(self, repo, *args, writer="owner@fixture", check=True):
        return self.process(
            [
                sys.executable,
                LIB / "taskledger.py",
                "--space",
                repo,
                "--writer",
                writer,
                *args,
            ],
            check=check,
        )

    def add(self, repo, title="Write the report", writer="owner@fixture", **fields):
        defaults = {
            "state": "NEXT",
            "tags": ["AI"],
            "assignee": "miles",
            "check": "test -s result.txt",
            "properties": {
                "DONE_WHEN": "result.txt contains the report",
                "SURFACE": "result.txt",
            },
        }
        defaults.update(fields)
        p = self.py(
            "import json,sys; from pathlib import Path; import taskledger as L; "
            "print(L.Ledger(Path(sys.argv[1]),sys.argv[2]).add(sys.argv[3],**json.loads(sys.argv[4])))",
            repo,
            writer,
            title,
            json.dumps(defaults),
        )
        return p.stdout.strip()

    def state(self, repo):
        return json.loads(
            self.py(
                "import json,sys; from pathlib import Path; import taskledger as L; "
                "print(json.dumps(L.state_of(Path(sys.argv[1]))))",
                repo,
            ).stdout
        )

    def records(self, repo):
        return [
            json.loads(line)
            for p in sorted(repo.glob("log/*/*.jsonl"))
            for line in p.read_text().splitlines()
        ]

    def run_cli(
        self,
        space,
        reason,
        *,
        executor="claude-code",
        writer="miles@fixture",
        probes=None,
        runtime_program=None,
    ):
        """Real executor parsing and taskrun CLI; only the external binary is local."""
        binary = self.home / "bin" / "claude"
        binary.parent.mkdir(exist_ok=True)
        binary.write_text(
            f"#!{sys.executable}\nimport json,sys\n"
            f"from pathlib import Path\nPath({str(self.home / 'called')!r}).write_text('called')\n"
            f"print({json.dumps({'is_error': True, 'subtype': 'error', 'result': reason, 'total_cost_usd': 0})!r})\n"
        )
        binary.chmod(0o755)
        if runtime_program is not None:
            binary.write_text(f"#!{sys.executable}\n" + runtime_program)
        if probes is not None:
            binary.write_text(
                f"#!{sys.executable}\n"
                + """import json,os,subprocess,sys,re
from pathlib import Path
args=sys.argv[1:]
settings=json.loads(args[args.index('--settings')+1])
results=[]
for payload in json.loads(os.environ['PROMISE_TOOL_PROBES']):
    denied=False; ran=[]
    for group in settings.get('hooks',{}).get('PreToolUse',[]):
        if not re.fullmatch(group.get('matcher','.*').replace('*','.*'),payload['tool_name']): continue
        for hook in group['hooks']:
            p=subprocess.run(hook['command'],shell=True,input=json.dumps(payload),text=True,capture_output=True)
            ran.append({'command':hook['command'],'rc':p.returncode,'out':p.stdout,'err':p.stderr})
            if p.returncode==2: denied=True
            if p.stdout.strip():
                try: denied |= json.loads(p.stdout).get('hookSpecificOutput',{}).get('permissionDecision')=='deny'
                except ValueError: pass
    results.append({'denied':denied,'hooks':ran})
Path.home().joinpath('tool-probes.json').write_text(json.dumps(results))
Path.home().joinpath('called').write_text('called')
print(json.dumps({'is_error':True,'result':'local probe finished without output artifact','total_cost_usd':0}))
"""
            )
            self.env["PROMISE_TOOL_PROBES"] = json.dumps(probes)
        self.env["PATH"] = str(binary.parent) + ":" + self.env["PATH"]
        self.env["DATACORE_ACTOR"] = writer.split("@")[0]
        registry = self.root / ".datacore" / "registry"
        registry.mkdir(exist_ok=True)
        (registry / "principals.yaml").write_text(
            f"principals:\n  {writer.split('@')[0]}:\n    kind: agent\n"
        )
        if executor == "hermes":
            binary = self.home / "bin" / "hermes-python"
            binary.write_text(
                f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                f"Path({str(self.home / 'called')!r}).write_text('called')\n"
                f"print({reason!r},file=sys.stderr)\nraise SystemExit(1)\n"
            )
            if runtime_program is not None:
                binary.write_text(f"#!{sys.executable}\n"+runtime_program)
            binary.chmod(0o755)
            self.env["DATACORE_HERMES_PYTHON"] = str(binary)
            (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
        # taskrun_agent's documented default working directory is ~/Data.
        if not (self.home / "Data").exists():
            (self.home / "Data").symlink_to(self.root, target_is_directory=True)
        return self.process(
            [
                sys.executable,
                LIB / "taskrun.py",
                "run",
                "--space",
                space,
                "--writer",
                writer,
                "--executor",
                executor,
                "--people",
                "owner",
                "--offline",
            ],
            check=False,
        )

    def run(
        self,
        spaces,
        *,
        writer="miles@fixture",
        answers=None,
        limit=20,
        overnight=True,
        today=None,
        started=None,
    ):
        """The real runner with a subprocess at its external executor interface."""
        answers = answers or {}
        child_source = """import json,sys,time
from pathlib import Path
a=json.loads(sys.argv[1])
if a.get('entered'): Path(a['entered']).write_text('executor entered')
deadline=time.monotonic()+10
while a.get('release') and not Path(a['release']).exists():
    if time.monotonic()>deadline: raise TimeoutError('fixture release never arrived')
    time.sleep(.01)
if a.get('exit_code'): raise SystemExit(a['exit_code'])
if a.get('artifact',True) and sys.argv[2]=='False':
    Path('result.txt').write_text('Saved report: complete')
print(json.dumps([a.get('outcome','finished'),a.get('output','report saved')]))
"""
        source = """import json,sys,subprocess
from pathlib import Path
import taskledger as L
import taskrun as R
cfg=json.loads(sys.argv[1])
if cfg['started']: Path(cfg['started']).write_text('runner entered')
calls=[]
trace_calls=set()
def trace(frame,event,arg):
    if event=='call' and '/.datacore/lib/' in frame.f_code.co_filename:
        trace_calls.add((frame.f_code.co_filename.rsplit('/lib/',1)[-1],frame.f_code.co_name))
sys.setprofile(trace)
def execute(task, plan_only, timeout):
    calls.append({"id":task["id"],"title":task["title"],"plan_only":plan_only})
    answer=cfg["answers"].get(task["title"],{})
    child=cfg['executor_source']
    p=subprocess.run([sys.executable,'-c',child,json.dumps(answer),str(plan_only)],cwd=task['space'],
                     capture_output=True,text=True,timeout=timeout,check=True)
    return tuple(json.loads(p.stdout))
def sync(space):
    r=L.cycle(space,writer=cfg['writer'],online=False)
    return not (r['refused'] or r['problems'])
r=R.run([Path(s) for s in cfg['spaces']],cfg['writer'],execute,people=lambda a:a=='owner',
        today=cfg['today'],sync=sync,online=False,limit=cfg['limit'],overnight=cfg['overnight'])
sys.setprofile(None)
print('PROMISE_RESULT='+json.dumps({'run':r,'calls':calls,'trace':sorted(trace_calls)}))
"""
        cfg = {
            "spaces": [str(s) for s in spaces],
            "writer": writer,
            "answers": answers,
            "limit": limit,
            "overnight": overnight,
            "today": today,
            "started": str(started) if started else None,
            "executor_source": child_source,
        }
        p = self.py(source, json.dumps(cfg))
        return json.loads(
            next(
                line.removeprefix("PROMISE_RESULT=")
                for line in p.stdout.splitlines()
                if line.startswith("PROMISE_RESULT=")
            )
        )
