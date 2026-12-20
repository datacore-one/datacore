"""Tests-first specification for the Unified Guardrail & Policy Engine PoC."""
from __future__ import annotations

import ast
import io
import json
import sys
import time
from pathlib import Path

import pytest

POC = Path(__file__).resolve().parents[1] / "policy"
LIB_DIR = Path(__file__).resolve().parents[1]
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from policy import cli, loader, policy_engine as pe, shell_ast  # noqa: E402


def _sample_rules() -> list[pe.Rule]:
    return [
        pe.Rule(
            id="core.eval_guard",
            source="core.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Write", "Edit"),
            path_globs=("**/test_promise_*.py",),
            reason="Promise evals are immutable to agents",
        ),
        pe.Rule(
            id="core.restricted_hosts",
            source="local.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Bash",),
            restricted_hosts=("prod-vault.example.internal", "10.99.0.5"),
            reason="Host is off-limits to AI agents",
        ),
        pe.Rule(
            id="core.unattended_main_commit",
            source="core.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Bash",),
            require_env={"NIGHTSHIFT_RUN": "1"},
            git_subcommands=("commit", "push"),
            branches=("main", "master"),
            reason="Unattended agents cannot commit/push directly to main",
        ),
        pe.Rule(
            id="core.space_isolation",
            source="core.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Read", "Write", "Edit"),
            enforce_space_isolation=True,
            reason="Cross-space access refused when session started inside a space",
        ),
        pe.Rule(
            id="health.medical_review_gate",
            source="modules/health/policy.yaml",
            layer="guardrail",
            effect="ASK",
            tools=("Write", "Edit"),
            path_globs=("**/medical-recommendations/*.md",),
            reason="Medical recommendations require clinician/owner sign-off",
        ),
        pe.Rule(
            id="ventures.hypotheses_write_gate",
            source="modules/ventures/policy.yaml",
            layer="guardrail",
            effect="DENY",
            tools=("Write", "Edit"),
            path_globs=("**/hypotheses/*.yaml",),
            actors=("nightshift",),
            reason="Nightshift cannot directly mutate ratified hypotheses",
        ),
        pe.Rule(
            id="core.default_allow_local_read",
            source="core.yaml",
            layer="guardrail",
            effect="ALLOW",
            tools=("Read", "Write", "Edit", "Bash"),
            reason="Default allow when no deny/ask guardrail triggers",
        ),
    ]


def test_precedence_deny_beats_ask_beats_allow() -> None:
    rules = [
        pe.Rule(id="r_allow", source="a", layer="guardrail", effect="ALLOW", tools=("Write",), path_globs=("**/*.md",)),
        pe.Rule(id="r_ask", source="b", layer="guardrail", effect="ASK", tools=("Write",), path_globs=("**/*.md",)),
        pe.Rule(id="r_deny", source="c", layer="guardrail", effect="DENY", tools=("Write",), path_globs=("**/secret.md",)),
    ]
    d1 = pe.evaluate(pe.Action(tool="Write", path="/tmp/notes/secret.md"), rules)
    assert d1.effect == "DENY" and d1.rule_id == "r_deny"
    d2 = pe.evaluate(pe.Action(tool="Write", path="/tmp/notes/other.md"), rules)
    assert d2.effect == "ASK" and d2.rule_id == "r_ask"


def test_default_deny_when_no_rule_matches() -> None:
    d = pe.evaluate(pe.Action(tool="UnknownTool"), [])
    assert d.effect == "DENY" and d.rule_id == "default.deny"


def test_shell_ast_catches_real_connections_and_avoids_prose_false_positives() -> None:
    rules = _sample_rules()
    for bad_cmd in (
        "ssh admin@prod-vault.example.internal ls",
        "echo hi && curl -s https://prod-vault.example.internal/health",
        "scp file.txt user@10.99.0.5:/tmp/",
        "echo $(wget -qO- http://prod-vault.example.internal)",
    ):
        d = pe.evaluate(pe.Action(tool="Bash", command=bad_cmd), rules)
        assert d.effect == "DENY" and d.rule_id == "core.restricted_hosts", bad_cmd

    # Solves ENG-2026-09-01-029: mentioning the host in local prose is NOT a network connection
    for safe_cmd in (
        'echo "Documenting prod-vault.example.internal in architecture notes"',
        "grep -n prod-vault.example.internal notes.md",
    ):
        d = pe.evaluate(pe.Action(tool="Bash", command=safe_cmd), rules)
        assert d.effect == "ALLOW", safe_cmd


