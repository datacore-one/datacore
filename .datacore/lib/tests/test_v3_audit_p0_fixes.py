"""Regression tests for P0/P1 findings from the v3.0.0 cross-model audits."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

LIB = Path(__file__).resolve().parents[1]
REPO = LIB.parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import jobcheck  # noqa: E402
import result_publish  # noqa: E402
import taskledger as L  # noqa: E402
import taskrun  # noqa: E402
from algos.org_tree_merge import merge_org_trees  # noqa: E402
from algos.resilience import TokenBucket  # noqa: E402
from policy import policy_engine as pe  # noqa: E402
from policy.shell_ast import extract_commands, extract_network_targets  # noqa: E402
from result_publish import Lease  # noqa: E402


# --- P0 #2: org_tree_merge parent moves ------------------------------------------------


def test_org_tree_merge_preserves_one_sided_parent_move_and_body_edit() -> None:
    base = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\nbase body\n"
        "* Next\n:PROPERTIES:\n:ID: p2\n:END:\n"
    )
    ours = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "* Next\n:PROPERTIES:\n:ID: p2\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\nbase body\n"
    )
    theirs = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\nbase body\nadded line\n"
        "* Next\n:PROPERTIES:\n:ID: p2\n:END:\n"
    )
    merged, conflicts = merge_org_trees(base, ours, theirs)
    assert conflicts == []
    assert merged.index("* Next") < merged.index("** TODO Task A")
    assert "added line" in merged


def test_org_tree_merge_reports_conflicting_parent_moves() -> None:
    base = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\n"
        "* Project X\n:PROPERTIES:\n:ID: p2\n:END:\n"
        "* Project Y\n:PROPERTIES:\n:ID: p3\n:END:\n"
    )
    ours = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "* Project X\n:PROPERTIES:\n:ID: p2\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\n"
        "* Project Y\n:PROPERTIES:\n:ID: p3\n:END:\n"
    )
    theirs = (
        "* Inbox\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "* Project X\n:PROPERTIES:\n:ID: p2\n:END:\n"
        "* Project Y\n:PROPERTIES:\n:ID: p3\n:END:\n"
        "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\n"
    )
    merged, conflicts = merge_org_trees(base, ours, theirs)
    assert any(c.node_id == "t1" and c.field == "parent" for c in conflicts)
    assert merged.index("* Project X") < merged.index("** TODO Task A") < merged.index("* Project Y")


def test_org_tree_merge_reports_mutual_parent_cycle_and_deleted_parent() -> None:
    base_cyc = "* A\n:PROPERTIES:\n:ID: a\n:END:\n* B\n:PROPERTIES:\n:ID: b\n:END:\n"
    ours_cyc = "* B\n:PROPERTIES:\n:ID: b\n:END:\n** A\n:PROPERTIES:\n:ID: a\n:END:\n"
    theirs_cyc = "* A\n:PROPERTIES:\n:ID: a\n:END:\n** B\n:PROPERTIES:\n:ID: b\n:END:\n"
    _, cyc_conflicts = merge_org_trees(base_cyc, ours_cyc, theirs_cyc)
    assert any(c.field == "parent" for c in cyc_conflicts)

    base_del = (
        "* P1\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "** T1\n:PROPERTIES:\n:ID: t1\n:END:\n"
        "* P2\n:PROPERTIES:\n:ID: p2\n:END:\n"
    )
    ours_del = (
        "* P1\n:PROPERTIES:\n:ID: p1\n:END:\n"
        "* P2\n:PROPERTIES:\n:ID: p2\n:END:\n"
        "** T1\n:PROPERTIES:\n:ID: t1\n:END:\n"
    )
    theirs_del = "* P1\n:PROPERTIES:\n:ID: p1\n:END:\n** T1\n:PROPERTIES:\n:ID: t1\n:END:\n"
    _, del_conflicts = merge_org_trees(base_del, ours_del, theirs_del)
    assert any(c.node_id == "t1" and c.field == "parent" for c in del_conflicts)


def test_org_tree_merge_exhaustive_3node_one_sided_hierarchy_preserved() -> None:
    """Every 3-node one-sided hierarchy restructure + concurrent peer body edit preserves exact parent map."""
    import itertools
    from algos.org_tree_merge import _parent_map, parse_org_nodes

    def render(seq: list[tuple[str, int]], bodies: dict[str, str] | None = None) -> str:
        lines = []
        for nid, lvl in seq:
            b = (bodies or {}).get(nid, "")
            body_line = f"{b}\n" if b else ""
            lines.append(f"{'*' * lvl} {nid}\n:PROPERTIES:\n:ID: {nid}\n:END:\n{body_line}")
        return "".join(lines)

    # All valid 3-node shapes (levels in 1..3 where first node is level 1 and each step increases by at most 1).
    shapes: list[list[tuple[str, int]]] = []
    for perm in itertools.permutations(("a", "b", "c")):
        for l2 in (1, 2):
            for l3 in range(1, l2 + 2):
                shapes.append([(perm[0], 1), (perm[1], l2), (perm[2], l3)])

    # Check exact Codex counterexample first.
    base = render([("a", 1), ("b", 2), ("c", 2)])
    ours = render([("a", 1), ("c", 2), ("b", 1)])
    theirs = render([("a", 1), ("b", 2), ("c", 2)], bodies={"c": "peer edit"})
    merged, conflicts = merge_org_trees(base, ours, theirs)
    assert conflicts == []
    assert _parent_map(parse_org_nodes(merged)) == {"a": None, "c": "a", "b": None}
    assert "peer edit" in merged

    # Exhaustive 900-case check: every (base_shape, ours_shape) with concurrent peer body edit on c.
    mismatches = 0
    for b_seq in shapes:
        b_doc = render(b_seq)
        t_doc = render(b_seq, bodies={"c": "peer body"})
        for o_seq in shapes:
            o_doc = render(o_seq)
            m_doc, conf = merge_org_trees(b_doc, o_doc, t_doc)
            if conf or _parent_map(parse_org_nodes(m_doc)) != _parent_map(parse_org_nodes(o_doc)):
                mismatches += 1
    assert mismatches == 0


def test_org_tree_merge_exhaustive_6300_parent_demote_and_peer_add_child() -> None:
    """Every 3-node base × 3-node ours restructure × valid 4th-node insertion in theirs preserves exact parent map."""
    import itertools
    from algos.org_tree_merge import _parent_map, parse_org_nodes

    def render(seq: list[tuple[str, int]]) -> str:
        return "".join(f"{'*' * lvl} {nid}\n:PROPERTIES:\n:ID: {nid}\n:END:\n" for nid, lvl in seq)

    shapes: list[list[tuple[str, int]]] = []
    for perm in itertools.permutations(("a", "b", "c")):
        for l2 in (1, 2):
            for l3 in range(1, l2 + 2):
                shapes.append([(perm[0], 1), (perm[1], l2), (perm[2], l3)])

    # Exact 2-node and 3-node Round-2 counterexamples first.
    m2, c2 = merge_org_trees(
        render([("a", 1), ("b", 1)]),
        render([("a", 1), ("b", 2)]),
        render([("a", 1), ("b", 1), ("d", 2)]),
    )
    assert c2 == []
    assert _parent_map(parse_org_nodes(m2)) == {"a": None, "b": "a", "d": "b"}

    m3, c3 = merge_org_trees(
        render([("a", 1), ("b", 1), ("c", 1)]),
        render([("a", 1), ("b", 1), ("c", 2)]),
        render([("a", 1), ("b", 1), ("c", 1), ("d", 2)]),
    )
    assert c3 == []
    assert _parent_map(parse_org_nodes(m3)) == {"a": None, "b": None, "c": "b", "d": "c"}

    # Exhaustive 7,560-case check (30 bases × 30 ours × every valid 4th-node insertion in theirs).
    total = 0
    mismatches = 0
    for b_seq in shapes:
        b_doc = render(b_seq)
        b_par = _parent_map(parse_org_nodes(b_doc))
        t_variants: list[tuple[str, dict[str, str | None]]] = []
        for idx in range(len(b_seq) + 1):
            max_lvl = 1 if idx == 0 else b_seq[idx - 1][1] + 1
            for lvl in range(1, max_lvl + 1):
                t_seq = b_seq[:idx] + [("d", lvl)] + b_seq[idx:]
                t_doc = render(t_seq)
                t_variants.append((t_doc, _parent_map(parse_org_nodes(t_doc))))
        for o_seq in shapes:
            o_doc = render(o_seq)
            o_par = _parent_map(parse_org_nodes(o_doc))
            for t_doc, t_par in t_variants:
                total += 1
                expected: dict[str, str | None] = {"d": t_par["d"]}
                conflict_expected = False
                for nid in ("a", "b", "c"):
                    oc = o_par[nid] != b_par[nid]
                    tc = t_par[nid] != b_par[nid]
                    if oc and tc and o_par[nid] != t_par[nid]:
                        conflict_expected = True
                    expected[nid] = o_par[nid] if oc else (t_par[nid] if tc else b_par[nid])
                m_doc, conf = merge_org_trees(b_doc, o_doc, t_doc)
                if not conf and not conflict_expected and _parent_map(parse_org_nodes(m_doc)) != expected:
                    mismatches += 1
    assert total == 7560
    assert mismatches == 0


# --- P0 #4: jobcheck fail-closed on missing or explicit manifest -----------------------


def test_jobcheck_fails_closed_on_missing_manifest(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "does-not-exist.yaml"
    rc_run = jobcheck.main(["run", "--machine", "box", "--manifest", str(missing), "--dry"])
    out_run = capsys.readouterr().out
    assert rc_run == 1
    assert "missing" in out_run.lower()

    rc_check = jobcheck.main(["check", "--machine", "box", "--manifest", str(missing), "--job", "demo", "--contract", "daily"])
    cap_check = capsys.readouterr()
    assert rc_check == 1
    assert "missing" in (cap_check.out + cap_check.err).lower()


def test_jobcheck_loads_explicit_non_default_manifest(tmp_path: Path) -> None:
    custom = tmp_path / "custom-jobs.yaml"
    custom.write_text(
        "jobs:\n  - name: demo\n    machine: box\n    schedule: hourly\n"
        "    artifacts:\n      - path: /tmp/demo.log\n        check: exists\n        max_age_hours: 24\n",
        encoding="utf-8",
    )
    jobs, ignored = jobcheck.load_list(custom)
    assert ignored == []
    assert [j["name"] for j in jobs] == ["demo"]


def test_jobcheck_manifest_local_standalone_and_missing(tmp_path: Path) -> None:
    local = tmp_path / "manifest.local.yaml"
    local.write_text(
        "jobs:\n  - name: local-only\n    machine: box\n    schedule: hourly\n"
        "    artifacts:\n      - path: /tmp/local.log\n        check: exists\n        max_age_hours: 24\n",
        encoding="utf-8",
    )
    jobs, ignored = jobcheck.load_list(local)
    assert ignored == []
    assert [j["name"] for j in jobs] == ["local-only"]

    dir2 = tmp_path / "missing-local"
    dir2.mkdir()
    (dir2 / "manifest.yaml").write_text(
        "jobs:\n  - name: tracked\n    machine: box\n    schedule: hourly\n"
        "    artifacts:\n      - path: /tmp/t.log\n        check: exists\n        max_age_hours: 24\n",
        encoding="utf-8",
    )
    jobs2, ignored2 = jobcheck.load_list(dir2 / "manifest.local.yaml")
    assert jobs2 == []
    assert any("missing" in msg.lower() for msg in ignored2)


# --- P0 #5: SSH -o HostName= / -J ProxyJump host extraction ----------------------------


@pytest.mark.parametrize(
    "cmd,expected_host",
    [
        ("ssh -o HostName=restricted.example alias 'id'", "restricted.example"),
        ("ssh -oHostName=restricted.example alias 'id'", "restricted.example"),
        ("ssh -o 'HostName restricted.example' alias 'id'", "restricted.example"),
        ("ssh -J jump.example alias 'id'", "jump.example"),
        ("ssh -Jjump.example,hop2.example alias 'id'", "hop2.example"),
        ("ssh -o ProxyJump=jump.example,hop2.example alias 'id'", "hop2.example"),
        ("scp -o HostName=restricted.example file alias:/tmp/x", "restricted.example"),
        ("ssh -o ProxyCommand='nc restricted.example 22' alias id", "restricted.example"),
        ("ssh -qo HostName=restricted.example alias id", "restricted.example"),
        ("ssh -4oHostName=restricted.example alias id", "restricted.example"),
        ("ssh -4Jjump.example alias id", "jump.example"),
        ("ssh -o 'HostName=\"restricted.example\"' alias id", "restricted.example"),
        ("rsync -e 'ssh -o HostName=restricted.example' f alias:/tmp/", "restricted.example"),
    ],
)
def test_shell_ast_extracts_ssh_option_and_jump_hosts(cmd: str, expected_host: str) -> None:
    hosts = extract_network_targets(extract_commands(cmd))
    assert expected_host in hosts


def test_policy_engine_denies_ssh_hostname_override() -> None:
    rules = [
        pe.Rule(
            id="core.restricted_hosts",
            source="local.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Bash",),
            restricted_hosts=("restricted.example", "jump.example"),
            reason="Restricted host",
        ),
        pe.Rule(id="allow", source="core.yaml", layer="guardrail", effect="ALLOW", tools=("Bash",)),
    ]
    d1 = pe.evaluate(pe.Action(tool="Bash", command="ssh -o HostName=restricted.example safe-alias 'uptime'"), rules)
    d2 = pe.evaluate(pe.Action(tool="Bash", command="ssh -J jump.example safe-alias 'uptime'"), rules)
    assert d1.effect == "DENY" and d1.rule_id == "core.restricted_hosts"
    assert d2.effect == "DENY" and d2.rule_id == "core.restricted_hosts"


# --- P0 #3: Atomic commit_fenced + injectable LeaseAuthority in taskrun ----------------


class _RevokingExternalLeaseStore:
    """In-memory LeaseStore whose commit_fenced checks validity atomically under lock."""

    def __init__(self) -> None:
        self._leases: dict[str, Lease] = {}
        self._tok = 0
        self.last_ttl: float | None = None

    def acquire(self, task_id: str, holder: str, ttl: float, now: float | None = None) -> Lease | None:
        t = 1000.0 if now is None else now
        cur = self._leases.get(task_id)
        if cur is not None and cur.expires_at > t:
            return None
        self._tok += 1
        self.last_ttl = ttl
        rec = Lease(task_id=task_id, holder=holder, fencing_token=self._tok, expires_at=t + ttl)
        self._leases[task_id] = rec
        return rec

    def renew(self, task_id: str, holder: str, fencing_token: int, ttl: float, now: float | None = None) -> Lease | None:
        return None

    def validate(self, task_id: str, holder: str, fencing_token: int, now: float | None = None) -> bool:
        t = 1000.0 if now is None else now
        cur = self._leases.get(task_id)
        return cur is not None and cur.holder == holder and cur.fencing_token == fencing_token and cur.expires_at > t

    def release(self, task_id: str, holder: str, fencing_token: int) -> bool:
        cur = self._leases.get(task_id)
        if cur is not None and cur.holder == holder and cur.fencing_token == fencing_token:
            self._leases.pop(task_id, None)
            return True
        return False

    def commit_fenced(self, task_id: str, *, holder: str, fencing_token: int, commit, now: float | None = None) -> bool:
        if not self.validate(task_id, holder, fencing_token, now=now):
            return False
        commit()
        return True


class _NonAtomicStore:
    def acquire(self, task_id: str, holder: str, ttl: float, now: float | None = None):
        return Lease(task_id, holder, 1, 9999999999.0)

    def renew(self, task_id: str, holder: str, fencing_token: int, ttl: float, now: float | None = None):
        return None

    def validate(self, task_id: str, holder: str, fencing_token: int, now: float | None = None) -> bool:
        return True

    def release(self, task_id: str, holder: str, fencing_token: int) -> bool:
        return True


class _NoopCommitStore(_RevokingExternalLeaseStore):
    def commit_fenced(self, task_id: str, *, holder: str, fencing_token: int, commit, now: float | None = None) -> bool:
        return True  # lies without invoking commit()


def test_external_lease_store_requires_atomic_commit_fenced(tmp_path: Path) -> None:
    auth_bad = result_publish.LeaseAuthority(tmp_path, lease_store=_NonAtomicStore())
    with pytest.raises(result_publish.FencedPublishError) as ei:
        auth_bad.publish_text("t1", "out.txt", "hello", holder="w1", fencing_token=1)
    assert "commit_fenced" in ei.value.reason
    assert not (tmp_path / "out.txt").exists()

    noop_store = _NoopCommitStore()
    auth_noop = result_publish.LeaseAuthority(tmp_path, lease_store=noop_store)
    lease = auth_noop.acquire("t1", holder="w1", ttl=60.0)
    assert lease is not None
    with pytest.raises(result_publish.FencedPublishError) as ei2:
        auth_noop.publish_text("t1", "out2.txt", "hello", holder="w1", fencing_token=lease.fencing_token)
    assert "lease" in ei2.value.reason.lower()
    assert not (tmp_path / "out2.txt").exists()


def test_taskrun_one_uses_injected_lease_authority_and_sized_ttl(tmp_path: Path) -> None:
    led = L.Ledger(tmp_path, "owner@host")
    tid = led.add(
        "Demo task",
        state="NEXT",
        tags=["AI"],
        assignee="alice",
        check="true",
        body="Done when: true",
    )
    task = L.state_of(tmp_path)[0][tid]
    store = _RevokingExternalLeaseStore()
    auth = result_publish.LeaseAuthority(tmp_path, lease_store=store)

    res, stop = taskrun.one(
        tmp_path,
        task,
        "alice@host",
        "run-1",
        execute=lambda t, plan, to: ("finished", "ok output"),
        is_person=lambda a: a == "owner",
        timeout=90,
        guard=lambda sp: None,
        escaped=lambda sp, tok: [],
        before_claim=None,
        today="2026-12-19",
        overnight=True,
        online=False,
        lease_authority=auth,
    )
    assert stop is False
    assert res["outcome"] == "review"
    assert store.last_ttl == 180.0
    assert Path(res["result_path"]).read_text(encoding="utf-8") == "ok output"


# --- P1: TokenBucket rejects negative cost ---------------------------------------------


def test_token_bucket_rejects_negative_cost() -> None:
    tb = TokenBucket(capacity=5.0, refill_per_sec=1.0, tokens=5.0, updated_at=0.0)
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            tb.allow(bad, now=0.0)


# --- P0 #6: Public hygiene and denylist coverage ---------------------------------------


def test_public_hygiene_and_denylist_cover_new_public_repos() -> None:
    denylist = yaml.safe_load((REPO / ".datacore/config/public-repo-denylist.yaml").read_text(encoding="utf-8"))
    protected = set(denylist.get("protected_repos") or [])
    assert "datacore-one/datacore-chief-of-staff" in protected
    assert "datacore-one/datacore-roadmap" in protected
    personal_home = re.compile(r"/home/(?!user\b)[a-z0-9_-]+")
    for rel in (
        ".datacore/modules/dev/lib/k3s/README.md",
        ".datacore/modules/dev/lib/k3s/chart/fleet/values.yaml",
    ):
        target = REPO / rel
        if target.exists():
            assert not personal_home.search(target.read_text(encoding="utf-8")), rel


def test_resilience_gate_resets_breaker_cooldown_on_reopen(monkeypatch) -> None:
    import taskrun_guards as tg
    from algos.resilience import BreakerState

    now = [100.0]
    monkeypatch.setattr(tg.time, "monotonic", lambda: now[0])
    gate = tg.ResilienceGate()
    gate.breaker.state = BreakerState.OPEN
    gate.breaker.opened_at = 0.0
    gate.bucket.tokens = 0.0
    gate.bucket.updated_at = 100.0
    assert gate.admit({"failures": 0}) is False
    assert gate.breaker.state is BreakerState.OPEN
    assert gate.breaker.opened_at == 100.0

    gate.breaker.state = BreakerState.HALF_OPEN
    gate.breaker.opened_at = 0.0
    now[0] = 250.0
    gate.observe({"outcome": "skipped"}, stop=None)
    assert gate.breaker.state is BreakerState.OPEN
    assert gate.breaker.opened_at == 250.0


def test_taskledger_add_and_ensure_take_lock_before_key_check(tmp_path: Path) -> None:
    repo = tmp_path / "1-space"
    repo.mkdir()
    log = L.Ledger(repo, "alice@host")
    tid1, added1 = log.ensure("First task", key="k:unique")
    tid2, added2 = log.ensure("Duplicate task", key="k:unique")
    assert added1 is True and added2 is False and tid1 == tid2
    with pytest.raises(ValueError, match="k:unique"):
        log.add("Conflict task", key="k:unique")


def test_taskledger_write_fence_blocks_before_creating_ledger_dir(tmp_path: Path, monkeypatch) -> None:
    fenced = tmp_path / "fenced"
    repo = fenced / "5-test"
    repo.mkdir(parents=True)
    monkeypatch.setenv("DATACORE_LEDGER_WRITE_FENCE", str(fenced))
    led = L.Ledger(repo, "alice@host")
    with pytest.raises(PermissionError):
        led.add("Blocked write")
    assert not (repo / "ledger").exists()


def test_jobcheck_alert_log_enforces_cooldown_withheld_and_dry_output(tmp_path: Path, monkeypatch) -> None:
    class _FakeRoster:
        def __init__(self, people, agents):
            self._people, self._agents = people, agents
        def person_on(self, m):
            return self._people.get(m)
        def resident_agent(self, m):
            return None if self.person_on(m) else self._agents.get(m)
        def repairer(self, m):
            return next((a for a in self._agents.values() if a != self.resident_agent(m)), None)
        def owner(self):
            return "owner"
        def always_on(self, m):
            return True

    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    space = tmp_path / "space"
    space.mkdir()
    person_roster = _FakeRoster({"box": "owner"}, {})
    missing = tmp_path / "missing.log"
    jobs = [{"name": "demo-person", "machine": "box", "schedule": "0 * * * *",
             "artifacts": [{"path": str(missing), "check": "exists", "max_age_hours": 1}]}]

    # Dry run emits diagnostic FAILED lines without alert: and without mutating state.
    dry = jobcheck.run(jobs, "box", space, person_roster, now=1_000_000.0, dry=True, alert="log")
    assert any("job 'demo-person' FAILED:" in line for line in dry["lines"])
    assert not any(line.startswith("alert:") for line in dry["lines"])
    assert not (tmp_path / "state" / "job-alert-cooldown.json").exists()

    # Live --alert log emits alert WITHOUT consuming cooldown until delivery is acknowledged.
    first = jobcheck.run(jobs, "box", space, person_roster, now=1_000_000.0, alert="log")
    assert any(line.startswith("alert:") for line in first["lines"])
    assert len(first["pending_alerts"]) == 1
    retry_unacked = jobcheck.run(jobs, "box", space, person_roster, now=1_000_000.0 + 1800.0, alert="log")
    assert any(line.startswith("alert:") for line in retry_unacked["lines"])
    assert jobcheck.ack_alerts(first["pending_alerts"], now=1_000_000.0) == 1
    second = jobcheck.run(jobs, "box", space, person_roster, now=1_000_000.0 + 1800.0, alert="log")
    assert not any(line.startswith("alert:") for line in second["lines"])

    # Withheld WAITING repair past 24h retries until acked, then marks alerted_at once (MSG-13).
    agent_roster = _FakeRoster({}, {"box": "winston", "nightshift": "miles"})
    jobs_a = [{"name": "demo-agent", "machine": "box", "schedule": "0 * * * *",
               "artifacts": [{"path": str(missing), "check": "exists", "max_age_hours": 1}]}]
    led = L.Ledger(space, "jobcheck@box")
    tid = led.add("repair demo-agent", key="repair:demo-agent", state="WAITING", waiting_for="needs creds")
    assert tid
    r0 = jobcheck.run(jobs_a, "box", space, agent_roster, now=1_900_000.0, alert="log")
    assert any("not yet due" in line for line in r0["lines"])
    r1 = jobcheck.run(jobs_a, "box", space, agent_roster, now=2_000_000.0, alert="log")
    assert not any(line.startswith("alert:") for line in r1["lines"])
    r2 = jobcheck.run(jobs_a, "box", space, agent_roster, now=2_000_000.0 + 90_000.0, alert="log")
    assert any("alert: needs creds" in line for line in r2["lines"])
    assert len(r2["pending_alerts"]) == 1 and r2["pending_alerts"][0]["withheld"] is True
    r2_retry = jobcheck.run(jobs_a, "box", space, agent_roster, now=2_000_000.0 + 90_900.0, alert="log")
    assert any("alert: needs creds" in line for line in r2_retry["lines"])
    assert jobcheck.ack_alerts(r2["pending_alerts"], now=2_000_000.0 + 90_900.0) == 1
    r3 = jobcheck.run(jobs_a, "box", space, agent_roster, now=2_000_000.0 + 91_800.0, alert="log")
    assert not any(line.startswith("alert:") for line in r3["lines"])


def test_taskledger_enforces_principal_id_match_and_reappend_fence(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "space"
    repo.mkdir()
    led = L.Ledger(repo, "alice@host")
    with pytest.raises(ValueError, match="principal_id"):
        led.append("create", "t1", {"title": "x"}, extra={"principal_id": "bob"})
    ev = led.append("create", "t2", {"title": "ok"}, extra={"principal_id": "alice"})
    assert ev["principal_id"] == "alice"

    bad_line = L.dump({**ev, "principal_id": "mallory"}) + "\n"
    events, problems = L.parse(bad_line, "alice@host")
    assert events == [] and any("principal_id" in p for p in problems)

    fenced = tmp_path / "fenced"
    fenced_repo = fenced / "5-test"
    fenced_repo.mkdir(parents=True)
    monkeypatch.setenv("DATACORE_LEDGER_WRITE_FENCE", str(fenced))
    with pytest.raises(PermissionError):
        L.reappend(fenced_repo, "alice@host", "", "")
    assert not (fenced_repo / "ledger").exists()
