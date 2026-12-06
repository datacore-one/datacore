#!/usr/bin/env python3
"""Keep NotebookLM auth alive on the servers that generate podcasts.

WHY THIS EXISTS. `nlm` authenticates by extracting cookies from a locally
signed-in browser. Winston and nightshift have no browser, so they can never
refresh their own credential — they can only be handed one. Nothing handed
them one between 2026-07-14 and 2026-08-16, so both quietly aged out and the
research podcast stopped being produced. Nobody noticed for six days because
the pipeline treated "no podcast" as a best-effort skip.

So: the Mac is the only place a refresh can happen, and the servers are
downstream copies. That is not a workaround, it is the actual shape of the
dependency, and this script makes it explicit and scheduled instead of
remembered.

    nlm_auth_sync.py check          # is auth alive here and on each host?
    nlm_auth_sync.py sync           # refresh locally, verify, push, verify again
    nlm_auth_sync.py sync --hosts winston

THREE-STATE REPORTING. Every host reports ok / FAIL / n-a. "Could not tell"
is never rendered as "fine" — an unreachable host is `n-a`, not a pass. The
whole failure being repaired here is a broken thing that looked healthy.

VERIFY, DON'T ASSUME. A copied file proves nothing: the credential may be
expired at the moment it is copied. Both the local refresh and every remote
push are confirmed with a live `notebook list` call, because the only
evidence that auth works is auth working.

NEVER PRINTS THE CREDENTIAL. ~/.nlm/env holds cookies and an auth token.
Identity is shown as a truncated sha256, per the credential-audit convention.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ENV = Path.home() / ".nlm" / "env"
DEFAULT_HOSTS = ("winston", "nightshift")
# `nlm auth` drives a headless browser and `notebook list` is a network round
# trip; both are slow enough that a short timeout reads as a failure.
AUTH_TIMEOUT = 240
LIST_TIMEOUT = 120


def fingerprint(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except OSError:
        return "(absent)"


def _run(cmd: list[str], timeout: int) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as exc:
        return 127, str(exc)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ssh runs a non-login shell. The servers install nlm to /usr/local/bin (on the
# default PATH); the Mac installs to ~/go/bin (not on a minimal PATH). Resolve
# at call time on the remote rather than hardcoding either location.
REMOTE_NLM = "$(command -v nlm || echo $HOME/go/bin/nlm)"


def _nlm_bin() -> str | None:
    """Absolute path to the `nlm` binary, or None if it is genuinely absent.

    `shutil.which("nlm")` alone is wrong here. nlm is a Go binary installed to
    ~/go/bin, which is on an interactive shell's PATH but NOT on the minimal
    PATH launchd/cron hands a scheduled job. So this script ran by hand said
    "installed" and the same script run on schedule said "nlm is not installed
    on this machine" -- and, believing that, never refreshed the credential.
    The podcast pipeline then produced nothing from 2026-08-30 onward while the
    binary sat in ~/go/bin the whole time (verified 2026-09-02).

    Order: $NLM override, then PATH, then the known install location -- the
    same precedence nlm_audio_retry.sh already uses.
    """
    override = os.environ.get("NLM")
    if override and os.access(override, os.X_OK):
        return override
    found = shutil.which("nlm")
    if found:
        return found
    fallback = os.path.expanduser("~/go/bin/nlm")
    return fallback if os.access(fallback, os.X_OK) else None


def _list_ok(output: str) -> bool:
    """A real listing has the header row. An auth failure prints prose.

    Checking the exit code alone is not enough: nlm exits 0 while printing
    'launching browser to login...' when the credential is dead, which is
    precisely how a broken host passed for a month.
    """
    return "ID\tTITLE" in output or "no notebooks" in output.lower()


def check_local() -> bool:
    code, out = _run([_nlm_bin() or "nlm", "notebook", "list"], LIST_TIMEOUT)
    ok = code == 0 and _list_ok(out)
    print(f"  mac          {'ok' if ok else 'FAIL'}   auth {fingerprint(ENV)}")
    if not ok:
        print(f"               {out.strip().splitlines()[-1][:100] if out.strip() else 'no output'}")
    return ok


def check_host(host: str) -> str:
    """Returns 'ok' | 'FAIL' | 'n-a' (unreachable — NOT a pass)."""
    code, _ = _run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                    host, "true"], 20)
    if code != 0:
        print(f"  {host:12} n-a    unreachable — status unknown, NOT assumed healthy")
        return "n-a"
    code, out = _run(["ssh", host, REMOTE_NLM + " notebook list"], LIST_TIMEOUT)
    ok = code == 0 and _list_ok(out)
    print(f"  {host:12} {'ok' if ok else 'FAIL'}")
    return "ok" if ok else "FAIL"


BROWSERS = ("Google Chrome", "Brave Browser", "Chromium")


def browser_holding_profile() -> str | None:
    """The browser whose running instance owns the profile `nlm auth` reads.

    `nlm auth` drives a headless browser against a profile directory the
    running browser has locked, and fails with `net::ERR_ABORTED`. On a laptop
    the browser is open most of the working day, so the hourly refresh reported
    FAILED most of the working day -- about a credential that was still valid.
    """
    if not shutil.which("pgrep"):
        return None
    for name in BROWSERS:
        try:
            if subprocess.run(["pgrep", "-x", name], capture_output=True, timeout=10).returncode == 0:
                return name
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def refresh_local() -> str:
    """Re-extract cookies from the local browser, then prove it worked.

    Returns 'refreshed', 'deferred' (could not re-extract, but the credential
    in hand still works) or 'failed' (no usable credential).
    """
    print("  refreshing from browser cookies…")
    before = fingerprint(ENV)
    # NAME THE PROFILE. `nlm auth` with no profile uses NLM_BROWSER_PROFILE from
    # ~/.nlm/env, and nlm writes whatever profile it was last given back into
    # that file. nlm v0.1.1 reads a bare word after `auth` as a profile name, so
    # a single `nlm auth status` -- meant as a status query -- stored "status"
    # as the browser profile. Every hourly refresh after that ran against a
    # profile that does not exist: 42 refreshes on "Default", then 231 in a row
    # on "status", each exiting 3, and winston and nightshift aged out, so the
    # research podcast produced no notebook night after night (found
    # 2026-09-17). Passing the profile explicitly also writes it back, so the
    # first successful run repairs the stored value.
    profile = os.environ.get("NLM_SYNC_BROWSER_PROFILE") or "Default"
    code, out = _run([_nlm_bin() or "nlm", "auth", profile], AUTH_TIMEOUT)
    if code != 0:
        holder = browser_holding_profile()
        if holder and check_local():
            print(f"  DEFERRED: {holder} is running and owns profile {profile!r}, so the "
                  f"cookies cannot be re-extracted now — the credential in hand still works")
            return "deferred"
        print(f"  FAILED: nlm auth exited {code} (browser profile {profile!r})"
              + (f"; {holder} is running and owns that profile" if holder else ""))
        # The usual cause is no browser profile holding notebook.google.com
        # cookies — i.e. sign in to NotebookLM in Chrome or Brave first.
        for line in out.strip().splitlines()[-4:]:
            print(f"    {line[:110]}")
        return "failed"
    if not check_local():
        print("  FAILED: nlm auth reported success but the credential does not work")
        return "failed"
    print(f"  refreshed    {before} -> {fingerprint(ENV)}")
    return "refreshed"


def push(host: str) -> str:
    code, out = _run(["scp", "-q", str(ENV), f"{host}:/tmp/.nlm-env-new"], 60)
    if code != 0:
        print(f"  {host:12} FAIL   copy failed: {out.strip()[:90]}")
        return "FAIL"
    # Back up, install, then verify with a live call before calling it done.
    cmd = ("mkdir -p ~/.nlm && cp ~/.nlm/env ~/.nlm/env.bak 2>/dev/null; "
           "mv /tmp/.nlm-env-new ~/.nlm/env && chmod 600 ~/.nlm/env")
    code, out = _run(["ssh", host, cmd], 60)
    if code != 0:
        print(f"  {host:12} FAIL   install failed: {out.strip()[:90]}")
        return "FAIL"
    code, out = _run(["ssh", host, REMOTE_NLM + " notebook list"], LIST_TIMEOUT)
    ok = code == 0 and _list_ok(out)
    print(f"  {host:12} {'ok' if ok else 'FAIL'}   {'verified live' if ok else out.strip()[:80]}")
    return "ok" if ok else "FAIL"


# ── Gemini Notebook (notebooklm-py) login, the client that can make audio ──
# Winston builds the morning podcasts with notebooklm-py inside his k3s pod
# (owner, 2026-12-06). Like nlm, its login can only be made in a browser on the
# Mac, so the Mac hands him a copy: verified here first, streamed straight into
# his volume (never a temp file on the host, never printed), verified there.
NB_STATE = Path.home() / ".notebooklm" / "profiles" / "default" / "storage_state.json"
NB_LOCAL = Path.home() / ".local/share/notebooklm-venv/bin/notebooklm"
NB_HOSTS = {  # host -> how to run a command where the agent lives
    "winston": "sudo -n k3s kubectl -n firm exec -i deploy/winston -c cron --",
}
NB_REMOTE_BIN = "$HOME/.local/share/notebooklm-venv/bin/notebooklm"
NB_REMOTE_DIR = "$HOME/.notebooklm/profiles/default"


def _run_input(cmd: list[str], data: bytes, timeout: int) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return r.returncode, (r.stdout + r.stderr).decode(errors="replace")


def _nb_status_ok(output: str) -> bool:
    return '"status": "ok"' in output


def _nb_local_ok() -> bool:
    nb = shutil.which("notebooklm") or (str(NB_LOCAL) if NB_LOCAL.exists() else None)
    if not nb or not NB_STATE.exists():
        return False
    code, out = _run([nb, "auth", "check", "--test", "--json"], LIST_TIMEOUT)
    return code == 0 and _nb_status_ok(out)


def push_notebooklm(host: str) -> str:
    """Hand HOST the Mac's notebooklm-py login. ok / FAIL, never the value."""
    exec_prefix = NB_HOSTS.get(host)
    if not exec_prefix:
        print(f"  {host:12} n-a    no notebooklm install route for this host")
        return "n-a"
    if not _nb_local_ok():
        print(f"  {host:12} FAIL   the Mac's Gemini Notebook login does not work: "
              "run `notebooklm login --browser chrome`; nothing pushed")
        return "FAIL"
    install = (f"mkdir -p {NB_REMOTE_DIR} && chmod -R go-rwx $HOME/.notebooklm && umask 077 && "
               f"cat > {NB_REMOTE_DIR}/storage_state.json.new && "
               f"(cp -p {NB_REMOTE_DIR}/storage_state.json {NB_REMOTE_DIR}/storage_state.json.bak 2>/dev/null; true) && "
               f"mv {NB_REMOTE_DIR}/storage_state.json.new {NB_REMOTE_DIR}/storage_state.json && "
               f"chmod 600 {NB_REMOTE_DIR}/storage_state.json")
    code, out = _run_input(["ssh", "-o", "BatchMode=yes", host,
                            f"{exec_prefix} sh -c '{install}'"], NB_STATE.read_bytes(), 60)
    if code != 0:
        print(f"  {host:12} FAIL   install failed (exit {code})")
        return "FAIL"
    code, out = _run(["ssh", "-o", "BatchMode=yes", host,
                      f"{exec_prefix} sh -c 'cd $HOME && {NB_REMOTE_BIN} auth check --test --json'"],
                     LIST_TIMEOUT)
    ok = code == 0 and _nb_status_ok(out)
    print(f"  {host:12} {'ok' if ok else 'FAIL'}   notebooklm login "
          f"{'verified live' if ok else 'pushed but its live check failed'} ({fingerprint(NB_STATE)})")
    return "ok" if ok else "FAIL"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("op", choices=["check", "sync", "sync-notebooklm"])
    ap.add_argument("--hosts", default=",".join(DEFAULT_HOSTS))
    a = ap.parse_args()
    hosts = [h.strip() for h in a.hosts.split(",") if h.strip()]

    # The notebooklm-py login goes first and on its own: the legacy nlm below
    # cannot make audio any more, and its failures must not stop the client that can.
    nb_bad = []
    if a.op in ("sync", "sync-notebooklm"):
        print("notebooklm login sync\n")
        nb_bad = [h for h in hosts if h in NB_HOSTS and push_notebooklm(h) != "ok"]
        print()
        if a.op == "sync-notebooklm":
            return 1 if nb_bad else 0

    if not _nlm_bin():
        print("nlm is not installed on this machine — cannot refresh or verify")
        return 2

    if a.op == "check":
        print("nlm auth status\n")
        results = [check_local()] + [check_host(h) == "ok" for h in hosts]
        print()
        return 0 if all(results) else 1

    print("nlm auth sync\n")
    if not ENV.exists():
        print(f"  no credential at {ENV} — run `nlm auth` once by hand first")
        return 2
    if refresh_local() == "failed":
        # Without a good local credential there is nothing worth pushing;
        # copying a dead one would overwrite whatever still works remotely.
        print("\n  ABORTED: not pushing an unverified credential to any host")
        return 1
    print()
    states = [push(h) for h in hosts]
    print()
    bad = [h for h, s in zip(hosts, states) if s != "ok"]
    bad += [f"{h} (notebooklm)" for h in nb_bad]
    if bad:
        print(f"  {len(bad)} host(s) NOT healthy: {', '.join(bad)}")
        return 1
    print(f"  all {len(hosts)} host(s) verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
