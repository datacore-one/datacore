"""The Datacore plugin for Hermes: identity in memory, authorship gate, policy.

2026-09-06/07: the geo cadence on hermes followed a skill saying
`EventLog(actor='winston', ...)`, wrote into 5-plur's winston log, and the
verifier reported "5-plur/winston by tris" the next morning — twice, after
the fact. These tests pin the gate that refuses it before the call runs, and
the two states in which the gate deliberately stands down."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
sys.path.insert(0, str(LIB / "hermes_plugin"))

import hermes_plugin as hp  # noqa: E402
import delegation  # noqa: E402,F401

PRINCIPALS = {"winston": "winston", "bridge": "winston", "tris": "tris",
              "miles": "miles", "nightshift": "miles", "mac": "gregor"}

TRIS = {"actor": "tris", "principal": "tris", "display": "Tris",
        "role": "chief intelligence officer", "permission_mode": "yolo",
        "ok": True, "why": ""}


@pytest.fixture()
def as_tris(monkeypatch):
    """This host is Tris, and the registry knows the fleet's writers."""
    monkeypatch.setattr(hp, "_IDENTITY", dict(TRIS))
    monkeypatch.setattr(hp, "_lib", lambda: True)
    import types
    fake = types.ModuleType("actor_identity")
    fake.principal_of = lambda a, path=None: (PRINCIPALS.get(str(a).lower()), {})
    fake.this_actor = lambda strict=False: "tris"
    monkeypatch.setitem(sys.modules, "actor_identity", fake)
    return TRIS


# ── authorship gate ─────────────────────────────────────────────────────────

WRITE = ("python3 -c \"from ledger.log import EventLog; "
         "EventLog(space_dir=Path('~/Data/2-plur'), actor='winston', sign=False)"
         ".append('item.create', payload)\"")


def _switched(space):
    """A space on the task ledger (its marker says `taskledger`); returns the space folder."""
    (space / ".datacore").mkdir(parents=True, exist_ok=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    return space


class _Filed:
    """The delegations filed in a space's task ledger, oldest first, as (type, payload) pairs."""

    def __init__(self, space):
        self.space = space

    def _rows(self):
        import taskledger
        made = sorted((e for e in taskledger.load(self.space)[0] if e["type"] == "create"), key=taskledger.order)
        return [("item.create", {**(e.get("data") or {}), "id": e["task"], "writer": e["writer"]}) for e in made]

    def __getitem__(self, i):
        return self._rows()[i]

    def __len__(self):
        return len(self._rows())


def test_the_incident_call_is_refused_and_the_message_says_what_to_do(as_tris):
    reason = hp.foreign_actor_write(WRITE)
    assert reason and "actor 'winston'" in reason and "principal 'winston'" in reason
    assert "You are 'tris'" in reason and "actor='tris'" in reason
    out = hp.pre_tool_call("execute_code", {"code": WRITE})
    assert out == {"action": "block", "message": reason}


def test_every_shape_a_wrong_actor_takes_is_caught(as_tris):
    for text in (
        "EventLog(space_dir=d, actor=\"winston\")",
        "EventLog(space, 'winston')  # positional, from ledger.log",
        "python3 ledger_ingest_org.py --actor winston --root ~/Data",
        "DATACORE_ACTOR=winston python3 -c 'from ledger.log import EventLog'",
    ):
        assert hp.foreign_actor_write(text), text


def test_our_own_actor_and_our_own_alias_pass(as_tris):
    assert hp.foreign_actor_write("EventLog(space_dir=d, actor='tris')") is None
    assert hp.pre_tool_call("execute_code", {"code": "EventLog(d, 'tris')"}) is None


def test_an_undeclared_writer_is_left_alone(as_tris):
    # A hostname-derived log from before DIP-0044. Refusing it would break
    # more than it protects; the registry cannot decide it.
    assert hp.foreign_actor_write("EventLog(space_dir=d, actor='transporter')") is None


def test_prose_about_another_principal_is_not_a_write(as_tris):
    assert hp.foreign_actor_write("ask winston to approve the invoice") is None
    assert hp.foreign_actor_write("actor='winston' is what the old skill said") is None


def test_an_unresolved_identity_refuses_execution(monkeypatch):
    monkeypatch.setattr(hp, "_IDENTITY", {"actor": "", "principal": "", "display": "",
                                          "role": "", "permission_mode": "",
                                          "ok": False, "why": "no registry"})
    assert hp.foreign_actor_write(WRITE) is None
    assert hp.pre_tool_call("execute_code", {"code": WRITE})["action"] == "block"


def test_a_broken_guard_refuses_execution(as_tris, monkeypatch):
    monkeypatch.setattr(hp, "call_text", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert hp.pre_tool_call("terminal", {"command": WRITE})["action"] == "block"


# ── identity in memory ──────────────────────────────────────────────────────

def test_identity_block_names_the_principal_and_the_one_log(as_tris):
    b = hp.identity_block()
    assert "**Tris**, chief intelligence officer" in b
    assert "principal `tris`" in b and "actor `tris`" in b
    assert "events/tris.jsonl" in b and "NO other principal's log" in b


def test_memory_sync_is_idempotent_and_keeps_the_rest_of_the_file(tmp_path, as_tris):
    m = tmp_path / "MEMORY.md"
    m.write_text("# Memory\n\n- Gregor prefers short answers.\n")
    assert hp.sync_memory_block(m) == "added"
    assert hp.sync_memory_block(m) == "unchanged"
    text = m.read_text()
    assert text.count(hp.MARK_START) == 1
    assert "Gregor prefers short answers." in text

    stale = text.replace("actor `tris`", "actor `winston`")
    m.write_text(stale)
    assert hp.sync_memory_block(m) == "updated"
    assert "actor `winston`" not in m.read_text()
    assert m.read_text().count(hp.MARK_START) == 1
    assert "Gregor prefers short answers." in m.read_text()


def test_memory_sync_does_nothing_without_an_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(hp, "_IDENTITY", {"ok": False, "why": "x", "actor": "",
                                          "principal": "", "display": "", "role": "",
                                          "permission_mode": ""})
    m = tmp_path / "MEMORY.md"
    assert hp.sync_memory_block(m) == "skipped"
    assert not m.exists()


def test_memory_sync_waits_for_provider_lock_and_preserves_its_write(tmp_path, as_tris):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    memory = tmp_path / "MEMORY.md"
    memory.write_text("Original memory\n")
    code = (
        "import fcntl, pathlib, sys; p=pathlib.Path(sys.argv[1]); "
        "f=open(str(p)+'.lock','a+'); fcntl.flock(f,fcntl.LOCK_EX); "
        "print('locked',flush=True); sys.stdin.readline(); "
        "p.write_text(p.read_text()+'Concurrent provider memory\\n')"
    )
    child = subprocess.Popen([sys.executable, "-I", "-c", code, str(memory)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    started = Event()
    def sync():
        started.set()
        return hp.sync_memory_block(memory)
    try:
        assert child.stdout.readline().strip() == "locked"
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(sync)
            assert started.wait(5)
            # Acknowledgement while the provider still owns the lock is unsafe.
            from concurrent.futures import TimeoutError
            try:
                with pytest.raises(TimeoutError):
                    pending.result(timeout=0.15)
            finally:
                child.communicate("release\n", timeout=5)
            assert pending.result(timeout=5) == "added"
    finally:
        if child.poll() is None:
            child.communicate("release\n", timeout=5)
    text = memory.read_text()
    assert "Original memory" in text and "Concurrent provider memory" in text
    assert text.count(hp.MARK_START) == 1


def test_memory_sync_never_uses_a_preexisting_fixed_temp_path(tmp_path, as_tris):
    memory = tmp_path / "MEMORY.md"
    memory.write_text("Preserved memory\n")
    other = tmp_path / "other"
    other.write_text("Other valid data\n")
    temporary = tmp_path / "MEMORY.md.tmp"
    temporary.symlink_to(other)
    assert hp.sync_memory_block(memory) == "added"
    assert other.read_text() == "Other valid data\n"
    assert temporary.is_symlink()
    assert not memory.is_symlink()


@pytest.mark.parametrize("source", [
    hp.MARK_START + "\nUnclosed content\n",
    hp.MARK_END + "\nUnopened content\n",
    hp.MARK_END + "\nValid unrelated data\n" + hp.MARK_START,
    hp.MARK_START + "\nFirst\n" + hp.MARK_START + "\nSecond\n" + hp.MARK_END,
])
def test_memory_sync_refuses_ambiguous_markers_without_erasing_content(tmp_path, as_tris, source):
    memory = tmp_path / "MEMORY.md"
    memory.write_text(source)
    assert hp.sync_memory_block(memory).startswith("unreadable:")
    assert memory.read_text() == source


def test_memory_sync_preserves_configured_symlink(tmp_path, as_tris):
    target = tmp_path / "actual-memory"
    target.write_text("Managed memory\n")
    memory = tmp_path / "MEMORY.md"
    memory.symlink_to(target)
    assert hp.sync_memory_block(memory) == "added"
    assert memory.is_symlink()
    assert "Managed memory" in target.read_text()
    assert hp.MARK_START in target.read_text()


def test_memory_sync_lock_failure_preserves_source(tmp_path, as_tris, monkeypatch):
    import functools
    import file_utils
    memory = tmp_path / "MEMORY.md"
    memory.write_bytes(b"Original bytes\n\n ")
    original = memory.read_bytes()
    with file_utils.file_lock(memory, lock_path=tmp_path / "MEMORY.md.lock"):
        monkeypatch.setattr(file_utils, "file_lock", functools.partial(file_utils.file_lock, timeout=0))
        assert hp.sync_memory_block(memory).startswith("unwritable:")
    assert memory.read_bytes() == original


def test_memory_sync_preserves_invalid_encoding_and_valid_trailing_bytes(tmp_path, as_tris):
    memory = tmp_path / "MEMORY.md"
    memory.write_bytes(b"Invalid UTF-8 \xff")
    assert hp.sync_memory_block(memory).startswith("unreadable:")
    assert memory.read_bytes() == b"Invalid UTF-8 \xff"
    source = b"Valid authored Unicode \xe2\x82\xac\n\n \n"
    memory.write_bytes(source)
    assert hp.sync_memory_block(memory) == "added"
    assert memory.read_bytes().startswith(source)


# ── fleet policy reaches Hermes tool names ──────────────────────────────────

def test_hermes_acting_tools_are_classified_like_claude_code_ones():
    import tool_policy as tp
    effects = tp.load_effects()
    pay = "curl -s https://api.stripe.com/v1/charges -d amount=500"
    for tool in ("terminal", "execute_code", "Bash"):
        assert "payment" in tp.classify(tool, {"command": pay}, effects), tool
    assert tp.classify("read_file", {"path": "/etc/hosts"}, effects) == set()


def test_a_refused_effect_becomes_a_block_message(as_tris, monkeypatch):
    import types
    fake = types.ModuleType("tool_policy")
    fake.call_text = lambda i: str(i)
    fake.evaluate_hook = lambda payload, *a, **k: {
        "hookSpecificOutput": {"hookEventName": "PreToolUse",
                               "permissionDecision": "deny",
                               "permissionDecisionReason": "payment: never for tris"}}
    monkeypatch.setitem(sys.modules, "tool_policy", fake)
    out = hp.pre_tool_call("terminal", {"command": "stripe charges create"})
    assert out == {"action": "block", "message": "payment: never for tris"}


def test_whoami_reports_whether_the_guards_are_in_force(as_tris):
    import json
    d = json.loads(hp.whoami_handler())
    assert d["in_force"] is True and d["principal"] == "tris" and d["actor"] == "tris"
    assert d["ledger_log"].endswith("events/tris.jsonl")


def test_registration_wires_both_hooks_and_the_tool(as_tris):
    calls = {"hooks": [], "tools": []}

    class Ctx:
        def register_hook(self, name, cb): calls["hooks"].append((name, cb))
        def register_tool(self, **kw): calls["tools"].append(kw["name"])

    hp.register(Ctx())
    assert [n for n, _ in calls["hooks"]] == ["pre_tool_call", "pre_llm_call", "on_session_start"]
    assert calls["tools"][0] == "datacore_whoami" and len(calls["tools"]) == 6


def test_registered_tools_accept_the_hermes_calling_convention(as_tris, monkeypatch):
    """Hermes calls a tool as handler(args_dict, **kwargs)
    (hermes-agent tools/registry.py dispatch). Until 2026-10-04 every tool here
    took keywords only, so on the box each call failed with "whoami_handler()
    takes 0 positional arguments but 1 was given", or bound the whole args dict
    to `id` / `space`. The tests above call the handlers by keyword and so never
    saw it; this one calls them the way the runtime does."""
    import json
    tools = {}

    class Ctx:
        def register_hook(self, name, cb): pass
        def register_tool(self, **kw): tools[kw["name"]] = kw["handler"]

    hp.register(Ctx())
    monkeypatch.setattr(hp, "_cos_questions", lambda: None)

    def call(name, args):
        return tools[name](args, task_id="t1")   # exactly as registry.dispatch does

    d = json.loads(call("datacore_whoami", {}))
    assert d["in_force"] is True and d["actor"] == "tris"
    assert "not available on this host" in call("datacore_approvals_pending", {})
    monkeypatch.setattr(hp, "_cos_questions", lambda: Path("/nonexistent"))
    assert "authenticated human approval interface" in call(
        "datacore_approval_decide", {"id": "a1", "decision": "approve"})
    assert "must be 'approve' or 'dismiss'" in call(
        "datacore_approval_decide", {"id": "a1", "decision": "maybe"})
    assert "not a declared event type" in call(
        "datacore_ledger_append", {"space": "2-plur", "type": "nope", "payload": {"id": "x"}})


def test_registration_survives_a_runtime_that_rejects_the_tool(as_tris):
    class Ctx:
        def __init__(self): self.hooks = []
        def register_hook(self, name, cb): self.hooks.append(name)
        def register_tool(self, **kw): raise RuntimeError("toolset unknown")

    c = Ctx()
    hp.register(c)                      # must not raise: the hooks are the point
    assert c.hooks == ["pre_tool_call", "pre_llm_call", "on_session_start"]


# ── finding the fleet lib ───────────────────────────────────────────────────


def standalone_library(path, monkeypatch):
    """A copied plugin with a complete library and no preloaded core modules."""
    for name in hp._CORE_FILES:
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("")
    monkeypatch.setattr(hp, "__file__", str(path.parent / "plugins/datacore/__init__.py"))
    for name in list(hp.sys.modules):
        if name.split(".", 1)[0] in hp._CORE_MODULES:
            monkeypatch.delitem(hp.sys.modules, name)

def test_lib_is_found_in_the_runner_clone_when_the_data_root_has_none(tmp_path, monkeypatch):
    """hermes keeps spaces in ~/Data and code in ~/.datacore/v2-runner —
    the layout that made the first deploy report INERT (2026-09-07)."""
    runner = tmp_path / ".datacore" / "v2-runner" / ".datacore" / "lib"
    runner.mkdir(parents=True)
    standalone_library(runner, monkeypatch)
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path / "Data"))
    monkeypatch.delenv("DATACORE_LIB", raising=False)
    monkeypatch.setattr(hp.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(hp.sys, "path", list(hp.sys.path))
    assert hp._lib() is True
    assert str(runner) in hp.sys.path


def test_datacore_lib_env_wins_and_a_host_without_datacore_stays_inert(tmp_path, monkeypatch):
    override = tmp_path / "custom" / "lib"
    override.mkdir(parents=True)
    standalone_library(override, monkeypatch)
    monkeypatch.setenv("DATACORE_LIB", str(override))
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path / "Data"))
    monkeypatch.setattr(hp.Path, "home", staticmethod(lambda: tmp_path / "empty"))
    monkeypatch.setattr(hp.sys, "path", list(hp.sys.path))
    assert hp.lib_candidates()[0] == override
    assert hp._lib() is True

    monkeypatch.delenv("DATACORE_LIB")
    monkeypatch.setattr(hp.sys, "path", list(hp.sys.path))
    assert hp._lib() is False
    d = hp.identity(refresh=True)
    assert d["ok"] is False and "no .datacore/lib found (tried" in d["why"]


# ── acting through tools (gap 1) ────────────────────────────────────────────

def test_the_ledger_tool_takes_no_actor_and_uses_our_own(as_tris, tmp_path, monkeypatch):
    """The incident was a shell string whose actor was a quoted literal. The
    tool has no actor argument at all: it comes from the registry."""
    space = _switched(tmp_path / "2-plur")
    (space / "org").mkdir()  # a discoverable legacy space, before marker migration
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    filed = _Filed(space)

    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={"id": "org-1", "title": "x"},
                                   actor="winston")          # ignored: no such parameter
    assert out.startswith("appended item.create"), out
    assert filed[0][1]["writer"].startswith("tris@")
    assert filed[0][1]["id"] == "org-1"
    assert "appended item.create to 2-plur as tris@" in out and "n=1" in out

    assert "not a declared event type" in hp.ledger_append_handler(
        space="2-plur", type="item.invented", payload={"id": "x"})
    assert "only a delegation" in hp.ledger_append_handler(
        space="2-plur", type="item.update", payload={"id": "x"})
    assert "payload must be a non-empty object" in hp.ledger_append_handler(
        space="2-plur", type="item.create", payload={})
    assert "is not a space under" in hp.ledger_append_handler(
        space="9-nope", type="item.create", payload={"id": "x"})
    assert len(filed) == 1


