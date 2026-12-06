"""Antigravity adapter installer: build Datacore plugin and register in plugins.json."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "antigravity_install",
    Path(__file__).resolve().parents[2] / "adapters" / "antigravity" / "install.py",
)
ai = importlib.util.module_from_spec(SPEC)
sys.modules["antigravity_install"] = ai
SPEC.loader.exec_module(ai)

TOOLS = ai.Tools(
    datacore_mcp="/bin/datacore-mcp",
    datacore_mcp_args=[],
    plur_mcp="/opt/plur/bin/plur-mcp",
    python="/data/.datacore/venv/bin/python",
)


def _make_fake_root(tmp_path: Path) -> Path:
    root = tmp_path / "Data"
    (root / ".datacore" / "skills" / "decision-board").mkdir(parents=True)
    (root / ".datacore" / "skills" / "decision-board" / "SKILL.md").write_text(
        "---\nname: decision-board\ndescription: Decision board skill\n---\n# Body\n"
    )
    (root / ".datacore" / "commands").mkdir(parents=True)
    (root / ".datacore" / "commands" / "wrap-up.md").write_text(
        "---\nname: wrap-up\ndescription: Session wrap-up\n---\n# Wrap-up\n"
    )
    (root / ".datacore" / "commands" / "decision-board.md").write_text(
        "---\nname: decision-board\ndescription: Duplicate command\n---\n# Dup\n"
    )
    (root / ".datacore" / "commands" / "no-frontmatter.md").write_text("# No frontmatter\n")
    return root


def test_doctor_honours_arguments_and_initialization_handshake(tmp_path):
    server = tmp_path / "mcp.py"
    server.write_text(
        "import sys,json\n"
        "for line in sys.stdin:\n"
        " m=json.loads(line)\n"
        " if 'id' in m:\n"
        "  print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'tools':[{'name':'datacore_status'}]}}), flush=True)\n"
    )
    assert ai._tools_list(sys.executable, {}, tmp_path, [str(server)], timeout=5) == [
        "datacore_status"
    ]


def test_doctor_silent_server_times_out(tmp_path):
    assert (
        ai._tools_list(sys.executable, {}, tmp_path, ["-c", "import time; time.sleep(60)"], timeout=0.1)
        == []
    )


def test_install_builds_plugin_and_links_globally(tmp_path):
    root = _make_fake_root(tmp_path)
    # Also add an oversize (>24 KB) command to verify progressive-disclosure wrapping.
    (root / ".datacore" / "commands" / "big-cmd.md").write_text(
        "---\nname: big-cmd\ndescription: Large workflow\n---\n" + ("x" * 30_000) + "\n"
    )
    gemini = tmp_path / "gemini-config"
    gemini.mkdir()
    (gemini / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"plur": {"command": "/opt/plur/bin/plur-mcp"}}})
    )

    res = ai.install(root, TOOLS, gemini_dir=gemini)
    pdir = res["plugin_dir"]
    link = res["plugin_link"]

    manifest = json.loads((pdir / "plugin.json").read_text())
    assert manifest["name"] == "datacore"
    assert manifest["version"] == ai.PLUGIN_VERSION

    mcp = json.loads((pdir / "mcp_config.json").read_text())
    assert mcp["mcpServers"]["datacore"]["command"] == "/bin/datacore-mcp"
    assert mcp["mcpServers"]["datacore"]["env"]["DATACORE_PATH"] == str(root)
    assert mcp["mcpServers"]["datacore"]["env"]["DATACORE_PYTHON"] == TOOLS.python
    # Should NOT duplicate plur when already in global mcp_config.json.
    assert "plur" not in mcp["mcpServers"]

    # hooks.json sits directly at plugin root (mandatory for native plugins).
    hooks = json.loads((pdir / "hooks.json").read_text())
    pre = hooks["datacore-guards"]["PreToolUse"][0]
    assert "run_command" in pre["matcher"]
    assert "adapters/antigravity/hook.py" in pre["hooks"][0]["command"]

    # Orientation rule stays strictly under Antigravity's 24 KB cap.
    rule_bytes = (pdir / "rules" / "AGENTS.md").read_bytes()
    assert 100 < len(rule_bytes) <= ai.RULE_BYTE_CAP

    # Skills linked: decision-board from .datacore/skills (no dup), wrap-up direct symlink,
    # big-cmd uses compact wrapper + references/big-cmd.md symlink, no-frontmatter skipped.
    assert res["skills"] == ["big-cmd", "decision-board", "wrap-up"]
    assert (pdir / "skills" / "decision-board").is_symlink()
    assert (pdir / "skills" / "wrap-up" / "SKILL.md").is_symlink()
    assert not (pdir / "skills" / "big-cmd" / "SKILL.md").is_symlink()
    assert len((pdir / "skills" / "big-cmd" / "SKILL.md").read_bytes()) < ai.SKILL_BYTE_CAP
    assert (pdir / "skills" / "big-cmd" / "references" / "big-cmd.md").is_symlink()
    assert not (pdir / "skills" / "no-frontmatter").exists()

    # Global plugin symlink points directly to pdir.
    assert link == gemini / "plugins" / "datacore"
    assert link.is_symlink() and link.resolve() == pdir

    # Re-running is idempotent and prunes stale skills.
    (root / ".datacore" / "commands" / "wrap-up.md").unlink()
    ai.install(root, TOOLS, gemini_dir=gemini)
    assert link.is_symlink() and link.resolve() == pdir
    assert not (pdir / "skills" / "wrap-up").exists()


def test_install_includes_plur_when_not_globally_configured(tmp_path):
    root = _make_fake_root(tmp_path)
    gemini = tmp_path / "gemini-config"
    res = ai.install(root, TOOLS, gemini_dir=gemini)
    mcp = json.loads((res["plugin_dir"] / "mcp_config.json").read_text())
    assert "plur" in mcp["mcpServers"]


def test_install_refuses_to_clobber_non_symlink_plugin_dir(tmp_path):
    root = _make_fake_root(tmp_path)
    gemini = tmp_path / "gemini-config"
    existing = gemini / "plugins" / "datacore"
    existing.mkdir(parents=True)
    sentinel = existing / "custom.txt"
    sentinel.write_text("keep me")
    with pytest.raises(ai.InstallError):
        ai.install(root, TOOLS, gemini_dir=gemini)
    assert sentinel.read_text() == "keep me"
