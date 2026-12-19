"""Real MCP module startup must honor dependency order and reject cycles."""

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _mcp_client import McpClient
from _promise_live import Install, LIB, ROOT

MCP = ROOT / "2-datacore/2-projects/datacore-mcp"


@pytest.mark.parametrize("case", ['independent', 'acyclic', 'cycle'])
def test_module_startup_obeys_dependencies_before_side_effects(tmp_path, case):
    i = Install(tmp_path)
    personal = i.repo("0-personal")
    (personal / ".datacore/config.yaml").write_text(
        "space:\n  name: personal\n  type: personal\n"
    )
    node = shutil.which("node")
    assert node and (MCP / "dist/index.js").is_file(), (
        "installed MCP runtime unavailable"
    )
    log = i.root / "startup.jsonl"
    for name, deps in [
        ("a-consumer", [] if case == 'independent' else ["z-provider@>=0.1.0"]),
        ("z-provider", ["a-consumer@>=0.1.0"] if case == 'cycle' else []),
    ]:
        d = i.root / ".datacore/modules" / name
        (d / "tools").mkdir(parents=True)
        (d / "module.yaml").write_text(
            f"name: {name}\nversion: 0.1.0\nmanifest_version: 2\n"
            "description: fixture\nprovides:\n  tools:\n    - name: ping\n      handler: tools/index.js\n"
            + "dependencies: "
            + json.dumps(deps)
            + "\n"
        )
        (d / "package.json").write_text('{"type":"module"}')
        (d / "tools/index.js").write_text(
            f"import {{z}} from {json.dumps((MCP / 'dist/runtime.js').as_uri())};\n"
            "import {appendFileSync} from 'node:fs';\n"
            f"appendFileSync({json.dumps(str(log))},{json.dumps(name + chr(10))});\n"
            "export const tools=[{name:'ping',description:'ping',inputSchema:z.object({}),handler:async()=>({ok:true})}];\n"
        )
        (d / "SKILL.md").write_text("Fixture\n")
        (d / "CLAUDE.base.md").write_text("Fixture\n")
    env = {
        **i.env,
        "DATACORE_PATH": str(i.root),
        "DATACORE_LIB": str(LIB),
        "DATACORE_PYTHON": sys.executable,
    }
    client = McpClient([node, str(MCP / "dist/index.js")], env=env, cwd=str(tmp_path))
    try:
        try:
            initialized = client.initialize(timeout=30)
        except (AssertionError, OSError) as exc:
            if case == 'cycle' and 'cycl' in str(exc).lower() and not log.exists():
                return  # explicit fail-closed startup refusal, with no module side effects
            raise
        if initialized.get('error'):
            assert case == 'cycle' and 'cycl' in str(initialized).lower() and not log.exists(), initialized
            return
        client.request("tools/list")
        health = client.call("datacore_modules_health", {})
        started = log.read_text().splitlines() if log.exists() else []
        if case == 'cycle':
            assert not started, "cyclic modules executed startup effects"
            assert 'cycl' in json.dumps(health).lower(), health
        else:
            if case == 'independent':
                assert sorted(started) == ['a-consumer', 'z-provider'], json.dumps(health, indent=2)
            else:
                assert started == ['z-provider', 'a-consumer'], json.dumps(health, indent=2)
    finally:
        client.close()


def test_iterator_dependencies_do_not_disappear(tmp_path):
    i = Install(tmp_path)
    p = i.py(
        "from algos.dag import topo_sort; import json; print(json.dumps(topo_sort({'a-consumer':iter(['z-provider']),'z-provider':iter([])})))"
    )
    assert json.loads(p.stdout) == ["z-provider", "a-consumer"]


def test_list_dependencies_order_and_cycle_diagnostic(tmp_path):
    i = Install(tmp_path)
    result = i.py("""from algos.dag import topo_sort,CycleError
assert topo_sort({'a-consumer':['z-provider'],'z-provider':[]}) == ['z-provider','a-consumer']
try: topo_sort({'a':['b'],'b':['a']})
except CycleError as exc:
    assert set(exc.remaining)=={'a','b'} and 'cycle' in str(exc)
else: raise AssertionError('cycle was accepted')
print('ordered and rejected cycle')
""")
    assert result.stdout.strip() == 'ordered and rejected cycle'