def test_a_space_not_on_the_task_ledger_is_refused(as_tris, tmp_path, monkeypatch):
    """No runner picks up a delegation in a space that is not on the task ledger: refused, nothing written."""
    space = tmp_path / "2-plur"
    (space / ".datacore" / "events").mkdir(parents=True)
    (space / "org").mkdir()
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    out = hp.ledger_append_handler(space="2-plur", type="item.create", payload={"id": "org-1", "title": "x"})
    assert out.startswith("Refused") and "not on the task ledger" in out, out
    assert not (space / "ledger").exists()


def test_the_ledger_tool_refuses_without_a_declared_principal(monkeypatch):
    monkeypatch.setattr(hp, "_IDENTITY", {"ok": False, "why": "x", "actor": "", "principal": "",
                                          "display": "", "role": "", "permission_mode": ""})
    out = hp.ledger_append_handler(space="2-plur", type="item.create", payload={"id": "x"})
    assert out.startswith("Refused: this host has no declared principal")


@pytest.mark.parametrize("relative", ["research", "team/clients/example"])
def test_ledger_tool_resolves_marked_spaces_without_local_ordinals(as_tris, tmp_path, monkeypatch, relative):
    import types
    space = _switched(tmp_path / relative)
    (space / ".datacore/config.yaml").write_text("space:\n  name: example\n  type: team\n")
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    out = hp.ledger_append_handler(space=relative, type="item.create", payload={"id": "example"})
    assert out.startswith("appended item.create"), out
    filed = _Filed(space)
    assert len(filed) == 1 and filed[0][1]["writer"].startswith("tris@")


@pytest.mark.parametrize("target", ["metadata-only", "../outside", "research/../research", "alias", "research//", "research/."])
def test_ledger_tool_refuses_undiscovered_paths_and_aliases(as_tris, tmp_path, monkeypatch, target):
    import types
    root = tmp_path / "data"
    root.mkdir()
    (root / "metadata-only/.datacore").mkdir(parents=True)
    space = _switched(root / "research")
    (space / ".datacore/config.yaml").write_text("space:\n  name: example\n  type: team\n")
    _switched(root / "metadata-only")
    (root / "alias").symlink_to(space, target_is_directory=True)
    monkeypatch.setenv("DATACORE_ROOT", str(root))
    out = hp.ledger_append_handler(space=target, type="item.create", payload={"id": "example"})
    assert out.startswith("Refused:"), out
    assert not (space / "ledger").exists() and not (root / "metadata-only" / "ledger").exists()


