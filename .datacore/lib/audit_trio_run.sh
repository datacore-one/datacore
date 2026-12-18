#!/usr/bin/env bash
# The 2026-09-19 audit trio, as launchd runs them.
#
# WHY A WRAPPER AND NOT THREE PLISTS OF INLINE PYTHON. Each of these writes an
# artifact that a job contract asserts on, and the contract fails if the
# artifact is stale. That makes "did it run" as important as "did it pass", and
# a wrapper is the one place to guarantee both: the artifact is written on
# every path, including the failure paths, so a contract can tell "ran and
# found something" from "never ran at all".
#
# WHY LAUNCHD AND NOT CRON. This is a laptop. cron drops runs missed while the
# lid was shut; launchd catches up. The phase-1 cycle moved for the same reason
# on 2026-09-09 and its plist says so.
set -uo pipefail
LIB="${DATACORE_LIB:-$HOME/Data/.datacore/lib}"
STATE="${DATACORE_STATE:-$HOME/.datacore/state}"
PY="${DATACORE_PYTHON:-python3}"
mkdir -p "$STATE"
# The install's system space (install.yaml roles.system); no space of ours is named here.
SYSTEM=$("$PY" "$LIB/spaces.py" role system 2>/dev/null | head -1)
SYSTEM_SPACE="${DATACORE_ROOT:-$HOME/Data}/${SYSTEM:-0-personal}"

case "${1:-}" in
  config)
    "$PY" "$LIB/config_resolution_probe.py" > "$STATE/config-resolution.log" 2>&1
    ;;
  canary-run)
    # No --assignee: the canary addresses the install's chief of operations
    # (principals.yaml), so no agent of ours is named here (INS-3).
    "$PY" "$LIB/delegation.py" canary --space "$SYSTEM_SPACE" \
      > "$STATE/delegation-canary.log" 2>&1
    ;;
  canary-check)
    # Retired with delegation_canary.py (step 13): `delegation.py canary` judges
    # its predecessor before seeding today's and writes delegation-canary.json.
    echo "canary-check retired: delegation.py canary judges its predecessor in one pass" \
      > "$STATE/delegation-canary-check.log" 2>&1
    ;;
  drills)
    # The isolated drills, in one job because they share a verdict: each builds
    # its own throwaway tree, none touches a real space, and any one of them
    # failing means the same thing.
    #
    #   laptop_night_drill   a night of missed launchd windows on a closed lid
    #
    # The two old-ledger drills (ledger_chaos_drill, phase1_drill) and the
    # delegation drill went with the old ledger on 6 December 2026.
    out="$STATE/drills.log"
    : > "$out"
    rc=0
    # WHICH DRILLS RUN WHERE. laptop_night_drill models a macOS machine's night
    # -- pmset sleep records, dark wakes, launchd catching up -- and on Linux it
    # fails 4/8, correctly: there is no sleep to account for and awake.py
    # declines to pretend otherwise. So it runs on the machine it is about, and
    # no drill is left for a Linux host: asked there, it says so and fails, so a
    # schedule still pointing at it is noticed rather than reading as a pass.
    if [ "$(uname -s)" != "Darwin" ]; then
      echo "drills: no drill runs on this host (the old-ledger drills were deleted)" >> "$out"
      echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) audit-trio ${1} rc=2" >> "$STATE/audit-trio.log"
      exit 2
    fi
    specs=("laptop_night_drill:8/8")
    # name:expected-scenarios. The count is checked, not just the exit code,
    # because a drill that stopped collecting scenarios still exits 0 and still
    # says every control held -- true of three controls as much as fifteen.
    # "All of them passed" is not a claim until you know how many there were.
    one=$(mktemp -t datacore-drill.XXXXXX)
    total=${#specs[@]}
    for spec in "${specs[@]}"; do
      d="${spec%%:*}"; want="${spec#*:}"
      echo "===== $d =====" >> "$out"
      # Each drill's output goes to its own file first, so a count check reads
      # ONLY that drill. Grepping the shared log would let one drill's numbers
      # satisfy another's check.
      if "$PY" "$LIB/$d.py" > "$one" 2>&1; then
        cat "$one" >> "$out"
        if [ -n "$want" ] && ! grep -qF "$want" "$one"; then
          echo "-- $d RAN BUT DID NOT REPORT '$want'" >> "$out"
          rc=1
        else
          echo "-- $d OK" >> "$out"
        fi
      else
        cat "$one" >> "$out"
        echo "-- $d FAILED" >> "$out"
        rc=1
      fi
    done
    rm -f "$one"
    if [ "$rc" = "0" ]; then
      echo "drills: $total/$total held" >> "$out"
    else
      echo "drills: FAILURES — see above" >> "$out"
    fi
    ( exit $rc )   # make the case branch's status the drills' verdict, since `rc=$?` below reads it
    ;;
  escalations)
    # The one place the operator is told about a delegated repair.
    #
    # A recurring job failure is handed to miles and the Telegram is withheld,
    # so something has to notice when that path does NOT work -- otherwise
    # delegation becomes a way of losing failures quietly, which is strictly
    # worse than the daily message it replaced. This reports only repairs that
    # were given up on or closed without verifying; one in flight is not news.
    "$PY" "$LIB/jobs/autofix.py" --escalations > "$STATE/autofix-escalations.log" 2>&1
    ;;
  suites)
    # Every test suite, each in its own pytest process.
    #
    # WHY HERE AND NOT IN CI. `.gitignore` excludes `.datacore/modules/*/`, so a
    # checkout of the main repo contains no modules and CI cannot run their
    # tests at all. Each module is its own GitHub repo -- datacore-comms,
    # datacore-nightshift, and so on -- and as of 2026-09-19 not one of them has
    # a workflow. That is the whole reason 295 test files were gated by nothing:
    # not cost, not a decision, just no CI anywhere they live.
    #
    # A nightly run here covers all of them today, on the machine that has them.
    # Per-repo workflows are still the durable answer and would make this
    # redundant, which is the point.
    # WRITTEN ATOMICALLY. This run takes about ten minutes and job_verify reads
    # the artifact hourly, so redirecting straight into the final path meant the
    # verifier could read it mid-write. It did, on 2026-09-20: the last line was
    # "20 suite(s), each in its own pytest process" -- the header -- and the
    # contract failed and paged, for a run that was proceeding normally and
    # finished green. A partial artifact is not a result; nothing should be able
    # to read one.
    tmp="$STATE/suite-audit.log.partial"
    "$PY" "$LIB/suite_audit.py" --jobs 3 > "$tmp" 2>&1
    rc=$?
    mv -f "$tmp" "$STATE/suite-audit.log"
    ( exit $rc )
    ;;
  *)
    echo "usage: audit_trio_run.sh {config|canary-run|canary-check|drills|escalations|suites}" >&2
    exit 2
    ;;
esac
rc=$?
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) audit-trio ${1} rc=$rc" >> "$STATE/audit-trio.log"
exit $rc
