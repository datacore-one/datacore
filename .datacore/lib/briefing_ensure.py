#!/usr/bin/env python3
"""Put today's briefing in the journal: the box's first, the Mac's only from main.

    briefing_ensure.py            pull, then render or generate, then render
    briefing_ensure.py --check    say which path today's briefing would take

1. Pull the box's briefing (artifact_sync.py --role client). The box writes it
   every morning; the journal route through Gitea can be down while it exists.
2. If today's artifact has a headline, render it into the journal.
3. Otherwise generate on the Mac with cos_reasoning.generate() from a clean
   worktree of datacore-app pinned to origin/main (never the development
   checkout, which may sit on any branch), then render.

Why: on 18 December 2026 the box's briefing existed, but /today generated first,
from a development checkout 100 commits behind main, and journalled a degraded
briefing. The worktree is refused, never reset, if someone edited it by hand.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
LIB = ROOT / ".datacore" / "lib"
def _app_dev() -> Path:
    """The datacore-app checkout: DATACORE_APP_DIR, else the one under any space's 2-projects."""
    if os.environ.get("DATACORE_APP_DIR"):
        return Path(os.environ["DATACORE_APP_DIR"]).expanduser()
    found = sorted(ROOT.glob("*/2-projects/datacore-app"))
    return found[0] if found else ROOT / "datacore-app"


APP_DEV = _app_dev()
APP_MAIN = ROOT / ".datacore" / "worktrees" / "app-main"
BRIEFINGS = Path.home() / ".datacore" / "cos" / "briefings"
COS_JOURNAL = ROOT / ".datacore" / "modules" / "chief-of-staff" / "server" / "lib" / "cos_journal.py"


class NotClean(RuntimeError):
    """The main worktree holds changes; it is reported, never reset."""


def _git(repo: Path, *args: str, timeout: int = 120) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, timeout=timeout).stdout.strip()


def ensure_main_worktree(dev: Path = APP_DEV, wt: Path = APP_MAIN) -> Path:
    """A detached worktree of `dev`'s repository at origin/main, fetched now."""
    _git(dev, "fetch", "-q", "origin", "main")
    if not (wt / ".git").exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(dev, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
        return wt
    if _git(wt, "status", "--porcelain"):
        raise NotClean(f"{wt} has local changes; not touching it")
    _git(wt, "checkout", "-q", "--detach", "origin/main")
    return wt


def usable(artifact: Path) -> bool:
    try:
        return bool(json.loads(artifact.read_text()).get("headline"))
    except (OSError, ValueError, AttributeError):
        return False


def today_artifact() -> Path:
    return BRIEFINGS / dt.date.today().isoformat() / "app-briefing.json"


def pull_from_box() -> bool:
    r = subprocess.run([sys.executable, str(LIB / "artifact_sync.py"), "--role", "client"],
                       capture_output=True, text=True, timeout=300)
    print((r.stdout + r.stderr).strip()[-400:], file=sys.stderr)
    return r.returncode == 0


def generate_from_main() -> bool:
    wt = ensure_main_worktree()
    py = APP_DEV / "daemon" / ".venv" / "bin" / "python"   # the dependencies; the code comes from main
    code = ("import asyncio, pathlib, datacored; from datacored.adapters import cos_reasoning as r; "
            "print('code:', datacored.__file__); "
            f"print(asyncio.run(r.generate(pathlib.Path({str(ROOT)!r})))['status'])")
    env = {**os.environ, "PYTHONPATH": str(wt / "daemon")}
    r = subprocess.run([str(py), "-c", code], cwd=str(wt / "daemon"), env=env,
                       capture_output=True, text=True, timeout=1800)
    print((r.stdout + r.stderr).strip()[-600:], file=sys.stderr)
    return r.returncode == 0 and str(wt) in r.stdout and r.stdout.strip().endswith("ready")


def render() -> bool:
    r = subprocess.run([sys.executable, str(COS_JOURNAL)], capture_output=True, text=True, timeout=120)
    print((r.stdout + r.stderr).strip()[-300:], file=sys.stderr)
    return r.returncode == 0


def ensure(artifact: Path | None = None) -> str:
    """'box' or 'mac' for where today's briefing came from; 'none' if neither delivered."""
    artifact = artifact or today_artifact()
    pull_from_box()
    if usable(artifact):
        return "box" if render() else "none"
    if generate_from_main() and usable(artifact):
        return "mac" if render() else "none"
    return "none"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report today's artifact only")
    a = ap.parse_args()
    if a.check:
        print("usable" if usable(today_artifact()) else "missing")
        return 0
    source = ensure()
    print(f"briefing: {source}")
    return 0 if source != "none" else 1


if __name__ == "__main__":
    sys.exit(main())