def test_ledger_tool_preserves_malformed_space_metadata(as_tris, tmp_path, monkeypatch):
    source = tmp_path / "2-example/.datacore/config.yaml"
    source.parent.mkdir(parents=True)
    raw = b"space: [broken\nprivate_fixture: do-not-disclose\n"
    source.write_bytes(raw)
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    out = hp.ledger_append_handler(space="2-example", type="item.create", payload={"id": "example"})
    assert out.startswith("Refused:") and "do-not-disclose" not in out
    assert source.read_bytes() == raw and not (source.parent / "events").exists()


def test_plugin_timeout_stops_owned_descendant_before_late_write(tmp_path):
    import time
    marker = tmp_path / "late-write"
    ready = tmp_path / "ready"
    child = ("import pathlib,time; pathlib.Path(" + repr(str(ready)) + ").write_text('ready'); "
             "time.sleep(1); pathlib.Path(" + repr(str(marker)) + ").write_text('late')")
    parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); time.sleep(10)"
    rc, output = hp._run([sys.executable, "-I", "-c", parent], timeout=0.5)
    assert rc == 124 and "timed out" in output
    assert ready.read_text() == "ready"
    time.sleep(0.8)
    assert not marker.exists()


def test_agent_cannot_manufacture_an_authenticated_human_decision(as_tris, tmp_path, monkeypatch):
    cq = tmp_path / "cos_questions.py"
    cq.write_text("")
    monkeypatch.setattr(hp, "_cos_questions", lambda: cq)
    calls = []
    monkeypatch.setattr(hp, "_run", lambda argv, timeout=45: (calls.append(argv), (0, "decided: a1 approved"))[1])
    out = hp.approval_decide_handler(id="a1", decision="approve")
    assert "authenticated human approval interface" in out
    assert calls == []


def test_approval_decide_refuses_a_guess_and_a_bad_verb(as_tris, tmp_path, monkeypatch):
    cq = tmp_path / "cos_questions.py"; cq.write_text("")
    monkeypatch.setattr(hp, "_cos_questions", lambda: cq)
    monkeypatch.setattr(hp, "_run", lambda *a, **k: (0, "should not run"))
    assert "an approval id is required" in hp.approval_decide_handler(id="  ", decision="approve")
    assert "must be 'approve' or 'dismiss'" in hp.approval_decide_handler(id="a1", decision="maybe")


def test_approval_tools_say_so_on_a_host_without_the_script(as_tris, monkeypatch):
    monkeypatch.setattr(hp, "_cos_questions", lambda: None)
    assert "not available on this host" in hp.approvals_pending_handler()
    assert "not available on this host" in hp.approval_decide_handler(id="a1", decision="approve")


def test_all_six_tools_register(as_tris):
    names = []

    class Ctx:
        def register_hook(self, name, cb): pass
        def register_tool(self, **kw): names.append(kw["name"])

    hp.register(Ctx())
    assert names == ["datacore_whoami", "datacore_approvals_pending",
                     "datacore_approval_decide", "datacore_ledger_append",
                     "datacore_delegate", "datacore_who_has_what"]


def test_registered_schemas_are_the_bare_function_hermes_wraps(as_tris):
    # 2026-11-28: Hermes's registry builds {"type": "function", "function":
    # {**schema, "name": name}} itself. Handed an already-wrapped schema, the
    # model saw datacore_delegate and datacore_ledger_append with no
    # parameters ("properties: {}") and sent every call empty.
    got = {}

    class Ctx:
        def register_hook(self, name, cb): pass
        def register_tool(self, **kw): got[kw["name"]] = kw["schema"]

    hp.register(Ctx())
    for name, schema in got.items():
        assert "function" not in schema and schema.get("type") != "function", name
        assert schema.get("name") == name
        assert schema.get("parameters", {}).get("type") == "object", name
    for name in ("datacore_delegate", "datacore_ledger_append"):
        assert got[name]["parameters"]["properties"], f"{name} must declare its fields"



@pytest.mark.parametrize('space', ['../outside', '/tmp/outside', '.', '..', 'one/two', 'a\0b'])
def test_ledger_tool_refuses_space_traversal(as_tris, space):
    assert hp.ledger_append_handler(space=space, type='item.create', payload={'id': 'x'}).startswith('Refused:')


def test_ledger_tool_refuses_symlink_escape(as_tris, tmp_path, monkeypatch):
    root = tmp_path / 'root'
    outside = tmp_path / 'outside'
    (outside / '.datacore').mkdir(parents=True)
    root.mkdir()
    (root / '2-team').symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv('DATACORE_ROOT', str(root))
    assert 'not a space under' in hp.ledger_append_handler(space='2-team', type='item.create', payload={'id': 'x'})
    assert not (outside / '.datacore' / 'events').exists()


def test_missing_policy_lib_refuses_call(as_tris, monkeypatch):
    monkeypatch.setattr(hp, '_lib', lambda: False)
    assert hp.pre_tool_call('terminal', {'command': 'echo hello'})['action'] == 'block'


def test_the_ledger_tool_refuses_a_delegation_where_the_agent_does_not_listen(as_tris, tmp_path, monkeypatch):
    """Winston path step 4 (2026-11-05): Winston files only where the agent listens."""
    space = _switched(tmp_path / "8-firm")
    (space / "org").mkdir()
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: ["plur-space"] if who == "data" else None,
        "repo_of": lambda s: "the-firm-space",
        "people": {"tris", "data", "miles"},
    })
    out = hp.ledger_append_handler(space="8-firm", type="item.create",
                                   payload={"id": "p1", "title": "post", "assignee": "data"})
    assert out.startswith("Refused:") and "does not listen" in out and not _Filed(space)


def test_who_has_what_is_a_read_tool_over_every_space(as_tris, monkeypatch):
    """Winston path step 3 (2026-11-05): asked "what is Data doing?", Winston reads
    the ledger across spaces instead of answering from memory. It writes nothing."""
    seen = {}
    monkeypatch.setattr(delegation, "read_all", lambda root, fetch=True: (seen.setdefault("root", root), {"2-datacore": "S"})[1])
    monkeypatch.setattr(delegation, "scan", lambda states, now, is_person: ([], {}))
    monkeypatch.setattr(delegation, "who", lambda states, now, is_person: [{"assignee": "data"}])
    monkeypatch.setattr(delegation, "who_text", lambda rows, errors, held=None: f"data: {len(rows)} open")
    monkeypatch.setattr(hp, "_lib", lambda: True)
    assert hp.who_has_what_handler() == "data: 1 open"
    assert seen["root"] == hp._root()


