#!/usr/bin/env bash
# Run job_verify and make sure a failure actually REACHES a human.
#
# Why this exists: job_verify's --alert telegram needs WINSTON_BOT_TOKEN /
# WINSTON_CHAT_ID in its environment. The workstation does not have them, so on
# that machine --alert telegram degrades to "logged only" -- the failure is
# detected and then dies in a local file nobody reads. Detected-but-undelivered
# is still silent, which is the whole failure class this tooling exists to
# close.
#
# Rather than copy the bot credentials onto a second machine (more copies of a
# secret, for no gain), this relays the failure text over the SSH channel that
# already exists to the always-on host, and lets THAT host -- which already
# holds the credentials -- do the sending.
#
# Usage:  job_verify_notify.sh --machine mac [--manifest PATH] [--relay HOST]
#
# Exit code is job_verify's own, so a scheduler still sees pass/fail.

set -uo pipefail

# Unset: the roster's always-on machine (roles.always_on), resolved below.
RELAY_HOST="${JOB_VERIFY_RELAY_HOST:-}"
RUNNER="${JOB_VERIFY_RUNNER:-$HOME/.datacore/v2-runner}"
LOG="${JOB_VERIFY_LOG:-$HOME/.datacore/state/job_verify.log}"
ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --relay) RELAY_HOST="$2"; shift 2 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

mkdir -p "$(dirname "$LOG")"

# --alert log, never telegram: this machine cannot send, and asking it to try
# only produces a misleading "telegram unavailable" line.
# Cron has a minimal PATH, so the interpreter is resolved explicitly rather
# than inherited. /usr/bin/python3 on macOS has no PyYAML -- using it makes
# every run fail with ModuleNotFoundError, which is a false alarm that looks
# exactly like a real one. Prefer an interpreter that can actually import the
# dependencies, and say so loudly if none can.
PY_BIN="${JOB_VERIFY_PYTHON:-}"
if [ -z "$PY_BIN" ]; then
  for c in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$HOME/.pyenv/shims/python3" python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import yaml' >/dev/null 2>&1; then
      PY_BIN="$c"; break
    fi
  done
fi
if [ -z "$PY_BIN" ]; then
  printf 'FATAL: no python3 with PyYAML found; job_verify cannot run\n' >> "$LOG"
  exit 2
fi
# The relay is the install's own always-on host from its roster -- never a
# host of ours written here (INS-3). Empty: relay delivery reports undelivered.
[ -n "$RELAY_HOST" ] || RELAY_HOST="$("$PY_BIN" "$RUNNER/.datacore/lib/jobs/manifest.py" role-ssh always_on 2>/dev/null | head -1)"

PENDING="$(mktemp -t jobcheck-pending.XXXXXX)"
trap 'rm -f "$PENDING"' EXIT

OUT="$(DATACORE_V2=1 DATACORE_ROOT="${DATACORE_ROOT:-$HOME/Data}" \
  "$PY_BIN" "$RUNNER/.datacore/lib/jobcheck.py" run "${ARGS[@]}" --alert log --pending-alerts "$PENDING" 2>&1)"
RC=$?