def test_shell_ast_fails_closed_on_malformed_quoting() -> None:
    rules = _sample_rules()
    d = pe.evaluate(pe.Action(tool="Bash", command='ssh "unterminated'), rules)
    assert d.effect == "DENY" and d.rule_id == "core.shell_parse_error"


def test_root_anchored_space_isolation_solves_cd_lockout(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    (data / "0-personal").mkdir(parents=True)
    (data / "2-venture").mkdir(parents=True)
    rules = _sample_rules()

    # Session started at Data root can still read 0-personal even if cwd drifted to 2-venture (ENG-2026-11-28-003)
    d_root = pe.evaluate(
        pe.Action(
            tool="Read",
            path=str(data / "0-personal" / "inbox.org"),
            data_root=str(data),
            session_root=str(data),
            cwd=str(data / "2-venture"),
        ),
        rules,
    )
    assert d_root.effect == "ALLOW"

    # Session started INSIDE 2-venture cannot cross into 0-personal
    d_cross = pe.evaluate(
        pe.Action(
            tool="Read",
            path=str(data / "0-personal" / "inbox.org"),
            data_root=str(data),
            session_root=str(data / "2-venture"),
            cwd=str(data / "2-venture"),
        ),
        rules,
    )
    assert d_cross.effect == "DENY" and d_cross.rule_id == "core.space_isolation"


def test_unattended_commit_guard_blocks_main_only_under_nightshift() -> None:
    rules = _sample_rules()
    d_block = pe.evaluate(
        pe.Action(tool="Bash", command="git commit -m fix", env={"NIGHTSHIFT_RUN": "1"}, git_branch="main"),
        rules,
    )
    assert d_block.effect == "DENY" and d_block.rule_id == "core.unattended_main_commit"
    d_branch = pe.evaluate(
        pe.Action(tool="Bash", command="git commit -m fix", env={"NIGHTSHIFT_RUN": "1"}, git_branch="feat/x"),
        rules,
    )
    assert d_branch.effect == "ALLOW"


def test_eval_guard_and_declarative_module_rules() -> None:
    rules = _sample_rules()
    d_eval = pe.evaluate(pe.Action(tool="Edit", path="/repo/tests/test_promise_OPS1.py"), rules)
    assert d_eval.effect == "DENY" and d_eval.rule_id == "core.eval_guard"

    d_med = pe.evaluate(pe.Action(tool="Write", path="/repo/medical-recommendations/plan.md"), rules)
    assert d_med.effect == "ASK" and d_med.rule_id == "health.medical_review_gate"

    d_hyp = pe.evaluate(
        pe.Action(tool="Write", path="/repo/hypotheses/h1.yaml", actor="nightshift"),
        rules,
    )
    assert d_hyp.effect == "DENY" and d_hyp.rule_id == "ventures.hypotheses_write_gate"


def test_loader_loads_core_and_modules_and_fails_closed_on_bad_yaml(tmp_path: Path) -> None:
    (tmp_path / "policy").mkdir()
    (tmp_path / "policy" / "core.yaml").write_text(
        "rules:\n  - id: core.eval\n    effect: DENY\n    tools: [Edit]\n    path_globs: ['**/test_promise_*.py']\n    reason: immutable\n",
        encoding="utf-8",
    )
    mod_dir = tmp_path / "modules" / "health"
    mod_dir.mkdir(parents=True)
    (mod_dir / "policy.yaml").write_text(
        "rules:\n  - id: health.med\n    effect: ASK\n    tools: [Write]\n    path_globs: ['**/med/*.md']\n    reason: review\n",
        encoding="utf-8",
    )
    rules = loader.load_all(tmp_path)
    assert {r.id for r in rules} == {"core.eval", "health.med"}

    (tmp_path / "policy" / "broken.yaml").write_text(":::not:valid:yaml:[\n", encoding="utf-8")
    with pytest.raises(loader.PolicyLoadError):
        loader.load_all(tmp_path)


def _strict_mccabe(fn: ast.AST) -> int:
    """McCabe cyclomatic complexity INCLUDING BoolOp short-circuits."""
    score = 1
    for n in ast.walk(fn):
        if n is not fn and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.With, ast.AsyncWith)):
            score += 1
        elif isinstance(n, ast.BoolOp):
            score += max(len(n.values) - 1, 1)
        elif isinstance(n, ast.comprehension):
            score += 1 + len(n.ifs)
    return score