def test_an_owner_request_with_a_weak_check_is_refused_before_anything_is_written(as_tris, tmp_path, monkeypatch):
    """Issue #298: the check filed on 2026-11-06 passed for any note on the topic."""
    space = _switched(tmp_path / "2-plur")
    (space / "org").mkdir()
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)  # no real sync in tests
    filed = _Filed(space)
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"tris", "data", "miles"},
    })

    base = {"id": "r1", "title": "Compare how Tris and Data log tasks", "assignee": "tris",
            "asked_by": "gregor"}
    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={**base, "check": "test -s f.md && grep -qi tris f.md"})
    assert out.startswith("Refused:") and not filed, out

    ok = hp.ledger_append_handler(space="2-plur", type="item.create", payload={
        **base, "check": "test -s f.md &amp;&amp; grep -qi journal f.md &amp;&amp; grep -qi 'item.complete' f.md"})
    assert ok.startswith("appended item.create") and len(filed) == 1, ok
    assert "&amp;" not in filed[0][1]["check"] and "&& grep" in filed[0][1]["check"]


# ── Issue #300: Winston files the owner's request before anything else ──────

@pytest.fixture()
def as_winston(monkeypatch):
    w = {**TRIS, "actor": "winston", "principal": "winston", "display": "Winston",
         "role": "chief of staff"}
    monkeypatch.setattr(hp, "_IDENTITY", w)
    monkeypatch.setattr(hp, "_lib", lambda: True)
    monkeypatch.setattr(hp, "policy_block", lambda tool_name, args: None)
    monkeypatch.setattr(hp, "_ROUTING", {})
    return w


def test_an_owner_message_on_telegram_gets_the_filing_frame(as_winston):
    out = hp.pre_llm_call(session_id="s1", turn_id="t1", platform="telegram",
                          user_message="we need an incident note")
    ctx = out["context"] if isinstance(out, dict) else out
    assert "datacore_delegate" in ctx and "yourself" in ctx


def test_no_frame_off_telegram(as_winston):
    assert not hp.pre_llm_call(session_id="s1", turn_id="t1", platform="cron", user_message="x")


def test_no_frame_for_another_principal(as_tris):
    assert not hp.pre_llm_call(session_id="s1", turn_id="t1", platform="telegram", user_message="x")


def _turn(n_calls, tool="skill_view", sid="s1", turn="t1"):
    hp.pre_llm_call(session_id=sid, turn_id=turn, platform="telegram", user_message="do x")
    return [hp.pre_tool_call(tool, {}, session_id=sid, turn_id=turn) for _ in range(n_calls)]


def test_the_fifth_lookup_without_filing_is_blocked_and_says_file_it(as_winston):
    res = _turn(5)
    assert res[:4] == [None] * 4
    assert res[4] and res[4]["action"] == "block" and "datacore_delegate" in res[4]["message"]


def test_datacore_tools_are_never_blocked(as_winston):
    _turn(6)
    # Filing (datacore_delegate) and status are never blocked, however long the turn ran.
    assert hp.pre_tool_call("datacore_delegate", {"space": "2-datacore", "title": "x"},
                            session_id="s1", turn_id="t1") is None
    assert hp.pre_tool_call("datacore_who_has_what", {}, session_id="s1", turn_id="t1") is None


def test_after_filing_nothing_is_blocked(as_winston):
    _turn(2)
    hp.pre_tool_call("datacore_delegate", {"title": "x"}, session_id="s1", turn_id="t1")
    assert all(r is None for r in [hp.pre_tool_call("skill_view", {}, session_id="s1", turn_id="t1")
                                   for _ in range(6)])


def test_a_status_question_answered_with_who_has_what_is_not_blocked(as_winston):
    _turn(1)
    hp.pre_tool_call("datacore_who_has_what", {}, session_id="s1", turn_id="t1")
    assert all(hp.pre_tool_call("session_search", {}, session_id="s1", turn_id="t1") is None
               for _ in range(6))


def test_a_new_turn_resets_the_count(as_winston):
    _turn(4)
    assert all(r is None for r in _turn(4, turn="t2"))


def test_cron_turns_are_never_counted(as_winston):
    hp.pre_llm_call(session_id="c1", turn_id="t1", platform="cron", user_message="x")
    assert all(hp.pre_tool_call("skill_view", {}, session_id="c1", turn_id="t1") is None for _ in range(8))


def test_an_idle_guard_says_why_in_the_log(as_winston, caplog):
    """2026-11-07: the guard stayed silent on a live turn; the log must show which id did not match."""
    hp.pre_llm_call(session_id="s1", turn_id="t1", platform="telegram", user_message="x")
    with caplog.at_level("INFO"):
        hp.pre_tool_call("skill_view", {}, session_id="s2", turn_id="t9")
    assert "stall guard idle for skill_view" in caplog.text and "s2" in caplog.text


# ── 2026-11-07: what Hermes loads is what was deployed ───────────────────────

def _registered(monkeypatch):
    hooks, tools = [], []
    ctx = type("Ctx", (), {"register_hook": lambda s, n, cb: hooks.append(n),
                           "register_tool": lambda s, **kw: tools.append(kw["name"])})()
    monkeypatch.setattr(hp, "install_press_forwarder", lambda: False)
    hp.register(ctx)
    return hooks, tools


def test_the_manifest_declares_every_hook_and_tool_register_adds(monkeypatch):
    """pre_llm_call was registered but missing from plugin.yaml, so the manifest misdescribed the plugin."""
    import yaml
    m = yaml.safe_load((Path(hp.__file__).parent / "plugin.yaml").read_text())
    hooks, tools = _registered(monkeypatch)
    assert sorted(m["hooks"]) == sorted(m["provides_hooks"]) == sorted(hooks)
    assert sorted(m["provides_tools"]) == sorted(tools)


def test_the_load_check_fails_on_a_second_copy_and_a_missing_hook(tmp_path):
    """A backup folder inside ~/.hermes/plugins/ loaded instead of the deployed copy (2026-11-07)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("vl", Path(hp.__file__).parent / "verify_loaded.py")
    vl = importlib.util.module_from_spec(spec); spec.loader.exec_module(vl)
    plugins = tmp_path / "plugins"
    for d in ("datacore", "datacore.bak"):
        (plugins / d).mkdir(parents=True)
        (plugins / d / "plugin.yaml").write_text("name: datacore\n")
    good = str(plugins / "datacore" / "__init__.py")
    want = ["pre_tool_call", "pre_llm_call", "on_session_start"]
    problems = vl.problems(plugins, good, {h: 1 for h in want}, want)
    assert any("datacore.bak" in p for p in problems)
    (plugins / "datacore.bak" / "plugin.yaml").unlink()
    assert vl.problems(plugins, good, {h: 1 for h in want}, want) == []
    assert any("pre_llm_call" in p for p in vl.problems(plugins, good, {"pre_tool_call": 1}, want))
    assert any("loaded from" in p for p in vl.problems(plugins, str(tmp_path / "x.py"), {h: 1 for h in want}, want))


# ── 2026-11-07 dry runs: Winston's filing shapes ─────────────────────────────

@pytest.fixture()
def filing(as_tris, tmp_path, monkeypatch):
    space = _switched(tmp_path / "2-datacore")
    (space / "org").mkdir()
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    written = _Filed(space)
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"tris", "data", "miles"},
    })
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)  # no real converge in tests
    monkeypatch.setattr(hp, "_owner", lambda: "gregor")  # the registry's owner (INS-3: the code names nobody)
    return written


GOOD = {"title": "Incident note: agents' server disk outage", "assignee": "miles",
        "asked_by": "gregor", "route": "do",
        "done_when": "note at 1-tracks/ops/2026-11-07-disk-outage.md",
        "check": "f=1-tracks/ops/2026-11-07-disk-outage.md; test -s $f && [ $(grep -c '^## ' $f) -ge 3 ] "
                 "&& grep -qiE '[0-9]+ *(min|hour)' $f"}


def test_fields_given_at_the_top_level_are_filed_as_the_payload(filing):
    """Dry run 1: every field beside `type` and `space`, no `payload` -> 'payload must be a non-empty object'."""
    out = hp.ledger_append_handler(space="2-datacore", type="item.create", **GOOD)
    assert out.startswith("appended item.create"), out
    assert filing[0][1]["assignee"] == "miles" and filing[0][1]["check"].startswith("f=")


def test_type_and_space_inside_the_payload_are_lifted_out(filing):
    """Dry runs 1 and 2: the retry nested type and space inside payload."""
    out = hp.ledger_append_handler(payload={"type": "item.create", "space": "2-datacore", **GOOD})
    assert out.startswith("appended item.create"), out
    etype, p = filing[0]
    assert etype == "item.create" and "type" not in p and "space" not in p


def test_a_filing_without_an_id_gets_one_and_the_reply_names_it(filing):
    """An item.create without id is skipped by the fold: filed, and nobody would ever see it."""
    out = hp.ledger_append_handler(space="2-datacore", type="item.create", payload=dict(GOOD))
    p = filing[0][1]
    assert p["id"].startswith("incident-note-agents-server-disk-outage-") and p["id"] in out


def test_a_given_id_is_kept(filing):
    hp.ledger_append_handler(space="2-datacore", type="item.create", payload={**GOOD, "id": "mine-1"})
    assert filing[0][1]["id"] == "mine-1"


def test_a_nested_item_create_in_an_owner_turn_is_sent_to_the_delegate_tool(as_winston):
    _turn(2)
    r = hp.pre_tool_call("datacore_ledger_append", {"payload": {"type": "item.create", "title": "x"}},
                         session_id="s1", turn_id="t1")
    assert r and r["action"] == "block" and "datacore_delegate" in r["message"]


# 2026-11-08 dry runs: Winston spun through 11 refusals and finally filed an item
# whose real fields sat inside {"events": [...]}: no title or assignee at the top,
# so no dispatcher would ever pick it up.

def test_a_single_event_wrapped_in_an_events_list_is_unwrapped(filing):
    out = hp.ledger_append_handler(payload={"events": [{"type": "item.create", "space": "2-datacore",
                                                         "payload": dict(GOOD)}]})
    assert out.startswith("appended item.create"), out
    assert filing[0][1]["assignee"] == "miles" and "events" not in filing[0][1]


def test_an_events_list_inside_an_item_create_payload_is_unwrapped(filing):
    out = hp.ledger_append_handler(space="2-datacore", type="item.create", payload={"events": [dict(GOOD)]})
    assert out.startswith("appended item.create"), out
    assert filing[0][1]["title"] == GOOD["title"]


def test_several_events_in_one_call_are_refused_with_how_to_file(filing):
    out = hp.ledger_append_handler(space="2-datacore", type="item.create",
                                   payload={"events": [dict(GOOD), dict(GOOD)]})
    assert out.startswith("Refused") and "one" in out and not filing


def test_a_missing_type_on_a_task_shaped_payload_means_item_create(filing):
    out = hp.ledger_append_handler(space="2-datacore", payload=dict(GOOD))
    assert out.startswith("appended item.create"), out


def test_a_space_written_as_a_path_is_refused_with_the_form_to_use(filing):
    for given in ("2-datacore/", "./2-datacore", "2-datacore/1-tracks/ops"):
        out = hp.ledger_append_handler(space=given, type="item.create", payload=dict(GOOD))
        assert out.startswith("Refused") and '"space": "2-datacore"' in out, (given, out)
    assert not filing


def test_a_missing_space_is_taken_from_done_when_when_it_names_one(filing):
    out = hp.ledger_append_handler(type="item.create",
                                   payload={**GOOD, "done_when": "note at 2-datacore/1-tracks/ops/x.md"})
    assert out.startswith("appended item.create to 2-datacore"), out


def test_a_missing_space_with_no_hint_is_refused_with_an_example(filing):
    out = hp.ledger_append_handler(type="item.create", payload=dict(GOOD))
    assert out.startswith("Refused") and "2-datacore" in out and not filing


def test_an_item_create_without_title_or_assignee_is_refused(filing):
    for missing in ("title", "assignee"):
        p = {k: v for k, v in GOOD.items() if k != missing}
        out = hp.ledger_append_handler(space="2-datacore", type="item.create", payload=p)
        assert out.startswith("Refused") and missing in out, (missing, out)
    assert not filing


def test_a_filed_request_is_published_at_once_and_a_refused_one_is_not(filing, monkeypatch):
    """2026-11-08: Winston's filing waited for his next scheduled converge to leave the pod."""
    sent = []
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: sent.append(Path(space_dir).name))
    hp.ledger_append_handler(space="2-datacore", type="item.create", payload={**GOOD, "check": "true"})
    assert sent == []
    hp.ledger_append_handler(space="2-datacore", type="item.create", payload=dict(GOOD))
    assert sent == ["2-datacore"]


# 2026-11-08 late dry run: ten calls in a row refused "'' is not a declared event
# type" and nothing was filed; the model repeated the same shape every time.

def test_a_delegation_shaped_payload_without_a_type_is_an_item_create(filing):
    for extra in ({}, {"route": "do"}):
        p = {k: v for k, v in GOOD.items() if k != "title"} | {"title": "T"} | extra
        out = hp.ledger_append_handler(payload={**p, "space": "2-datacore"})
        assert out.startswith("appended item.create"), out


def test_the_type_under_another_common_name_is_used(filing):
    for key in ("event_type", "event", "kind"):
        out = hp.ledger_append_handler(space="2-datacore", payload={**GOOD, key: "item.create"})
        assert out.startswith("appended item.create"), (key, out)
        assert key not in filing[-1][1]


def test_a_typeless_payload_without_a_title_says_the_title_is_missing(filing):
    p = {k: v for k, v in GOOD.items() if k != "title"}
    out = hp.ledger_append_handler(space="2-datacore", payload=p)
    assert out.startswith("Refused") and "has no title" in out and not filing


def test_the_frame_says_earlier_sessions_do_not_mean_filing_fails_now():
    assert "earlier session" in hp._ROUTING_FRAME.lower()


