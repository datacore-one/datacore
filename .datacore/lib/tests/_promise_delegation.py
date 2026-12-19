"""The delegation filing/check callers, using an isolated roster and delivery sink."""

import json
from _promise_live import Install


class DelegationInstall(Install):
    def __init__(self, path):
        super().__init__(path)
        self.space = self.repo()
        (self.space / ".datacore/delegation-phase").write_text("delegation\n")
        registry = self.root / ".datacore/registry"
        registry.mkdir()
        (registry / "principals.yaml").write_text(
            "principals:\n  owner: {kind: human, decision: final}\n"
            "  winston: {kind: agent, role: chief of staff}\n"
            "  miles: {kind: agent, role: chief of operations}\n  tris: {kind: agent}\n  data: {kind: agent}\n"
        )

    def file(
        self, title="Prepare the requested document", assignee="miles", sender="owner"
    ):
        data = {
            "title": title,
            "assignee": assignee,
            "state": "NEXT",
            "check": "test -s result.txt && grep -q Saved result.txt && grep -q complete result.txt",
            "properties": {
                "SURFACE": "result.txt",
                "DONE_WHEN": "Saved complete report",
            },
        }
        p = self.py(
            "import sys,json; import delegation as D; "
            "print(json.dumps(D.file(sys.argv[1],json.loads(sys.argv[2]),sender=sys.argv[3],host='fixture',"
            "agent_writer=sys.argv[4],is_person=D._roster_is_person,**D.filing_defaults())))",
            self.space,
            json.dumps(data),
            sender,
            ("winston" if sender == "owner" else sender) + "@fixture",
        )
        task, problem = json.loads(p.stdout)
        assert task and not problem, problem
        return task

    def notify(self):
        return self.py(
            """import sys,json
from pathlib import Path
import delegation as D
root=Path(sys.argv[1])
def deliver(text,to):
    with (root/'deliveries.jsonl').open('a') as h: h.write(json.dumps({'to':to,'text':text})+'\\n')
    return True
D.main(['check','--root',str(root),'--no-fetch','--state-dir',str(root/'check-state')],send=deliver)
""",
            self.root,
        )

    def deliveries(self):
        path = self.root / "deliveries.jsonl"
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )
