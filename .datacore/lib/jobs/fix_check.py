#!/usr/bin/env python3
"""The done-condition for a delegated repair, with the boundary beside it.

A task that says "make job X pass verification" has an obvious cheap solution:
loosen X's regex, widen its exit_ok, raise its max_age_hours, or delete the job.
Every one of those makes the check pass and leaves the system worse than before,
and an agent optimising for a green check has no reason to prefer the expensive
fix. This is failure mode 3 of the loop-design gate in CLAUDE.md -- "gates only
on all tests pass, so the agent deletes the tests" -- and it is the reason a
done-criterion needs a boundary stated next to it rather than trusted.

So this asserts two things, and a repair is only done when BOTH hold:

  1. BOUNDARY  the job's contract is byte-for-byte what it was when the repair
               was delegated. Not "looks similar", not "still has a regex":
               the same bytes, compared by hash, recorded before the repairing
               agent was told anything.
  2. DONE      the job's artifact checks pass.

Checking 2 without 1 is not a weaker version of this check. It is a different
check, one that a repair can satisfy by editing the thing that judges it.

    fix_check.py --job mac-seq-gap --machine mac --contract-sha <sha256>

Exit 0 only if the contract is unchanged AND the job verifies. Stage "merged"
exits WAITING_ON_OWNER (3) while the repair's pull request is open: done by the
repairer, waiting for the owner's merge -- neither fixed nor failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))


def contract_sha(job_name: str, manifest: Path) -> str | None:
    """A stable hash of one job's manifest entry.

    Hashed from the PARSED entry re-serialised canonically, not from the YAML
    text, so reformatting or a comment change is not a boundary violation while
    any change to a value is. The point is to catch the check being weakened,
    not to freeze the file.
    """
    try:
        from jobs.manifest import effective_doc
        data = effective_doc(manifest) or {}
    except Exception:  # noqa: BLE001 -- an unreadable manifest is not a hash
        return None
    for job in data.get("jobs", []):
        if job.get("name") == job_name:
            canon = json.dumps(job, sort_keys=True, separators=(",", ":"))
            return hashlib.sha256(canon.encode()).hexdigest()
    return None


#: The judge of a repair: the contracts, and the code that reads them (AGT-6).
#: A PR that edits any of these changed the check, not the producer.
MANIFEST_PATHS = (
    "jobs/manifest.yaml",
    "jobs/manifest.local.yaml",
    "jobs/manifest.py",
    "jobs/fix_check.py",
    "lib/job_verify.py",
    "lib/jobcheck.py",
    "lib/taskrun.py",
)

#: Exit status of stage "merged" when the repairer's part is done -- a pull
#: request names the item and is OPEN -- and only the owner's merge is missing.
#: Not 1: ledger_claim counts a failing check as a failed attempt, and three of
#: those dead-lettered finished repairs as "miles gave up" (NS-9, 2026-09-26).
#: ledger_claim reads this code as "waiting for you": no attempt, no re-run.
WAITING_ON_OWNER = 3
#: The repair cannot be judged yet: the job has not run since it was made, so
#: the failing output is from BEFORE the repair (OPS-18). Not a failed attempt.
#: ledger_claim releases the item as `waiting_on_job` and re-runs only this
#: check on later ticks, until the job's next run produces output to judge.
WAITING_ON_JOB = 4


def _first_checked(job: str, sha: str, paths: list[str]) -> Path:
    import hashlib
    state = Path(os.environ.get("DATACORE_STATE") or Path.home() / ".datacore" / "state")
    key = hashlib.sha256("|".join([job, sha, *sorted(paths)]).encode()).hexdigest()[:16]
    return state / "fix-check-first" / f"{job}.{key}"


def _judgeable(job: str, sha: str, manifest: Path) -> tuple[bool, Path]:
    """(may the failing output be judged now, the stamp of this repair's first check).

    The first check of a repair records its time. Until one of the job's
    artifacts is written after that, what job_verify reads was produced before
    the repair and says nothing about it. A job that stays silent past its own
    freshness limit is judged anyway: never producing output is a failure too.
    """
    import time
    import yaml
    try:
        jobs = (yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}).get("jobs") or []
        arts = next((j.get("artifacts") or [] for j in jobs if j.get("name") == job), [])
    except (OSError, ValueError):
        arts = []
    paths = [str(a.get("path")) for a in arts if a.get("path")]
    stamp = _first_checked(job, sha, paths)
    if not paths:
        return True, stamp
    now = time.time()
    try:
        first = stamp.stat().st_mtime
    except OSError:
        try:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text("")
        except OSError:
            return True, stamp                     # cannot remember: judge, as before
        first = now
    limit = max([float(a.get("max_age_hours") or 26) for a in arts] or [26.0]) * 3600
    if now - first > limit:
        return True, stamp
    written = []
    for path in paths:
        try:
            written.append(Path(path).expanduser().stat().st_mtime)
        except OSError:
            continue
    # No output at all is not "output from before the repair": judged now.
    return (not written or max(written) > first), stamp


def merged_pr(item_id: str, repo: str, *, gh=("gh",)) -> tuple[dict | None, list[str]]:
    """The merged pull request that names `item_id`, and the files it touched.

    Stage "merged" is how a repair is judged when the repairer cannot verify on
    the failing machine: Miles runs on nightshift, fixes the producer in the
    repository, and merges. What proves the stage is a MERGED pull request
    whose title or body carries the item id -- not a branch, not a claim in
    prose. The files matter for the boundary: a merge that touched the jobs
    manifest may have repaired the check instead of the producer, and only a
    person may decide that.
    """
    # OPEN is found too (owner, 2026-09-25: an agent opens the pull request and stops; the
    # owner merges) -- found, not passed: main() decides what the pull request means.
    q = subprocess.run([*gh, "pr", "list", "--repo", repo, "--state", "all", "--search", item_id,
                        "--json", "number,title,body,mergedAt,url,state", "--limit", "10"],
                       capture_output=True, text=True, timeout=60)
    if q.returncode != 0:
        raise RuntimeError(f"gh pr list failed: {(q.stderr or q.stdout).strip()[:200]}")
    prs = [p for p in json.loads(q.stdout or "[]")
           if p.get("state") in ("OPEN", "MERGED") and item_id in (p.get("title", "") + p.get("body", ""))]
    if not prs:
        return None, []
    pr = sorted(prs, key=lambda p: p["number"])[-1]
    v = subprocess.run([*gh, "pr", "view", str(pr["number"]), "--repo", repo, "--json", "files"],
                       capture_output=True, text=True, timeout=60)
    files = [x.get("path", "") for x in (json.loads(v.stdout or "{}").get("files") or [])] if v.returncode == 0 else []
    return pr, files


def _hlc_ms(iso: str | None) -> str | None:
    """A GitHub timestamp as the HLC-shaped string _recovered_since compares against."""
    from datetime import datetime
    try:
        return f"{int(datetime.fromisoformat(str(iso).replace('Z', '+00:00')).timestamp() * 1000)}.0000.gh"
    except (TypeError, ValueError):
        return None  # undateable: _recovered_since answers "not recovered"


def _attest_after(entry: dict, job_name: str, closed_ms: float) -> bool:
    from datetime import datetime
    data = entry.get("data") or {}
    if data.get("metric") != "job.verify" or data.get("job") != job_name or not data.get("ok"):
        return False
    try:
        at_ms = datetime.fromisoformat(str(entry["at"]).replace("Z", "+00:00")).timestamp() * 1000
    except (KeyError, TypeError, ValueError):
        return False
    return at_ms > closed_ms


def _repair_space(root: Path) -> Path:
    import taskledger as L
    from spaces import space_for
    declared = space_for("system", root)
    if declared:
        return root / declared
    for cand in sorted(root.glob("[0-9]*-*")):
        if L.switched(cand):
            return cand
    return root / "0-personal"


def _recovered_since(root: Path, job_name: str, merged_hlc: str | None) -> bool:
    """True when `job_name` has a passing job.verify attestation newer than `merged_hlc`."""
    try:
        closed_ms = float(str(merged_hlc).split(".")[0])
    except (ValueError, TypeError):
        return False
    import taskledger as L
    space = _repair_space(root)
    if not L.switched(space):
        return False
    return any(_attest_after(entry, job_name, closed_ms) for entry in L.log_entries(space))


def _job_failed(job_name: str, manifest: Path, proc: subprocess.CompletedProcess, out: str) -> list[str]:
    """Extract failure lines for `job_name` from legacy job_verify or switched jobcheck output."""
    failing = [ln for ln in out.splitlines() if ln.startswith(f"job '{job_name}'")]
    if failing or proc.returncode == 0:
        return failing
    import jobcheck
    jobs, _ = jobcheck.load(manifest, manifest.with_name("manifest.local.yaml"))
    target = next((j for j in jobs if j.get("name") == job_name), None)
    if target is None:
        return [f"job '{job_name}' missing from {manifest}"]
    return [f"job '{job_name}' FAILED: {e}" for e in jobcheck.check_job(target)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--job", required=True)
    ap.add_argument("--machine", required=True)
    ap.add_argument("--contract-sha", required=True,
                    help="the job's contract hash at the moment the repair was delegated")
    ap.add_argument("--manifest", default=str(LIB / "jobs" / "manifest.yaml"))
    ap.add_argument("--stage", choices=("verify", "merged"), default="verify",
                    help="verify: the job passes on --machine (default); merged: a PR naming --item "
                         "in --repo, which did not touch the jobs manifest, is merged AND the job "
                         "has verified since (an open PR is 'waiting for you', never done)")
    ap.add_argument("--item", help="stage merged: the repair item id the PR must name")
    ap.add_argument("--repo", help="stage merged: OWNER/REPO the producer lives in")
    a = ap.parse_args()

    if a.stage == "merged":
        if not (a.item and a.repo):
            print("REFUSED: --stage merged needs --item and --repo", file=sys.stderr)
            return 2
        try:
            pr, files = merged_pr(a.item, a.repo)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            print(f"not yet: could not ask GitHub ({exc})", file=sys.stderr)
            return 1
        if pr is None:
            print(f"not yet: no pull request in {a.repo} names {a.item}", file=sys.stderr)
            return 1
        touched = [p for p in files if any(p.endswith(m) for m in MANIFEST_PATHS)]
        if touched:
            print(f"REFUSED: {pr['url']} touched the check that judges it ({', '.join(touched)}). A "
                  f"repair fixes the producer, not the check that caught it; changing a contract needs a "
                  f"human.", file=sys.stderr)
            return 1
        # A PULL REQUEST IS NOT A REPAIR (NS-10, owner 2026-09-26). This returned 0 on an
        # OPEN or MERGED pull request alone (the 2026-09-25 reading), so a repair whose job
        # still failed was closed as done. The PR advances the item to "waiting for you";
        # only the failing job's own check passing again -- job_verify's ledger record,
        # written by the host that runs the job -- makes it fixed.
        if pr.get("state") != "MERGED":
            print(f"waiting for you: {pr['url']} names {a.item}; the owner merges. Not fixed until "
                  f"{a.job} verifies again on {a.machine}.", file=sys.stderr)
            return WAITING_ON_OWNER
        root = Path(os.environ.get("DATACORE_ROOT") or Path.home() / "Data")
        if not _recovered_since(root, a.job, _hlc_ms(pr.get("mergedAt"))):
            print(f"not yet: {pr['url']} is merged, but {a.job} has not verified on {a.machine} since. "
                  f"A merged pull request alone is not a repair.", file=sys.stderr)
            return 1
        print(f"repaired: {pr['url']} merged and {a.job} has verified since, with the jobs manifest untouched")
        return 0

    manifest = Path(a.manifest)
    now = contract_sha(a.job, manifest)

    if now is None:
        print(f"REFUSED: job {a.job!r} is no longer in the manifest. Deleting the "
              f"check is not repairing the producer.", file=sys.stderr)
        return 1

    if now != a.contract_sha:
        print(f"REFUSED: the contract for {a.job} changed while it was being repaired.\n"
              f"  was: {a.contract_sha}\n  now: {now}\n"
              f"A repair fixes the producer, not the check that caught it. If the "
              f"contract itself is wrong, that is a separate change and it needs a "
              f"human: it is the thing that decides whether this job is healthy.",
              file=sys.stderr)
        return 1

    # Boundary held. Now the done-condition, run by the ordinary verifier so
    # the repair is judged by the same code that judged the failure.
    proc = subprocess.run(
        [sys.executable, str(LIB / "jobcheck.py"), "run", "--machine", a.machine,
         "--manifest", str(manifest), "--dry", "--alert", "log"],
        capture_output=True, text=True, timeout=900)
    out = proc.stdout + proc.stderr

    # job_verify reports every job for the machine; this repair is about one.
    failing = _job_failed(a.job, manifest, proc, out)
    judge, stamp = _judgeable(a.job, a.contract_sha, manifest)
    if failing and not judge:
        print(f"cannot be judged yet: {a.job} has not run since this repair, so its failing output "
              f"is from before it. Checked again after the job's next run; not a failed attempt.",
              file=sys.stderr)
        return WAITING_ON_JOB
    try:                                           # judged either way: the next repair starts afresh
        stamp.unlink()
    except OSError:
        pass
    if failing:
        print(f"not yet: {a.job} still fails verification", file=sys.stderr)
        for ln in failing:
            print(f"  {ln.strip()[:200]}", file=sys.stderr)
        return 1

    print(f"repaired: {a.job} verifies on {a.machine}, and its contract is unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