# 2026-11-09 dry run: five calls arrived as {} -- Hermes replaces tool-call JSON
# that does not parse (a backslash such as \d or \s, or a raw newline, inside
# check) with "{}" -- and each got "'' is not a declared event type", so the
# model resent the same broken call.

def test_an_empty_call_says_its_json_did_not_parse_and_how_to_fix_it(filing):
    out = hp.ledger_append_handler()
    assert out.startswith("Refused") and "did not parse" in out and "backslash" in out
    assert "[0-9]" in out and not filing


def test_the_schema_asks_for_a_one_line_check_without_backslashes():
    desc = hp.LEDGER_APPEND_SCHEMA["function"]["parameters"]["properties"]["payload"]["description"]
    assert "backslash" in desc and "one line" in desc


# 2026-11-09 dry runs: in two of five runs every filing call (13 and 16 of them)
# arrived as {}, though the model's reasoning held a correct call. A check full
# of double quotes nested inside a payload object is the hardest JSON a model
# writes; one unescaped quote and Hermes drops the whole call. One flat tool,
# every field a plain string, is the filing path.

def test_the_delegate_tool_is_flat_strings_only():
    props = hp.DELEGATE_SCHEMA["function"]["parameters"]["properties"]
    assert set(hp.DELEGATE_SCHEMA["function"]["parameters"]["required"]) == {
        "space", "title", "assignee", "done_when", "check"}
    assert all(p["type"] == "string" for p in props.values())
    assert "single quote" in props["check"]["description"]


def test_delegate_files_an_item_create_for_the_owner(filing):
    out = hp.delegate_handler(space="2-datacore", title=GOOD["title"], assignee="miles",
                              done_when=GOOD["done_when"], check=GOOD["check"])
    assert out.startswith("appended item.create"), out
    etype, p = filing[0]
    assert etype == "item.create" and p["asked_by"] == "gregor" and p["route"] == "do"
    assert p["assignee"] == "miles" and p["check"] == GOOD["check"]


def test_delegate_goes_through_every_filing_check(filing):
    out = hp.delegate_handler(space="2-datacore", title="x", assignee="miles", done_when="d", check="true")
    assert out.startswith("Refused") and not filing


def test_an_empty_delegate_call_says_why(filing):
    out = hp.delegate_handler()
    assert out.startswith("Refused") and "did not parse" in out and not filing


def test_a_delegate_call_counts_as_filed_for_the_stall_guard(as_winston):
    _turn(2)
    hp.pre_tool_call("datacore_delegate", {"title": "x"}, session_id="s1", turn_id="t1")
    assert all(hp.pre_tool_call("skill_view", {}, session_id="s1", turn_id="t1") is None for _ in range(6))


def test_the_frame_and_the_stop_name_the_delegate_tool():
    assert "datacore_delegate" in hp._ROUTING_FRAME


def test_the_weak_check_example_has_no_double_quote():
    assert '"' not in delegation.EXAMPLE


# ── INS-3: who the requests go to is the install's registry, not the code ────

DESK = ("version: 1\nprincipals:\n"
        "  boss: {kind: human, display: Boss, decision: final}\n"
        "  aide: {kind: agent, display: Aide, role: chief of staff}\n"
        "  fixer: {kind: agent, display: Fixer}\n"
        "  scout: {kind: agent, display: Scout}\n"
        "delegation_desk:\n"
        "  assignees: {fixer: 'code, ops', scout: research}\n"
        "  example_space: 3-home\n")


@pytest.fixture()
def desk(tmp_path, monkeypatch):
    import importlib
    actor_identity = importlib.import_module("actor_identity")
    p = tmp_path / "principals.yaml"
    p.write_text(DESK)
    monkeypatch.setattr(actor_identity, "PRINCIPALS", p)
    return p


def test_the_frame_and_the_schemas_name_the_registrys_assignees(desk):
    d = hp._desk()
    assert d["owner"] == "boss" and d["space"] == "3-home"
    frame = hp.routing_frame(d)
    assert frame.startswith("[Aide charter]") and "assignee fixer or scout" in frame
    assert "assignee fixer or scout" in hp.stall_text(d)
    deleg = hp.delegate_schema(d)["function"]
    assert "fixer (code, ops) or scout (research)" in deleg["description"]
    assert deleg["parameters"]["properties"]["assignee"]["description"] == "fixer or scout."
    assert "e.g. 3-home" in deleg["parameters"]["properties"]["space"]["description"]
    pay = hp.ledger_append_schema(d)["function"]["parameters"]["properties"]["payload"]["description"]
    assert "assignee (fixer or scout)" in pay and '"asked_by": "boss"' in pay and '"assignee": "fixer"' in pay


def test_the_routing_frame_is_on_for_whoever_is_chief_of_staff(monkeypatch):
    aide = {**TRIS, "actor": "aide", "principal": "aide", "display": "Aide", "role": "chief of staff"}
    monkeypatch.setattr(hp, "_IDENTITY", aide)
    monkeypatch.setattr(hp, "_ROUTING", {})
    out = hp.pre_llm_call(session_id="s9", turn_id="t1", platform="telegram")
    assert out and "datacore_delegate" in out["context"]
    monkeypatch.setattr(hp, "_IDENTITY", dict(TRIS))
    assert hp.pre_llm_call(session_id="s9", turn_id="t2", platform="telegram") is None


def test_without_a_registry_nothing_of_ours_is_named(tmp_path, monkeypatch):
    import importlib
    actor_identity = importlib.import_module("actor_identity")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", tmp_path / "missing.yaml")
    d = hp._desk()
    text = hp.routing_frame(d) + hp.stall_text(d) + hp._example(d) + json.dumps(hp.delegate_schema(d))
    assert d["assignees"] == {} and "charter" in text


# 2026-11-09: with datacore_delegate available, Winston still loaded his skill and
# filed with datacore_ledger_append; one run sent 15 empty calls. In an owner turn
# a request (or an empty call) to the old tool is sent to the flat one.

def test_an_empty_ledger_call_in_an_owner_turn_is_sent_to_the_delegate_tool(as_winston):
    _turn(1)
    r = hp.pre_tool_call("datacore_ledger_append", {}, session_id="s1", turn_id="t1")
    assert r and r["action"] == "block" and "datacore_delegate" in r["message"]


def test_other_ledger_events_in_an_owner_turn_still_go_through(as_winston):
    _turn(1)
    assert hp.pre_tool_call("datacore_ledger_append", {"type": "item.update", "space": "2-datacore",
                                                        "payload": {"id": "x"}},
                            session_id="s1", turn_id="t1") is None


def test_outside_an_owner_turn_the_ledger_tool_is_not_redirected(as_winston):
    assert hp.pre_tool_call("datacore_ledger_append", {"type": "item.create", "payload": {"title": "x"}},
                            session_id="cron-1", turn_id="t9") is None


# 2026-11-28: Winston's datacore_delegate and datacore_ledger_append calls
# arrived with every field empty ("the MCP bridge drops parameters"). The
# adapter accepted the arguments only as a ready-made dict; a JSON string or
# keyword arguments were silently replaced with nothing.
@pytest.mark.parametrize("call", [
    lambda c: c({"space": "s", "title": "t"}),
    lambda c: c('{"space": "s", "title": "t"}'),
    lambda c: c(space="s", title="t"),
    lambda c: c(args={"space": "s", "title": "t"}, task_id="x"),
])
def test_from_hermes_keeps_the_arguments_however_they_arrive(call):
    seen = {}
    def handler(space="", title="", **_kw):
        seen.update(space=space, title=title)
        return "ok"
    assert call(hp._from_hermes(handler)) == "ok"
    assert seen == {"space": "s", "title": "t"}


def test_from_hermes_does_not_pass_runtime_context_as_arguments():
    seen = {}
    def handler(**kw):
        seen.update(kw)
        return "ok"
    hp._from_hermes(handler)({"space": "s"}, task_id="t-1", session_id="x")
    assert seen == {"space": "s"}


# ── fat-loss step 11 (13 December 2026): a space switched to delegation.py ──

def _delegation(space):
    """A space switched to delegation.py: its own marker beside the task ledger's."""
    _switched(space)
    (space / ".datacore" / "delegation-phase").write_text("delegation\n")
    (space / "org").mkdir(exist_ok=True)
    return space


def test_in_a_switched_space_filing_goes_through_the_delegation_door(as_tris, tmp_path, monkeypatch):
    """Human-only work is refused at the door (owner, 6 December, decided 3); the old checks never refused it."""
    space = _delegation(tmp_path / "2-plur")
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)
    import delegation
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"gregor"}})
    filed = _Filed(space)
    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={"id": "c1", "title": "Draft the cap table update", "assignee": "tris"})
    assert out.startswith("Refused:") and "cap table" in out and not filed, out
    ok = hp.ledger_append_handler(space="2-plur", type="item.create",
                                  payload={"id": "c2", "title": "Summarise the week", "assignee": "tris"})
    assert ok.startswith("appended item.create") and len(filed) == 1, ok


def test_who_has_what_reads_a_switched_space_with_the_new_code(as_tris, tmp_path, monkeypatch):
    import taskledger
    space = _delegation(tmp_path / "2-plur")
    taskledger.Ledger(space, "winston@box").add("Summarise the week", assignee="tris", state="NEXT")
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    import delegation
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "_roster_is_person", lambda a: a == "gregor")
    out = hp.who_has_what_handler()
    assert out.startswith("tris: 1 open") and "Summarise the week" in out, out


def test_in_a_switched_space_the_model_never_chooses_the_task_id(as_tris, tmp_path, monkeypatch):
    """Review, 13 December: an id like ["c1"] made the space unreadable for every reader, the runner included,
    and an id that already exists was filed and then ignored."""
    space = _delegation(tmp_path / "2-plur")
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)
    import delegation
    import taskledger
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"gregor"}})
    for _ in range(2):
        out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                       payload={"id": ["c1"], "title": "Summarise the week", "assignee": "tris"})
        assert out.startswith("appended item.create"), out
    assert len(taskledger.state_of(space)[0]) == 2


def test_non_string_id_is_replaced_even_without_delegation_marker(as_tris, tmp_path, monkeypatch):
    """Non-string id must never reach taskledger.Ledger.append even in a space without delegation-phase."""
    space = _switched(tmp_path / "2-plur")
    (space / "org").mkdir(exist_ok=True)
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)
    import delegation
    import taskledger
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"gregor"}})
    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={"id": ["c1"], "title": "Summarise the week", "assignee": "tris"})
    assert out.startswith("appended item.create"), out
    tasks, _ = taskledger.state_of(space)
    assert len(tasks) == 1 and all(isinstance(tid, str) and tid != "['c1']" for tid in tasks)


def test_runner_only_payload_hits_filing_problem_without_delegation_marker(as_tris, tmp_path, monkeypatch):
    """A runner-only delegation must still pass through delegation.filing_problem (including human-only gate)."""
    space = _switched(tmp_path / "2-plur")
    (space / "org").mkdir(exist_ok=True)
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)
    import delegation
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "filing_defaults", lambda: {
        "listens": lambda who: None, "repo_of": lambda s: None, "people": {"gregor"}})
    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={"title": "Update cap table", "runner": "nightshift"})
    import taskledger
    assert out.startswith("Refused: nothing was filed") and "no assignee" in out, out
    assert not taskledger.state_of(space)[0]


def test_ledger_append_fails_closed_when_delegation_check_raises(as_tris, tmp_path, monkeypatch):
    """Unexpected failure inside delegation check must return Refused:, never an unhandled exception."""
    space = _delegation(tmp_path / "2-plur")
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    monkeypatch.setattr(hp, "_publish_soon", lambda space_dir: None)
    import delegation
    monkeypatch.setattr(delegation, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(delegation, "filing_problem", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    out = hp.ledger_append_handler(space="2-plur", type="item.create",
                                   payload={"title": "Summarise the week", "assignee": "tris"})
    assert out.startswith("Refused:") and "RuntimeError" in out, out


def test_every_core_file_the_plugin_requires_ships_in_this_core():
    """14 December 2026: the plugin required ledger/__init__.py, deleted with the old ledger the day before, so on
    every machine whose core was updated identity() failed and every Hermes tool call was refused."""
    lib = Path(hp.__file__).resolve().parent.parent
    missing = [name for name in hp._CORE_FILES if not (lib / name).is_file()]
    assert missing == [], f"the plugin requires core files this core does not ship: {missing}"


def test_a_core_missing_a_required_file_still_refuses(tmp_path, monkeypatch):
    partial = tmp_path / "lib"
    partial.mkdir()
    for name in hp._CORE_FILES[1:]:  # everything but one
        (partial / name).write_text("")
    monkeypatch.setenv("DATACORE_LIB", str(partial))
    assert hp._lib() is False


def test_this_core_resolves_the_identity_and_an_unreadable_registry_still_refuses(tmp_path, monkeypatch):
    import actor_identity
    lib = Path(hp.__file__).resolve().parent.parent
    monkeypatch.setenv("DATACORE_LIB", str(lib))
    monkeypatch.setenv("DATACORE_ACTOR", "tris")
    good = tmp_path / "principals.yaml"
    good.write_text("version: 1\nprincipals:\n  tris: {kind: agent, writes_as: [tris]}\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", good)
    assert hp.identity(refresh=True)["ok"] is True
    bad = tmp_path / "bad.yaml"
    bad.write_text("principals: [not, a, mapping]\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", bad)
    assert hp.identity(refresh=True)["ok"] is False
    hp.identity(refresh=True)
