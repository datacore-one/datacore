"""Run the actual CI judges in a disposable copy, including planted violations."""

import ast
import json
import shutil
import subprocess
import sys
from _promise_live import LIB


def copy_library(tmp_path, judge):
    lib = tmp_path / ".datacore/lib"
    shutil.copytree(
        LIB, lib, ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc")
    )
    (lib / "tests").mkdir()
    for name in (judge, "complexity_baseline.json"):
        shutil.copyfile(LIB / "tests" / name, lib / "tests" / name)
    return lib


def run(lib, judge):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--noconftest",
            str(lib / "tests" / judge),
        ],
        cwd=lib.parent.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )


def grow_legacy(lib):
    baseline = json.loads((lib / "tests/complexity_baseline.json").read_text())
    key = next(k for k in baseline if "." not in k.split("::")[1] and "#" not in k)
    name, function = key.split("::")
    path = lib / name
    source = path.read_text()
    lines = source.splitlines(keepends=True)
    node = next(
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == function
    )
    lines.insert(node.end_lineno - 1, "\n" * 60)
    path.write_text("".join(lines))
    return key
