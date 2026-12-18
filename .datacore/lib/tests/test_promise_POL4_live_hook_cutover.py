"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB
from _promise_arch import policy, allow, observe


def test_actual_hook_enforces_new_policy_before_a_write(tmp_path):
    import shutil

    i = Install(tmp_path)
    target = i.root / "blocked.txt"
    config = i.root / ".datacore/config"
    config.mkdir()
    for name in ("approvals_policy.yaml", "tool_effects.yaml"):
        shutil.copyfile(LIB.parent / "config" / name, config / name)
    policy(
        i,
        [
            {
                "id": "fixture.block",
                "effect": "DENY",
                "tools": ["Write"],
                "path_globs": ["**/blocked.txt"],
            },
            allow("Write"),
        ],
    )
    result = observe(
        i,
        """import tool_policy
+from pathlib import Path
+target=Path(sys.argv[1])
+result=tool_policy.evaluate_hook({'tool_name':'Write','tool_input':{'file_path':str(target),'content':'forbidden'},'cwd':str(target.parent)},
+                                env={'DATACORE_POLICY_PRINCIPAL':'owner'},record=False)
+denied=result and result.get('hookSpecificOutput',{}).get('permissionDecision')=='deny'
+if not denied: target.write_text('forbidden')
+""".replace("\n+", "\n"),
        target,
    )
    assert not target.exists(), result
    assert any(
        p == "policy/policy_engine.py" and n == "evaluate" for p, n in result["calls"]
    ), result
