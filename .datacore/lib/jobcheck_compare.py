"""The old and the new job check side by side on one machine's real files (fat-loss steps 10 and 12).

    jobcheck_compare.py --machine M [--manifest PATH] [--out FILE]

For each of the machine's jobs it runs the old checker's own per-job check and the new one, and
prints one JSON document. Every verdict difference is classified against EXPLAINED, which names
where its explanation is recorded. Exit 0 only when no difference is unexplained.

This file imports the old checker and goes with it in the one deleting change (step 13).
"""
import argparse
import json
import sys
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB))

import jobcheck as J  # noqa: E402

EXPLAINED = {
    "wall-age": "the old check counts awake hours on a sleeping machine, the new one wall-clock age "
                "(jobs-poc SPEC.md point 2, corrected by the step 5 comparison)",
    "not-yet-due": "the old check skips a job in its first window; the new one judges it at once and a "
                   "pass closes the repair (jobs-poc READERS.md, 'a new job alerted before it could have run')",
}


def classify(old, new, not_due):
    """None when the verdicts agree, else (class, explained)."""
    if (not old) == (not new):
        return None
    if old is None and not_due:
        return "not-yet-due", True
    def rest(fs):
        return [f for f in fs or [] if "awake of" not in f and "stale (age" not in f]
    if (old is not None and len(rest(old)) < len(old)) or len(rest(new)) < len(new or []):
        if (not rest(old)) == (not rest(new)):  # only the age differs: anything else beside it is not explained
            return "wall-age", True
    return "unexplained", False


def compare(machine, manifest=None, now=None):
    import job_verify as old
    from jobs.manifest import load_manifest
    now = time.time() if now is None else now
    path = Path(manifest) if manifest else old._default_manifest_path()
    olds = {j.name: j for j in load_manifest(path) if j.machine == machine}
    tracked = path.with_name("manifest.yaml")
    news, ignored = J.load(tracked, tracked.with_name("manifest.local.yaml"))
    news = {j["name"]: j for j in news if j["machine"] == machine}
    not_due = old._not_yet_due(list(olds.values()))
    join, rows, unexplained = J.join_record(), [], 0
    for name in sorted(set(olds) | set(news)):
        o = (None if name in not_due else old._check_job(olds[name])) if name in olds else ["not in the old list"]
        n = J.check_job(news[name], now, join) if name in news else ["not in the new list"]
        c = classify(o, n, name in not_due)
        unexplained += bool(c and not c[1])
        rows.append({"job": name, "old_ok": not o, "new_ok": not n, "old": o, "new": n,
                     "difference": c and c[0]})
    return {"machine": machine, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "manifest": str(path), "jobs": len(rows), "ignored": ignored,
            "differences": sum(1 for r in rows if r["difference"]), "unexplained": unexplained,
            "explained_classes": EXPLAINED, "rows": rows}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="jobcheck_compare.py")
    ap.add_argument("--machine", required=True)
    ap.add_argument("--manifest")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    result = compare(a.machine, a.manifest)
    text = json.dumps(result, indent=1, default=str)
    if a.out:
        Path(a.out).write_text(text)
    print(text if not a.out else json.dumps({k: result[k] for k in ("machine", "jobs", "differences", "unexplained")}))
    return 1 if result["unexplained"] else 0


if __name__ == "__main__":
    sys.exit(main())
