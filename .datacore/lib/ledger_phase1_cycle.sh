#!/bin/bash
# The hourly cycle, on every host.
#   sync    each space on the task ledger: its writers' own files, then one merge and push
#   print   org/next_actions.org, from the task ledger
# A space without a task ledger is only converged (git transport). The name and
# the status file are from the old ledger's Phase 1; jobs on three hosts read them.
set -uo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/runtime_shell.sh" || exit 2
finish() {
  local result="$1" why="${2:-}"
  local label=FAIL
  [ "$result" -eq 0 ] && label=OK
  printf "%s phase1-cycle %s rc=%s%s\n" "$label" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$result" "${why:+ ($why)}" > "$STATE/phase1-cycle-status.txt" || return 2
  return "$result"
}
# A runtime that cannot start must still WRITE its status. This used to exit
# before `finish` existed, leaving yesterday's status in place, so the contract
# could only ever report the artifact as "stale" -- never the cause. On
# 2026-09-16 fourteen consecutive runs died on "no usable Python" while the mac
# was awake and on battery, and all the alerts said was the file's age.
# runtime_shell sets and creates $STATE before it probes for a Python, so the
# status can be written even when no interpreter is found.
datacore_runtime_init
rc=$?
if [ "$rc" -ne 0 ]; then
  # (Not `if ! datacore_runtime_init; then rc=$?` -- inside that branch $? is
  # the status of `!` itself, so every failure would be written as OK.)
  STATE="${STATE:-${DATACORE_STATE:-$HOME/.datacore/state}}"
  mkdir -p -- "$STATE" 2>/dev/null
  finish "$rc" "runtime init failed: no usable Python with PyYAML and org-workspace"
  exit "$rc"
fi
cd "$DATACORE_ROOT" || exit 2