def test_shell_ast_hardening_bypasses_blocked() -> None:
    rules = _sample_rules() + [
        pe.Rule(id="core.short_host", source="local.yaml", layer="guardrail", effect="DENY",
                tools=("Bash",), restricted_hosts=("prod-vault", "2001:db8::1"), reason="short/ipv6")
    ]
    for bad_cmd in (
        "echo ok\nssh prod-vault.example.internal",
        "echo ok # comment\nssh prod-vault.example.internal",
        "command ssh prod-vault.example.internal",
        "exec ssh prod-vault.example.internal",
        "echo prod-vault.example.internal | xargs -n 1 ssh prod-vault.example.internal",
        "sudo -u root ssh prod-vault.example.internal ls",
        "timeout 10 ssh prod-vault.example.internal ls",
        "env -u PATH ssh prod-vault.example.internal ls",
        'bash -c "ssh prod-vault.example.internal"',
        'bash -ce "ssh prod-vault.example.internal"',
        'eval "curl https://prod-vault.example.internal/x"',
        "echo a |& ssh prod-vault.example.internal",
        "cat <(curl https://prod-vault.example.internal/a)",
        "(ssh prod-vault.example.internal)",
        "{ ssh prod-vault.example.internal; }",
        "curl prod-vault.example.internal/health",
        "curl --url=https://prod-vault.example.internal/health",
        "ssh prod-vault",
        "nc 2001:db8::1 22",
        "ssh [2001:db8::1]",
        'echo $(curl "https://prod-vault.example.internal/?x=)")',
    ):
        d = pe.evaluate(pe.Action(tool="Bash", command=bad_cmd), rules)
        assert d.effect == "DENY", f"Bypass not blocked: {bad_cmd!r} -> {d}"

    # Single-quoted $(...) is literal prose, not executed
    d_sq = pe.evaluate(pe.Action(tool="Bash", command="echo '$(ssh prod-vault.example.internal)'"), rules)
    assert d_sq.effect == "ALLOW"


