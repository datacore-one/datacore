"""CLI policy fixtures and non-invasive execution tracing for caller cutover."""

import json
import sys
import yaml
from _promise_live import LIB


def observe(install, source, *args):
    code = (
        """import json,sys
calls=set()
def trace(frame,event,arg):
    if event=='call' and '/.datacore/lib/' in frame.f_code.co_filename:
        calls.add((frame.f_code.co_filename.rsplit('/lib/',1)[-1],frame.f_code.co_name))
sys.setprofile(trace)
"""
        + source
        + "\nsys.setprofile(None)\nprint('OBSERVED='+json.dumps({'result':result,'calls':sorted(calls)}))"
    )
    p = install.py(code, *args)
    return json.loads(
        next(
            line.removeprefix("OBSERVED=")
            for line in p.stdout.splitlines()
            if line.startswith("OBSERVED=")
        )
    )


def policy(install, rules):
    folder = install.root / ".datacore/policy"
    folder.mkdir(exist_ok=True)
    file = folder / "core.yaml"
    file.write_text(yaml.safe_dump({"rules": rules}))
    return file


def decide(install, **action):
    p = install.process(
        [
            sys.executable,
            LIB / "policy/cli.py",
            "--root",
            install.root / ".datacore",
            "check",
        ],
        input=json.dumps(action),
        check=False,
    )
    try:
        decision = json.loads(p.stdout)
    except ValueError:
        decision = {"unstructured_stdout": p.stdout, "stderr": p.stderr}
    return p.returncode, decision


def allow(*tools):
    return {"id": "fixture.allow", "effect": "ALLOW", "tools": list(tools)}
