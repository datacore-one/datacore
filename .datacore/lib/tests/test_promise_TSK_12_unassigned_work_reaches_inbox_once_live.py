"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_unassigned_work_is_filed_once_in_owner_inbox(tmp_path):
    i = Install(tmp_path)
    owner = i.repo("0-personal")
    s = i.repo()
    (i.root / "install.yaml").write_text("roles:\n  personal: 0-personal\n  system: 1-team\n")
    (s / ".datacore/delegation-phase").write_text("delegation\n")
    i.add(
        s, "Unassigned work", assignee=None, scheduled="2026-01-01", properties={}
    )
    source = """import sys,json
from pathlib import Path
import delegation as D
root=Path(sys.argv[1]); sent=root/'delivery.jsonl'
def send(text,to):
    with sent.open('a') as h: h.write(json.dumps({'to':to,'text':text})+'\\n')
    return True
D.main(['check','--root',str(root),'--no-fetch','--state-dir',str(root/'check-state')],send=send,is_person=lambda a:a=='owner')
"""
    i.py(source, i.root)
    i.py(source, i.root)
    # The promise is an inbox item, not only an alert or a deduped log.
    from org_workspace import OrgWorkspace, Query

    ws = OrgWorkspace()
    ws.load(str(owner / "org/inbox.org"))
    items = [t for t in Query(ws).by_state("TODO") if "Unassigned work" in t.heading]
    assert len(items) == 1, "unassigned work was not filed once in the owner's inbox"