def test_path_canonicalization_and_space_escape_hardening(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    (data / "0-personal").mkdir(parents=True)
    (data / "2-venture").mkdir(parents=True)
    rules = [
        pe.Rule(id="deny_etc", source="c", layer="guardrail", effect="DENY", tools=("Read",), path_globs=("/etc/**",)),
        pe.Rule(id="med_shallow", source="h", layer="guardrail", effect="ASK", tools=("Write",),
                path_globs=("**/medical-recommendations/*.md",)),
        pe.Rule(id="iso", source="c", layer="guardrail", effect="DENY", tools=("Read",), enforce_space_isolation=True),
        pe.Rule(id="allow_all", source="c", layer="guardrail", effect="ALLOW", tools=("Read", "Write")),
    ]
    # Traversal bypass blocked
    d_trav = pe.evaluate(pe.Action(tool="Read", path="/tmp/../etc/passwd"), rules)
    assert d_trav.effect == "DENY" and d_trav.rule_id == "deny_etc"
    # Single * must not cross /
    d_deep = pe.evaluate(pe.Action(tool="Write", path="/repo/medical-recommendations/nested/plan.md"), rules)
    assert d_deep.effect == "ALLOW"
    # Relative path escape from 2-venture into 0-personal blocked
    d_rel = pe.evaluate(
        pe.Action(tool="Read", path="../0-personal/secret.org", data_root=str(data),
                  session_root=str(data / "2-venture"), cwd=str(data / "2-venture")),
        rules,
    )
    assert d_rel.effect == "DENY" and d_rel.rule_id == "iso"
    # Escape outside data_root from a space-scoped session blocked
    d_out = pe.evaluate(
        pe.Action(tool="Read", path="/var/tmp/outside.txt", data_root=str(data),
                  session_root=str(data / "2-venture"), cwd=str(data / "2-venture")),
        rules,
    )
    assert d_out.effect == "DENY" and d_out.rule_id == "iso"


def test_git_subcommand_precision_and_refspec_push() -> None:
    rules = _sample_rules()
    # Argument named "push" is NOT a git push subcommand
    d_ok = pe.evaluate(
        pe.Action(tool="Bash", command="git status push", env={"NIGHTSHIFT_RUN": "1"}, git_branch="main"),
        rules,
    )
    assert d_ok.effect == "ALLOW"
    # Refspec push HEAD:main from a feature branch IS blocked
    d_ref = pe.evaluate(
        pe.Action(tool="Bash", command="git push origin HEAD:main", env={"NIGHTSHIFT_RUN": "1"}, git_branch="feat/x"),
        rules,
    )
    assert d_ref.effect == "DENY" and d_ref.rule_id == "core.unattended_main_commit"


def test_loader_rejects_typos_scalar_lists_bad_layers_and_missing_root(tmp_path: Path) -> None:
    with pytest.raises(loader.PolicyLoadError):
        loader.load_all(tmp_path / "does-not-exist")

    bad_cases = [
        "rules:\n  - id: r1\n    effect: DENY\n    tools: Bash\n",
        "rules:\n  - id: r2\n    effect: ALLOW\n    path_glob: ['/tmp/*']\n",
        "rules:\n  - id: r3\n    effect: DENY\n    layer: bogus\n",
        "rules:\n  - id: r4\n    effect: DENY\n    require_env: not-a-dict\n",
        "version: 1\n",
    ]
    for idx, content in enumerate(bad_cases):
        d = tmp_path / f"case_{idx}"
        (d / "policy").mkdir(parents=True)
        (d / "policy" / "bad.yaml").write_text(content, encoding="utf-8")
        with pytest.raises(loader.PolicyLoadError, match="."):
            loader.load_all(d)


def test_cli_list_explain_with_context_and_check_stdin(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "policy").mkdir()
    (tmp_path / "policy" / "core.yaml").write_text(
        "rules:\n"
        "  - id: core.nightshift_main\n    effect: DENY\n    tools: [Bash]\n"
        "    require_env: {NIGHTSHIFT_RUN: '1'}\n    git_subcommands: [push]\n    branches: [main]\n"
        "    reason: no direct push\n"
        "  - id: core.allow\n    effect: ALLOW\n    tools: [Bash, Read]\n",
        encoding="utf-8",
    )
    assert cli.main(["--root", str(tmp_path), "list"]) == 0
    assert "core.nightshift_main" in capsys.readouterr().out

    rc = cli.main([
        "--root", str(tmp_path), "explain",
        "--tool", "Bash", "--command", "git push", "--branch", "main", "--env", "NIGHTSHIFT_RUN=1",
    ])
    assert rc == 2
    assert json.loads(capsys.readouterr().out)["rule_id"] == "core.nightshift_main"

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool": "Read", "path": "/tmp/a.md"})))
    assert cli.main(["--root", str(tmp_path), "check"]) == 0
    assert json.loads(capsys.readouterr().out)["effect"] == "ALLOW"

    # Malformed Action field types fail closed with JSON DENY (never uncaught traceback)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool": "Bash", "command": "git push", "env": "bad"})))
    assert cli.main(["--root", str(tmp_path), "check"]) == 2
    assert json.loads(capsys.readouterr().out)["rule_id"] == "core.invalid_payload"

    # End-to-end standalone subprocess invocation of policy/cli.py
    import subprocess
    proc = subprocess.run(
        [sys.executable, str(POC / "cli.py"), "--root", str(tmp_path), "check"],
        input=json.dumps({"tool": "Bash", "command": "git push", "git_branch": "main", "env": {"NIGHTSHIFT_RUN": "1"}}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["rule_id"] == "core.nightshift_main"


def test_poc_obeys_anti_monolith_gate_and_sub_millisecond_speed() -> None:
    # Mechanical check: every function in the PoC <= 50 lines and strict McCabe (incl. BoolOp) <= 10
    total_loc = 0
    for py in sorted(POC.glob("*.py")):
        lines = py.read_text(encoding="utf-8").splitlines()
        total_loc += len([ln for ln in lines if ln.strip() and not ln.strip().startswith("#")])
        tree = ast.parse("\n".join(lines))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                assert span <= 50, f"{py.name}:{node.name} span={span} > 50"
                cc = _strict_mccabe(node)
                assert cc <= 10, f"{py.name}:{node.name} mccabe={cc} > 10"
    # Owner-approved unknown-target refusal adds 11 lines to the 499-line PoC.
    assert total_loc <= 510, f"Total non-test code LOC={total_loc} > 510"

    # Benchmark: 1,000 evaluations must complete well under 0.5s (< 0.5ms/eval)
    rules = _sample_rules()
    act = pe.Action(tool="Bash", command="echo ok && git status")
    t0 = time.perf_counter()
    for _ in range(1000):
        pe.evaluate(act, rules)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 500, f"1000 evals took {elapsed_ms:.1f}ms"
