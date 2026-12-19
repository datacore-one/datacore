"""Disposable historical fixture driver, launched only with original tools on sys.path.

It generates history through the archived writer, invokes the actual archived
migration CLI, and exports observable expectations for the CURRENT task reader.
The legacy-rule context is the original fixture for pre-retirement admissions.
"""
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

old_lib, case, scenario = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(old_lib))
import pytest
import actor_identity
from ledger import hub as H
from ledger.fold import org_task_state
from tests import test_ledger_hub as T
from tests._legacy_void import legacy_void_rules
from tests.test_ledger_hub_round5 import _confirmed, _replica, _void


def digest(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def timestamp(stamp):
    return datetime.fromtimestamp(int(stamp.split(".")[0]) / 1000, timezone.utc).isoformat()


def convert(space, destination, registry, principals):
    before = digest(space)
    keys = case / "migration-public-keys"
    keys.mkdir(exist_ok=True)
    shutil.copyfile(registry, keys / "registry.yaml")
    root = case / "migration-root"
    (root / ".datacore/registry").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(principals, root / ".datacore/registry/principals.yaml")
    env = dict(os.environ, DATACORE_KEYS_DIR=str(keys), DATACORE_ROOT=str(root))
    result = subprocess.run([sys.executable, str(old_lib / "taskledger_migrate.py"), str(space),
                             "--out", str(destination), "--writer", "migration@fixture"],
                            capture_output=True, text=True, env=env, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"] and report["tasks"] == report["identical"] and not report["differences"], report
    assert digest(space) == before, "the migration changed its historical source"
    return str(destination)


case.mkdir(parents=True)
with pytest.MonkeyPatch.context() as patch:
    if scenario == "replicas":
        from tests import test_promise_LED14_every_machine_same_state as original
        env = T.Env(case, patch)
        try:
            history = original.history.__wrapped__(env, patch)
            original.test_every_replica_works_out_the_same_state_and_receipts(env, history)
            source = env.hub_dir
            old = H.authoritative_state(source, registry_path=env.registry)
            assert set(old.items) == {"t1", "t2", "t3"}
            expected = {key: {"state": org_task_state(item), "assignee": item.payload.get("assignee"),
                              "holder": None, "created": timestamp(item.history[0].split(" ")[0]),
                              "author": item.history[0].split(" ")[1], "created_by": "migration@fixture"}
                        for key, item in old.items.items()}
            assert old.items["t1"].status == "dismissed" and expected["t1"]["state"] == "DONE"
            assert old.items["t1"].closed_at
            expected["t1"]["closed"] = timestamp(old.items["t1"].closed_at)
            assert expected["t2"]["assignee"] == "wa"
            replica = _replica(env, source)
            destinations = [convert(s, case / f"migrated-{n}", env.registry, actor_identity.PRINCIPALS)
                            for n, s in enumerate((source, replica))]
        finally:
            env.close()
    elif scenario == "reversal":
        env = T.Env(case, patch)
        try:
            hub, own, worker, owner, done = _confirmed(env, patch)
            own.append("item.create", {"id": "details", "title": "Keep the migration fields", "state": "NEXT",
                       "assignee": "wa", "parent": "t", "tags": ["AI", "research"],
                       "scheduled": "2026-12-20", "deadline": "2026-12-23",
                       "org": {"priority": "A", "body": "Two lines\nof evidence",
                               "properties": {"DONE_WHEN": "The report is saved", "EFFORT": "1h"}}})
            with legacy_void_rules():
                reversal, answer = owner.append("ledger.void", _void(done))
            assert answer["status"] == "accepted"
            hub.seal()
            held = H.authoritative_state(env.hub_dir, registry_path=env.registry).items["t"]
            assert held.status == "claimed" and held.owner == "wa", "fixture is not held before migration"
            assert owner.receipt_check(env.hub_dir, required=[reversal.hash])["status"] == "confirmed"
            assert worker.receipt_check(env.hub_dir, required=[done.hash])["status"] == "failed"
            expected = {"t": {"state": "TODO", "assignee": "wa", "holder": None, "worker": "wa@legacy"}}
            expected["t"].update(created=timestamp(held.history[0].split(" ")[0]), author="own",
                                 created_by="migration@fixture")
            expected["details"] = {"title": "Keep the migration fields", "state": "NEXT", "assignee": "wa",
                                   "parent": "t", "tags": ["AI", "research"], "scheduled": "2026-12-20",
                                   "deadline": "2026-12-23", "priority": "A", "body": "Two lines\nof evidence",
                                   "properties": {"DONE_WHEN": "The report is saved", "EFFORT": "1h"},
                                   "holder": None}
            destinations = [convert(env.hub_dir, case / "migrated", env.registry, actor_identity.PRINCIPALS)]
        finally:
            env.close()
    elif scenario.startswith("authority-"):
        from tests import test_promise_LED5_void_authority as original
        from ledger import keys
        actor = scenario.removeprefix("authority-")
        original._registry(case, patch, "voiders: [tris]\n")
        space, path, seq, event_hash = original._forged_space(case)
        original._void(space, actor, seq, event_hash)
        old = H.authoritative_state(space)
        assert ("forged" not in old.items) == (actor == "tris"), list(old.items)
        if actor != "tris":
            assert original._void_reported(space)
        expected = {key: {"title": item.title, "state": org_task_state(item), "holder": None}
                    for key, item in old.items.items()}
        destinations = [convert(space, case / "migrated", keys.DEFAULT_REGISTRY_PATH, actor_identity.PRINCIPALS)]
    elif scenario == "side-list":
        from tests import test_promise_LED4_no_side_list as original
        from ledger import keys
        root = original._root(case)
        patch.setattr(actor_identity, "PRINCIPALS", root / ".datacore/registry/principals.yaml")
        space, seq, stored, computed = original._forged(root)
        original._side_list(root, seq, stored, computed)
        assert original._cli(root, "verify", "--space", str(space)).returncode == 1
        from ledger.log import EventLog
        from tests._legacy_void import append_legacy_void
        append_legacy_void(EventLog(space, "gregor"), {"log": "miles.jsonl", "seq": seq,
                            "hash": stored, "reason": "historical authorized correction"})
        result = original._cli(root, "verify", "--space", str(space))
        assert result.returncode == 0 and "1 voided record(s)" in result.stdout, result.stdout + result.stderr
        expected = {"t1": {"title": "real", "state": "NEXT", "holder": None},
                    "t2": {"title": "later", "state": "NEXT", "holder": None}}
        destinations = [convert(space, case / "migrated", keys.DEFAULT_REGISTRY_PATH, actor_identity.PRINCIPALS)]
    else:
        raise AssertionError(f"unknown scenario: {scenario}")
    print(json.dumps({"revision": "7e9079d791f3cb82319a8a60210b3eeeb53f5d23", "expected": expected,
                      "destinations": destinations, "source_unchanged": True}))