{ printf '=== %s ===\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"; printf '%s\n' "$OUT"; } >> "$LOG"

# Delivery. Two routes, because hosts differ in what they have:
#   relay  -- ssh to a host that holds the credentials (workstation: no creds
#             of its own, and copying secrets to a second machine buys nothing)
#   direct -- POST to Telegram using this host's own credentials (agent hosts:
#             they already have them, and cannot resolve the relay alias)
# Direct is tried when a credentials file is configured; relay otherwise.
# Whichever is used, a failure to DELIVER is recorded as undelivered (MSG-10):
# one JSON line in ~/.datacore/state/undelivered-alerts.jsonl, which the
# morning sweep reads -- not only "RELAY FAILED" in a local log nobody reads.
TG_FORMAT="$RUNNER/.datacore/modules/telegram/lib/tg_format.py"
[ -f "$TG_FORMAT" ] || TG_FORMAT="$RUNNER/.datacore/lib/tg_format.py"
ALERT_FILTER="$RUNNER/.datacore/modules/dev/lib/job_verify_alert_filter.py"
[ -f "$ALERT_FILTER" ] || ALERT_FILTER="$RUNNER/.datacore/lib/job_verify_alert_filter.py"

_undelivered() {  # reason, text
  printf 'RELAY FAILED: %s\n' "$1" >> "$LOG"
  printf '%s\n' "$2" | "$PY_BIN" "$TG_FORMAT" --undelivered job_verify_notify "$1" \
    >/dev/null 2>&1 || printf 'RELAY FAILED: and the failure could not be recorded as undelivered\n' >> "$LOG"
  return 1
}

_deliver() {
  local msg="$1"
  if [ -n "${JOB_VERIFY_ENV_FILE:-}" ] && [ -r "${JOB_VERIFY_ENV_FILE}" ]; then
    # The shared env carries ALERT_CHAT_ID (The Firm group). Host env files
    # such as nightshift.env do not.
    # shellcheck disable=SC1090
    set -a; [ -r "${DATACORE_ROOT:-$HOME/Data}/.datacore/env/.env" ] && . "${DATACORE_ROOT:-$HOME/Data}/.datacore/env/.env"
    . "${JOB_VERIFY_ENV_FILE}"; set +a
    # Errors go ONLY to The Firm group (MSG-1): no fallback to TELEGRAM_CHAT_ID /
    # WINSTON_CHAT_ID, an agent's 1:1 chat with the owner, where an error landed
    # on 2026-09-25 because ALERT_CHAT_ID was unset. The one sender
    # (tg_format.deliver) holds that rule, takes HTTP 200 as the only proof of
    # delivery and records what it could not deliver; this only logs it.
    local why
    why="$(printf '%s' "$msg" | "$PY_BIN" "$TG_FORMAT" --deliver job_verify_notify 2>&1 >/dev/null)" && return 0
    printf 'RELAY FAILED: direct telegram send failed (%s)\n' "${why:-no reason given}" >> "$LOG"
    return 1
  fi
  # Paths are the RELAY HOST's, expanded by its shell: winston runs as a
  # normal user with Data under $HOME. The previous /root/Data and
  # /root/.datacore paths were a stale fact about a host that no longer runs
  # as root -- "Permission denied" on every relay since, so every alert from
  # this workstation was "logged only" and nobody was reading the log. Found
  # 2026-09-03. Since 2026-09-05 winston_send.py loads its own environment
  # (cos_env.py: cos.env -> .env -> local.env, later wins); WINSTON_BOT_TOKEN
  # lives only in local.env, so sourcing cos.env here would find nothing.
  # winston_send --alert records its own delivery failures on the relay host.
  [ -n "$RELAY_HOST" ] || { _undelivered "no relay host: set roles.always_on in .datacore/registry/infrastructure.yaml or JOB_VERIFY_RELAY_HOST" "$msg"; return 1; }
  printf '%s\n' "$msg" | ssh -o ConnectTimeout=15 -o BatchMode=yes "$RELAY_HOST" \
    'PYTHONPATH=~/Data/.datacore/modules/chief-of-staff python3 -m cos send --alert' \
    >>"$LOG" 2>&1 && return 0
  _undelivered "could not deliver via $RELAY_HOST" "$msg"; return 1
}

# RELAY WHAT job_verify DECIDED, NOT WHATEVER IT PRINTED. This used to relay
# the whole output on any non-zero exit, so "alert withheld", "delegated ...;
# operator not alerted" and "alert suppressed" all reached the phone anyway --
# one mac-suite-audit failure, eleven times between 03:35 and 07:07 on
# 2026-09-22, every copy marked withheld. The filter keeps the blocks whose
# decision line is `alert:` (the operator is the reader) and anything that is
# not job_verify's own vocabulary (the verifier itself failing).
if [ "$RC" -ne 0 ] && [ -n "$OUT" ]; then
  RELAY="$(printf '%s\n' "$OUT" | "$PY_BIN" "$ALERT_FILTER")"
  if [ -z "$RELAY" ]; then
    printf 'relay: nothing operator-facing in this run (withheld / delegated / suppressed only)\n' >> "$LOG"
  else
    MSG="$(printf 'job_verify FAILED on %s:\n%s' "$(hostname -s)" "$RELAY")"
    # The formatting skill's rules and one phone screen (tg_format.py, MSG-4):
    # the first failures, then a pointer to this run in the log. Ten failing
    # jobs were a 40-line message. If the formatter fails, send as-is.
    FMT="$(printf '%s\n' "$MSG" | "$PY_BIN" "$TG_FORMAT" --fit \
      --more "$LOG on $(hostname -s)" 2>/dev/null)"
    [ -n "$FMT" ] && MSG="$FMT"
    if _deliver "$MSG"; then
      if [ -s "$PENDING" ]; then
        "$PY_BIN" "$RUNNER/.datacore/lib/jobcheck.py" ack-alerts "$PENDING" >/dev/null 2>&1 || true
      fi
      printf '%s\n' "$MSG" | "$PY_BIN" "$TG_FORMAT" --sent job_verify_notify \
        >/dev/null 2>&1 || true
    fi
  fi
fi

exit "$RC"
