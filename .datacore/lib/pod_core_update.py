#!/usr/bin/env python3
"""Merge core main into each agent pod's embedded Datacore, only when it is safe (owner, 2026-12-06).

The Tris and Data pods do not run a checkout of the core: each agent's own space repository carries a copy of
.datacore that moves only when core main (the `upstream` remote) is merged into it. Nothing did that for six weeks.

Per pod, nothing changes unless all of these hold:
  - nothing is staged (a merge commit would sweep it in);
  - none of the agent's uncommitted files is changed by the incoming core;
  - the merge is clean (git merge-tree);
  - in a scratch worktree, the merged tree compiles (compileall) and the hooks validate.
Then the live checkout merges and, with --push, pushes. Every refusal says why and leaves the pod as it was.

    pod_core_update.py [--apply] [--push] [POD ...]     default: the roster's pods; without --apply, a check only
    pod_core_update.py --here ~/Data [--apply] [--push]  in a pod, its own daily update (the box reaches no pod)
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

def pods(roster=None):
    """The pods whose core this updates: the roster's machines reached through another machine (`access.k8s.via`)."""
    from jobs.manifest import _servers, roster_path
    return [m for m, c in _servers(roster or roster_path()).items()
            if isinstance((c.get("access") or {}).get("k8s"), dict) and c["access"]["k8s"].get("via") not in (None, m)]
    # a machine reached through itself (the box's own pod) runs the core itself; it is not an embedded copy


PROXY = ("https_proxy", "http_proxy", "no_proxy", "all_proxy")
MESSAGE = "Merge datacore-one/datacore main: the daily embedded-core update (pod_core_update)"

# POSIX sh: the pods run dash. Exit 0 merged/current/ok, 3 refused. One line of output: RESULT why.
SCRIPT = r'''
set -u
cd "$REPO" || { echo "refused no repository at $REPO"; exit 3; }
[ -z "$(git diff --cached --name-only)" ] || { echo "refused something is staged"; exit 3; }
git fetch -q upstream 2>/dev/null || { echo "refused could not fetch upstream"; exit 3; }
if [ "$(git rev-list --count HEAD..upstream/main)" = 0 ]; then
  if [ "${PUSH:-0}" = 1 ]; then git push -q origin HEAD 2>/dev/null || { echo "unpushed has core main, but the push failed"; exit 3; }; fi
  echo "current already has core main"; exit 0
fi
base=$(git merge-base HEAD upstream/main)
inc=$(mktemp); git diff --name-only "$base" upstream/main | sort > "$inc"
ovl=$(git status --porcelain | cut -c4- | sort | comm -12 - "$inc" | head -3 | tr '\n' ' '); rm -f "$inc"
[ -z "$ovl" ] || { echo "refused the core changes the agent's uncommitted files: $ovl"; exit 3; }
git merge-tree --write-tree HEAD upstream/main >/dev/null 2>&1 || { echo "refused merge conflict"; exit 3; }
W=$(mktemp -d)
git worktree add -q --detach "$W" HEAD >/dev/null 2>&1 || { rm -rf "$W"; echo "refused no scratch worktree"; exit 3; }
( cd "$W" && git -c user.name=pod-core-update -c user.email=pod-core-update@localhost merge -q --no-edit upstream/main >/dev/null 2>&1 \
  && python3 -m compileall -q .datacore/lib >/dev/null 2>&1 \
  && { [ ! -f .datacore/lib/hooks_composer.py ] || python3 .datacore/lib/hooks_composer.py validate >/dev/null 2>&1; } )
ok=$?
rm -rf "$W"; git worktree prune
[ $ok = 0 ] || { echo "refused the merged core fails its check (compileall or hooks validate)"; exit 3; }
[ "${APPLY:-0}" = 1 ] || { echo "ok would merge $(git rev-list --count HEAD..upstream/main) core commits"; exit 0; }
git merge -q --no-edit -m "$MESSAGE" upstream/main >/dev/null 2>&1 || { echo "refused the live merge failed"; exit 3; }
if [ "${PUSH:-0}" = 1 ]; then git push -q origin HEAD 2>/dev/null || { echo "unpushed merged, but the push failed"; exit 3; }; fi
echo "merged core main"
'''


def _parse(out, code):
    line = (out.strip().splitlines() or ["refused no output"])[-1]
    result, _, why = line.partition(" ")
    return {"result": result, "why": why, "exit": code}


def update_local(repo, apply=True, push=False):
    """Run the update on a repository on this machine (the tests, or a pod reached as a host)."""
    # Only the proxy settings pass through: a pod fetches through HTTPS_PROXY (2026-12-13); a caller's git
    # context (GIT_DIR and the like) or secrets never reach the merge, the push or the merged code's checks.
    env = {k: v for k, v in os.environ.items() if k.lower() in PROXY}
    env.update({"REPO": str(repo), "APPLY": "1" if apply else "0", "PUSH": "1" if push else "0", "MESSAGE": MESSAGE,
                "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(Path.home())})
    r = subprocess.run(["sh", "-c", SCRIPT], capture_output=True, text=True, env=env, timeout=900)
    return _parse(r.stdout, r.returncode)


def update_pod(pod, apply=False, push=False):
    """Run the update inside a pod through fleet_reach (its ~/Data is the agent's space repository)."""
    prefix = f'REPO="$HOME/Data" APPLY={int(apply)} PUSH={int(push)} MESSAGE="{MESSAGE}"; export REPO APPLY PUSH MESSAGE; '
    lib = Path(__file__).resolve().parent
    r = subprocess.run([sys.executable, str(lib / "fleet_reach.py"), "run", pod, prefix + SCRIPT],
                       capture_output=True, text=True, timeout=1200)
    return {"pod": pod, **_parse(r.stdout, r.returncode)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pod_core_update", description=__doc__.split("\n")[0])
    ap.add_argument("pods", nargs="*", help="default: the roster's pods")
    ap.add_argument("--apply", action="store_true", help="merge when safe (default: check only)")
    ap.add_argument("--push", action="store_true", help="push the merge to the pod's own repository")
    ap.add_argument("--here", metavar="REPO", help="update this machine's own checkout (a pod's daily duty)")
    a = ap.parse_args(argv)
    results = ([{"pod": "here", **update_local(Path(a.here), a.apply, a.push)}] if a.here
               else [update_pod(p, a.apply, a.push) for p in (a.pods or pods())])
    print(json.dumps(results, indent=1))
    return 1 if any(r["result"] in ("refused", "unpushed") for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
