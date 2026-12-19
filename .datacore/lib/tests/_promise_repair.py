"""Real morning repair process with local external collector/service transports."""

import json
import shutil
import sys
from _promise_live import Install, LIB


class RepairInstall(Install):
    def __init__(self, path):
        super().__init__(path)
        self.space = self.repo("1-system")
        (self.root / "install.yaml").write_text("roles:\n  system: 1-system\n")
        registry = self.root / ".datacore/registry"
        registry.mkdir()
        (registry / "principals.yaml").write_text(
            "principals:\n  owner: {kind: human, decision: final}\n"
            "  miles: {kind: agent, role: chief of operations}\n"
            "  winston: {kind: agent, role: chief of staff}\n  jobcheck: {kind: agent}\n"
        )
        self.env.update(
            DATACORE_ACTOR="jobcheck", DATACORE_LEDGER_WRITER="jobcheck@fixture"
        )
        self.driver = self.home / "drivers"
        self.driver.mkdir()
        shutil.copyfile(LIB / "morning_repair.py", self.driver / "morning_repair.py")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env["PATH"] = str(self.bin) + ":" + self.env["PATH"]
        self.fault = self.home / "fault.txt"
        self.fault.write_text("FAIL fixture-check  failed local producer\n")
        self.unit = self.home / "failed-unit"
        self.unit.write_text("failed")
        self.program(
            self.driver / "v2_verify_run.sh",
            f"from pathlib import Path\np=Path.home()/'.datacore/state/v2-verify.log'\n"
            f"p.parent.mkdir(parents=True,exist_ok=True)\np.write_text(Path({str(self.fault)!r}).read_text())\n",
        )
        self.program(
            self.driver / "git_fleet_sync.py",
            "print('local collector fixture: no remote transport')\n",
        )
        self.program(
            self.driver / "winston_send.py",
            "from pathlib import Path\nimport sys\n"
            "with (Path.home()/'alerts.txt').open('a') as h: h.write(sys.stdin.read()+'\\n')\n",
        )
        self.program(
            self.bin / "systemctl",
            f"from pathlib import Path\nimport sys\n"
            f"p=Path({str(self.unit)!r})\n"
            "if 'list-units' in sys.argv and p.exists(): print('fixture.service loaded failed failed')\n"
            "elif 'show' in sys.argv: print('oneshot')\n",
        )
        self.program(self.bin / "journalctl", "print('fixture one-shot failed')\n")
        self.program(self.bin / "gh", "print('[]')\n")
        triage = self.home / ".datacore/cos/email-triage.log"
        triage.parent.mkdir(parents=True, exist_ok=True)
        from datetime import datetime, timezone

        triage.write_text(
            f"Completed at {datetime.now(timezone.utc).date()} scanned=1 errors=0\n"
        )
        self.program(
            self.bin / "sudo",
            f"from pathlib import Path\nimport sys\n"
            "assert sys.argv[1:]==['-n','systemctl','start','fixture.service']\n"
            f"Path({str(self.unit)!r}).unlink(missing_ok=True)\n"
            "(Path.home()/'service-reran').write_text('once')\n",
        )

    @staticmethod
    def program(path, body):
        path.write_text(f"#!{sys.executable}\n" + body)
        path.chmod(0o755)

    def command(self, command):
        return self.process(
            [sys.executable, self.driver / "morning_repair.py", command]
        )

    def sweep_state(self):
        files = sorted((self.home / ".datacore/state/morning-repair").glob("*.json"))
        assert files, "sweep wrote no durable state"
        return json.loads(files[-1].read_text())

    def briefing(self):
        files = sorted((self.home / ".datacore/cos/fragments").glob("*/repairs.json"))
        assert files, "recheck wrote no briefing"
        return json.loads(files[-1].read_text())

    def alerts(self):
        p = self.home / "alerts.txt"
        return p.read_text() if p.exists() else ""

    def prior_night(self):
        from datetime import datetime, timedelta, timezone

        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        p = self.home / ".datacore/state/morning-repair" / f"{yesterday}.json"
        p.write_text(json.dumps(self.sweep_state()))


class JobInstall(Install):
    """Current jobcheck CLI, real roster and local producer artifact."""

    def __init__(self, path):
        super().__init__(path)
        self.space = self.repo("1-system")
        (self.space / ".datacore/jobcheck-phase").write_text("jobcheck\n")
        registry = self.root / ".datacore/registry"
        registry.mkdir()
        (registry / "principals.yaml").write_text(
            "principals:\n  owner: {kind: human, decision: final}\n"
            "  miles: {kind: agent, role: chief of operations, machine: worker}\n"
            "  winston: {kind: agent, role: chief of staff, machine: box}\n"
        )
        self.artifact = self.home / "job.log"
        self.artifact.write_text("failed: local producer\n")
        self.manifest = self.home / "manifest.yaml"
        self.manifest.write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "name": "fixture-job",
                            "machine": "box",
                            "cmd": "local-producer",
                            "schedule": "hourly",
                            "artifacts": [
                                {
                                    "path": str(self.artifact),
                                    "check": "last_line_regex",
                                    "arg": "^OK$",
                                    "max_age_hours": 1,
                                }
                            ],
                        }
                    ]
                }
            )
        )
        self.bin = self.home / "bin"
        self.bin.mkdir()
        RepairInstall.program(
            self.bin / "gh",
            """import json,sys
from pathlib import Path
state=Path.home()/'fixture-prs.json'
if sys.argv[1:3]==['pr','create']:
    state.write_text(json.dumps([{'number':1,'url':'https://example.invalid/pr/1'}]))
    print('https://example.invalid/pr/1')
elif sys.argv[1:3]==['pr','list']:
    print(state.read_text() if state.exists() else '[]')
elif sys.argv[1:3]==['pr','view']:
    print(json.dumps({'files':[{'path':'src/producer.py'}]}))
else:
    raise SystemExit('unsupported fixture PR command')
""",
        )
        self.env["PATH"] = str(self.bin) + ":" + self.env["PATH"]

    def verify(self):
        return self.process(
            [
                sys.executable,
                LIB / "jobcheck.py",
                "run",
                "--machine",
                "box",
                "--space",
                self.space,
                "--manifest",
                self.manifest,
            ],
            check=False,
        )

    def repair(self):
        tasks = [
            t
            for t in self.state(self.space)[0].values()
            if t.get("key") == "repair:fixture-job"
        ]
        assert len(tasks) == 1, tasks
        return tasks[0]