# ONE CYCLE AT A TIME. Two callers now run this on a laptop: the hourly schedule
# and the visitor join that fires on wake (visitor_join.py, 2026-09-21), and a
# person can always run it by hand while cron does. Converge takes its own
# transport lock, but ingest and project do not, and two ingests reading the
# same org edit is the kind of overlap that stays invisible until the day it
# writes a fact twice.
#
# mkdir is atomic on every POSIX filesystem and flock(1) does not exist on
# macOS. The lock names its owner so a cycle that was KILLED does not block the
# next one forever: a lock whose process is gone is broken, not honoured.
# Losing the race is not a failure -- the other cycle is doing this work -- so
# the status file is left exactly as that cycle will write it.
LOCK="$STATE/phase1-cycle.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  owner="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
    echo "another phase-1 cycle is running (pid $owner); leaving it to finish"
    exit 0
  fi
  echo "breaking a stale cycle lock (pid ${owner:-unknown} is gone)"
  rm -rf "$LOCK"
  mkdir "$LOCK" 2>/dev/null || { echo "could not take the cycle lock"; exit 0; }
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT
echo "=== $(date -u '+%F %H:%MZ') phase-1 cycle ==="
# Only directories that carry a ledger are spaces; archives and stray checkouts
# under the root are not.
# OFFLINE IS A CONDITION, NOT A FAILURE (SYN-7, DIP-0051).
offline_only() {
  # Check both stdout log and sync-attention.txt (gitsync suppresses repeat stdout lines).
  local log="$1" name="$2"
  grep -qE '^OFFLINE |fetch failed \(offline\?\)' "$log" 2>/dev/null && return 0
  # Repeat offline runs suppress stdout (or emit only NOTE lines); match literally in sync-attention.txt.
  if ! grep -qE '^(BLOCKED|REFUSED|UNREACHABLE|CONFLICT) ' "$log" 2>/dev/null; then
    [ -f "$STATE/sync-attention.txt" ] && awk -v p="OFFLINE ${name}:" 'index($0, p) == 1 { found=1; exit } END { exit !found }' "$STATE/sync-attention.txt" && return 0
  fi
  return 1
}
converge_reason() {
  local log="$1" name="$2" r
  r="$(grep -E '^(BLOCKED|REFUSED|UNREACHABLE|OFFLINE|CONFLICT) ' "$log" 2>/dev/null | head -1)"
  if [ -z "$r" ] && [ -f "$STATE/sync-attention.txt" ]; then
    r="$(awk -v n="${name}:" '($1 == "BLOCKED" || $1 == "REFUSED" || $1 == "UNREACHABLE" || $1 == "OFFLINE") && $2 == n { print; exit }' "$STATE/sync-attention.txt" 2>/dev/null)"
  fi
  [ -n "$r" ] || r="$(grep -v '^[[:space:]]*$' "$log" 2>/dev/null | tail -1)"
  printf '%s' "${r:-no output}"
}
FAILED_SPACES=" "
converge_one() {
  # converge_one <space dir>: 0 converged or offline, 1 failed (and recorded).
  local d="$1" name log
  name="$(basename "$d")"
  log="$STATE/phase1-converge-$name.log"
  if "$PY" "$LIB/gitsync.py" run --root "$DATACORE_ROOT" --repo "$name" > "$log" 2>&1; then
    rm -f "$STATE/phase1-converge-$name.failed"
    if offline_only "$log" "$name"; then
      echo "converge $name: offline; this host will receive it when the network returns"
      offline=$((offline + 1))
    fi
    return 0
  fi
  if offline_only "$log" "$name"; then
    echo "converge $name: offline; this host will receive it when the network returns"
    offline=$((offline + 1))
    return 0
  fi
  if grep -qE '"went_through": true|^CONFLICT ' "$log" 2>/dev/null; then
    rm -f "$STATE/phase1-converge-$name.failed"
    echo "converge $name: went through; waiting for a person: $(converge_reason "$log" "$name")"
    return 0
  fi
  echo "converge $name: FAILED: $(converge_reason "$log" "$name") (skipping this space; see $log)"
  converge_reason "$log" "$name" > "$STATE/phase1-converge-$name.failed"
  FAILED_SPACES="$FAILED_SPACES$name "
  rc=1
  return 1
}
switched() { [ "$(cat "$1/.datacore/ledger-phase" 2>/dev/null | tr -d '[:space:]')" = "taskledger" ]; }
sync_switched() {
  # A space on the task ledger (phase E): each writer that changed here commits its own file, then one
  # merge and push (taskledger.py cycle). Refused off main or with unpushed work beside the ledger.
  local d="$1" name log
  name="$(basename "$d")"
  log="$STATE/phase1-converge-$name.log"
  if "$PY" "$LIB/taskledger.py" --space "$d" cycle > "$log" 2>&1; then
    rm -f "$STATE/phase1-converge-$name.failed"
    grep '^WARNING: ' "$log" | sed "s/^/sync $name: /" || true  # also kept in the space's own log
    return 0
  fi
  echo "sync $name: FAILED (task ledger): $(grep -v '^[[:space:]]*$' "$log" | tail -3 | tr '\n' ' ') (see $log)"
  tail -3 "$log" > "$STATE/phase1-converge-$name.failed"
  FAILED_SPACES="$FAILED_SPACES$name "
  rc=1
  return 1
}
rc=0
offline=0
SWITCHED=()
# A link to a space (`4-firm -> 3-firm`, left by a rename) is not a second
# space: its target is reached under its own name, and the projector refuses
# links, so listing it failed every cycle with nothing stuck.
for d in "$DATACORE_ROOT"/[0-9]*-*; do
  [ -L "$d" ] && continue
  if switched "$d"; then
    [ -d "$d/.git" ] || continue
    sync_switched "$d"
    SWITCHED+=("$d")
    continue
  fi
  [ -d "$d/.datacore/events" ] && [ -d "$d/.git" ] || continue
  converge_one "$d"
done
failed_now() { case "$FAILED_SPACES" in *" $1 "*) return 0;; esac; return 1; }
# A switched space is printed by the task ledger: no ingest, no second publish (the print changes nothing).
for s in ${SWITCHED[@]+"${SWITCHED[@]}"}; do  # bash 3.2 with set -u: an empty array is unbound
  name=$(basename "$s")
  if failed_now "$name"; then echo "print $name: skipped, its sync failed"; continue; fi
  "$PY" "$LIB/ledger_project_org.py" --space "$name" 2>&1 | grep -v "authored"
  [ "${PIPESTATUS[0]}" -eq 0 ] || rc=${PIPESTATUS[0]}
done
[ "$offline" -gt 0 ] && echo "offline space(s) this cycle: $offline"
why=""
if [ "$FAILED_SPACES" != " " ]; then
  echo "sync failed for:$FAILED_SPACES- the other spaces ran"
  why="sync failed:${FAILED_SPACES% }"
fi
finish "$rc" "$why"
exit $?
