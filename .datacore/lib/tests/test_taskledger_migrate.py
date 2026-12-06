"""Migration from the old ledger's decided state (DIP-0034, switch-over phase C).

Written before taskledger_migrate.py. One create per old task, keeping the old id.
"""
from types import SimpleNamespace

import taskledger as L
import taskledger_migrate as M

T0 = "1786394981556.0000.genesis"      # 2026-08-10, an old ledger clock stamp
T1 = "1788891975153.0000.miles"


def item(id, title, status="created", state="TODO", owner=None, closed_at=None, **payload):
    org = payload.pop("org", {"body": "", "priority": None, "properties": {}})
    return SimpleNamespace(id=id, title=title, status=status, owner=owner, closed_at=closed_at,
                           history=[f"{T0} genesis item.create: applied"],
                           payload={"id": id, "title": title, "state": state, "org": org, "level": 2,
                                    "genesis": {}, "outline": [], "overlay": {}, "filetags": [],
                                    "effective_tags": [], "space": "7-x", **payload})


def state_of(state_rule, item):
    return {"created": item.payload.get("state") or "TODO", "dismissed": "CANCELLED",
            "completed": "REVIEW"}.get(item.status) if not item.payload.get("section") else None


def test_one_create_per_task_keeping_old_ids_fields_and_times(tmp_path):
    items = [
        item("org-area", "Operations", state=None, section=True, parent=None),
        item("org-1", "Renew the domain", state="NEXT", parent="org-area", tags=["AI"], scheduled="2026-12-05",
             assignee="miles", org={"body": "Two lines\nof body", "priority": "A",
                                    "properties": {"ID": "org-1", "EFFORT": "1h", "CLOSED": "x"}}),
        item("org-2", "Old idea", status="dismissed", closed_at=T1),
        item("org-3", "Waiting for review", status="completed", owner="tris"),
    ]
    rows = M.creates(items, lambda i: state_of(None, i), writer="migration@mac")
    out = tmp_path / "ledger"
    out.mkdir()
    (out / "migration@mac.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    assert L.check(tmp_path) == []
    state = L.state_of(tmp_path)[0]
    assert set(state) == {"org-area", "org-1", "org-2", "org-3"}
    t = state["org-1"]
    assert (t["title"], t["state"], t["parent"], t["tags"], t["scheduled"], t["assignee"]) == \
        ("Renew the domain", "NEXT", "org-area", ["AI"], "2026-12-05", "miles")
    assert t["priority"] == "A" and t["body"] == "Two lines\nof body"
    assert t["properties"] == {"EFFORT": "1h"}  # ID and CLOSED are printed from fields
    assert t["created"].startswith("2026-08-10")
    assert "genesis" not in t and "org" not in t and "level" not in t
    assert state["org-area"]["state"] is None
    assert state["org-2"]["state"] == "CANCELLED" and state["org-2"]["closed"].startswith("2026-09-08")
    assert state["org-3"]["worker"] == "tris@legacy" and state["org-3"]["holder"] is None


def test_the_comparison_finds_no_difference_on_a_faithful_migration_and_names_one_that_is_not(tmp_path):
    items = [item("org-1", "One", state="NEXT", scheduled="2026-12-05")]
    rows = M.creates(items, lambda i: state_of(None, i), writer="migration@mac")
    (tmp_path / "ledger").mkdir()
    (tmp_path / "ledger" / "migration@mac.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    new = L.state_of(tmp_path)[0]
    assert M.differences(items, new, lambda i: state_of(None, i)) == []
    new["org-1"]["scheduled"] = "2026-12-06"
    assert M.differences(items, new, lambda i: state_of(None, i)) == \
        [{"task": "org-1", "field": "scheduled", "old": "2026-12-05", "new": "2026-12-06"}]


def test_a_task_marked_done_without_a_close_takes_its_closed_time_from_its_last_change():
    """Old tasks set to DONE through the state field were never closed (no closed_at); seen in production."""
    old = item("org-9", "Done by state", state="DONE")
    old.history.append(f"{T1} miles item.update: applied")
    data = M.fields(old, lambda i: "DONE")
    assert data["closed"].startswith("2026-09-08")


def test_a_closed_area_heading_stays_closed():
    """Ten area headings were dismissed in the old ledger; seen in production."""
    area = item("org-area", "Business", status="dismissed", state=None, section=True, closed_at=T1)
    assert M.fields(area, lambda i: None)["state"] == "CANCELLED"
    live = item("org-live", "Engineering", state=None, section=True)
    assert M.fields(live, lambda i: None)["state"] is None


def test_a_migrated_task_keeps_who_created_it():
    """The overnight runner decides plan-only by whether a person created the task; seen in production."""
    old = item("org-7", "Owner's idea")
    old.history = [f"{T0} gregor item.create: applied", f"{T1} miles item.update: applied"]
    assert M.fields(old, lambda i: "TODO")["author"] == "gregor"
