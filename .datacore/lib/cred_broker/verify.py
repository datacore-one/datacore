"""Provider liveness verifiers for credentials (ok / FAIL / n-a)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json as _json
import os
import secrets as _secrets
import shutil as _sh
import subprocess
import tempfile
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from secret_http import urlopen as _default_urlopen

from .env_stores import _read_var, _vars_in
from .resolve import CredentialNotIndexed, CredentialUnresolvable

VERIFIERS = {
    "TELEGRAM_BOT_TOKEN": ("https://api.telegram.org/bot{v}/getMe", None, '"ok":true'),
    "WINSTON_BOT_TOKEN": ("https://api.telegram.org/bot{v}/getMe", None, '"ok":true'),
    "REDALERT_BOT_TOKEN": ("https://api.telegram.org/bot{v}/getMe", None, '"ok":true'),
    "OPENROUTER_API_KEY": ("https://openrouter.ai/api/v1/key", "Bearer {v}", "data"),
    "ANTHROPIC_API_KEY": ("https://api.anthropic.com/v1/models", "x-api-key: {v}", "data"),
    "OPENAI_API_KEY": ("https://api.openai.com/v1/models", "Bearer {v}", "data"),
    "READWISE_ACCESS_TOKEN": ("https://readwise.io/api/v2/auth/", "Token {v}", None),
    "OURA_PERSONAL_ACCESS_TOKEN": (
        "https://api.ouraring.com/v2/usercollection/personal_info", "Bearer {v}", None,
    ),
    "GH_TOKEN": ("https://api.github.com/user", "Bearer {v}", "login"),
    "PLUR_X_BEARER_TOKEN": ("https://api.twitter.com/2/users/by/username/plur_ai", "Bearer {v}", "data"),
    "PLUR_X_OAUTH2_ACCESS_TOKEN": ("https://api.twitter.com/2/users/me", "Bearer {v}", "data"),
    "JSSR_X_BEARER_TOKEN": ("https://api.twitter.com/2/users/me", "Bearer {v}", "data"),
    "CLAUDE_CODE_OAUTH_TOKEN": ("__cli__", None, None),
    "DO_API_TOKEN": ("https://api.digitalocean.com/v2/account", "Bearer {v}", "account"),
    "DO_TOKEN_DATAFUND": ("https://api.digitalocean.com/v2/account", "Bearer {v}", "account"),
    "XAI_API_KEY": ("https://api.x.ai/v1/api-key", "Bearer {v}", None),
    "DEVTO_API_KEY": ("https://dev.to/api/articles/me?per_page=1", "api-key: {v}", None),
    "ETSY_API_KEY": (
        "https://openapi.etsy.com/v3/application/openapi-ping", "x-api-key: {v}", "application_id",
    ),
    "ETHERSCAN_API_KEY": (
        "https://api.etherscan.io/v2/api?chainid=1&module=stats&action=ethsupply&apikey={v}",
        None, '"status":"1"',
    ),
    "NOTION_API_KEY": (
        "https://api.notion.com/v1/users/me",
        ("Bearer {v}", "Notion-Version: 2022-06-28"), "object",
    ),
}

OAUTH1_SETS = {
    "PLUR_X_ACCESS_TOKEN": (
        "PLUR_X_API_KEY", "PLUR_X_API_SECRET", "PLUR_X_ACCESS_TOKEN", "PLUR_X_ACCESS_TOKEN_SECRET",
    ),
    "X_ACCESS_TOKEN": (
        "X_CONSUMER_KEY", "X_CONSUMER_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET",
    ),
    "FDS_X_ACCESS_TOKEN": (
        "FDS_X_API_KEY", "FDS_X_API_SECRET", "FDS_X_ACCESS_TOKEN", "FDS_X_ACCESS_TOKEN_SECRET",
    ),
    "JSSR_X_ACCESS_TOKEN": (
        "JSSR_X_API_KEY", "JSSR_X_API_SECRET", "JSSR_X_ACCESS_TOKEN", "JSSR_X_ACCESS_TOKEN_SECRET",
    ),
}

NO_PROBE = {
    "GEMINI_API_KEY": "no free introspection endpoint; every call bills",
    "PERPLEXITY_API_KEY": "no free introspection endpoint",
    "SERPAPI_API_KEY": "quota-metered; a probe consumes a search",
    "GAMMA_API_KEY": "no public introspection endpoint",
    "EXA_API_KEY": "search is POST-only and metered; a probe consumes quota",
    "TELEGRAM_CHAT_ID": "an identifier, not a secret — nothing to authenticate",
    "WINSTON_CHAT_ID": "an identifier, not a secret",
    "GATE_API_KEY": "trading API — HMAC-signed; will not probe an order-capable key on a timer",
    "GATE_API_KEY_2": "trading API — HMAC-signed; will not probe an order-capable key on a timer",
    "POSTHOG_API_KEY": "host is region-specific (us/eu/self-hosted); declare api_base on the entry to enable",
    "GITEA_TOKEN": "self-hosted; declare api_base on the entry and _entry_verifier will probe it",
    "GITLAB_TOKEN": "self-hosted; declare api_base (https only) on the entry and _entry_verifier will probe /api/v4/user",
    "GITLAB_CLIENT_SECRET": "OAuth app secret — verifying it requires a full authorization-code exchange with a user present",
    "COINGECKO_API_KEY": "demo and pro tiers take different auth params; probing the wrong one reports a good key dead",
    "COINGLASS_API_KEY": "no free introspection endpoint; every call is metered",
    "CREATOMATE_API_KEY": "render API — the cheapest authenticated call creates a render",
    "LATE_API_KEY": "no read-only introspection endpoint published",
    "APIFRAME_API_KEY": "image-generation proxy; authenticated calls are billed per job",
    "SEPOLIA_RPC_URL": "an endpoint URL; reachability is not authentication",
    "DATA_ESCROW_ADDRESS_SEPOLIA": "a contract address, public by construction — nothing to authenticate",
    "SELLER_PRIVATE_KEY": "a wallet key; proving control means signing, and signing on a timer is not free of consequence",
    "BUYER_PRIVATE_KEY": "a wallet key; see SELLER_PRIVATE_KEY",
    "WALLET_PRIVATE_KEY": "a wallet key; see SELLER_PRIVATE_KEY",
    "ENGAGEMENT_CHAT_ID": "an identifier, not a secret",
    "DO_DROPLET_ID": "an identifier, not a secret — the DO token was deleted as dead",
    "ETSY_SHOP_ID": "an identifier, not a secret — the Etsy key was deleted as dead",
    "PHONE_TOKEN": "device pairing token; no server-side introspection exists",
    "PYPI_TOKEN_PLUR_HERMES": "upload-scoped; the only call that exercises it publishes a release",
    "PYPI_TOKEN_ORG_WORKSPACE": "upload-scoped; the only call that exercises it publishes a release",
    "MIDJOURNEY_DISCORD_TOKEN": "a user session token; automated probing risks the account itself",
    "WITHINGS_ACCESS_TOKEN": "OAuth2; a probe may trigger refresh, and a check with side effects is not a check",
}


def _entry_verifier(entry: dict) -> tuple | None:
    """Build a verifier spec from index entry metadata (e.g. telegram bot, https api_base)."""
    row = entry or {}
    provider = (row.get("provider") or "").lower()
    if provider == "telegram" and (row.get("type") or "").lower() == "bot_token":
        return ("https://api.telegram.org/bot{v}/getMe", None, '"ok":true')
    base = row.get("api_base")
    if not base or not str(base).lower().startswith("https://"):
        return None
    if provider == "gitea":
        return (base.rstrip("/") + "/api/v1/user", "token {v}", "login")
    if provider == "gitlab":
        return (base.rstrip("/") + "/api/v4/user", "Bearer {v}", "username")
    return (base.rstrip("/"), "Bearer {v}", None)


def _pe(s: object) -> str:
    return urllib.parse.quote(str(s), safe="-._~")


def _sign_oauth1_header(url: str, ck: str, cs: str, tok: str, ts: str) -> str:
    params = {
        "oauth_consumer_key": ck,
        "oauth_nonce": _secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(_time.time())),
        "oauth_token": tok,
        "oauth_version": "1.0",
    }
    norm = "&".join(f"{_pe(k)}={_pe(params[k])}" for k in sorted(params))
    base = "&".join(["GET", _pe(url), _pe(norm)])
    key = f"{_pe(cs)}&{_pe(ts)}".encode()
    params["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_pe(k)}="{_pe(v)}"' for k, v in sorted(params.items()))


def _load_oauth1_tuple(
    entry: dict, primary_var: str, value: str, resolve_fn: Callable[[str], tuple[Path, str]]
) -> tuple[dict[str, str] | None, tuple[str, str] | None]:
    names = OAUTH1_SETS[primary_var]
    try:
        path, _why = resolve_fn(entry.get("id") or primary_var)
    except (CredentialNotIndexed, CredentialUnresolvable) as e:
        return None, ("n-a", f"cannot resolve store: {e}")
    vals = {name: (value if name == primary_var else _read_var(path, name)) for name in names}
    missing = [k for k, v in vals.items() if not v]
    if missing:
        return None, ("FAIL", "incomplete OAuth1 set — missing " + ", ".join(missing))
    return vals, None


def oauth1_probe(
    entry: dict,
    primary_var: str,
    value: str,
    resolve_fn: Callable[[str], tuple[Path, str]],
    timeout: int = 25,
    urlopen_fn: Callable = _default_urlopen,
) -> tuple[str, str]:
    """Verify an X OAuth 1.0a tuple by signing GET /2/users/me."""
    vals, err = _load_oauth1_tuple(entry, primary_var, value, resolve_fn)
    if err is not None:
        return err
    ck_v, cs_v, tok_v, ts_v = OAUTH1_SETS[primary_var]
    url = "https://api.twitter.com/2/users/me"
    header = _sign_oauth1_header(url, vals[ck_v], vals[cs_v], vals[tok_v], vals[ts_v])
    try:
        req = urllib.request.Request(url, headers={"Authorization": header})
        with urlopen_fn(req, timeout=timeout) as r:
            body = r.read().decode(errors="replace")
        who = ((_json.loads(body) or {}).get("data") or {}).get("username")
        return "ok", f"OAuth1 signature accepted — @{who}" if who else "OAuth1 signature accepted"
    except urllib.error.HTTPError as e:
        return "FAIL", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return "n-a", f"probe failed: {type(e).__name__}"


def _parse_claude_probe_output(stdout: str, stderr: str) -> tuple[str, str]:
    raw = stdout or ""
    idx = raw.find('{"')
    if idx < 0:
        return "FAIL", (stderr or raw).strip()[:100] or "no output"
    try:
        d = _json.loads(raw[idx:])
    except ValueError:
        return "FAIL", raw[:100]
    return ("FAIL", str(d.get("result"))[:100]) if d.get("is_error") else ("ok", "claude -p accepted it")


def _probe_claude_cli(value: str) -> tuple[str, str]:
    if not _sh.which("claude"):
        return "n-a", "claude CLI not on PATH on this host"
    probe_env = {
        k: v for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    }
    probe_env.update({"DATACORE_HEADLESS": "1", "CLAUDE_CODE_OAUTH_TOKEN": value})
    try:
        r = subprocess.run(
            ["claude", "-p", "Reply with exactly: OK", "--output-format", "json",
             "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"],
            capture_output=True, text=True, timeout=150,
            stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir(), env=probe_env,
        )
    except Exception as e:  # noqa: BLE001
        return "n-a", f"probe failed: {type(e).__name__}"
    return _parse_claude_probe_output(r.stdout, r.stderr)


def _apply_auth_headers(req: urllib.request.Request, auth, value: str, url: str) -> None:
    req.add_header("User-Agent", "datacore-creds-doctor/1.0 (+credential liveness probe)")
    if auth:
        specs = auth if isinstance(auth, (tuple, list)) else [auth]
        for spec in specs:
            if ":" in spec.split("{")[0]:
                hdr, _, tmpl = spec.partition(":")
                req.add_header(hdr.strip(), tmpl.strip().format(v=value))
            else:
                req.add_header("Authorization", spec.format(v=value))
    if "anthropic.com" in url:
        req.add_header("anthropic-version", "2023-06-01")


def _http_probe(spec: tuple, value: str, timeout: int, urlopen_fn: Callable) -> tuple[str, str]:
    url, auth, expect = spec
    if not value:
        return "FAIL", "empty value"
    try:
        req = urllib.request.Request(url.format(v=value))
        _apply_auth_headers(req, auth, value, url)
        with urlopen_fn(req, timeout=timeout) as r:
            body = r.read(400).decode(errors="ignore")
        ok = (expect in body) if expect else True
        return ("ok", f"HTTP {r.status}") if ok else ("FAIL", f"HTTP {r.status}, unexpected body")
    except urllib.error.HTTPError as e:
        return "FAIL", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return "n-a", f"probe failed: {type(e).__name__}"


def _resolve_verify_spec(var: str, row: dict) -> tuple[tuple | None, str | None]:
    entry_spec = _entry_verifier(row)
    if var in NO_PROBE and entry_spec is None:
        return None, f"no probe by design: {NO_PROBE[var]}"
    spec = VERIFIERS.get(var) or entry_spec
    if not spec or not spec[0]:
        return None, "no verifier declared for this variable"
    return spec, None


def verify_value(
    var: str,
    value: str,
    timeout: int = 25,
    entry: dict | None = None,
    *,
    resolve_fn: Callable[[str], tuple[Path, str]] | None = None,
    urlopen_fn: Callable = _default_urlopen,
) -> tuple[str, str]:
    """Return (state, detail) where state is ok / FAIL / n-a."""
    if var == "CLAUDE_CODE_OAUTH_TOKEN":
        return _probe_claude_cli(value)
    row = entry or {}
    if row.get("disabled"):
        return "n-a", f"disabled by decision: {row.get('disabled_reason') or 'no reason recorded'}"
    if var in OAUTH1_SETS and resolve_fn is not None:
        return oauth1_probe(row, var, value, resolve_fn, timeout, urlopen_fn)
    spec, reason = _resolve_verify_spec(var, row)
    if spec is None:
        return "n-a", reason or "no verifier declared for this variable"
    return _http_probe(spec, value, timeout, urlopen_fn)


def run_test_divergent(duplicates_fn: Callable, verify_fn: Callable) -> int:
    """For every divergent credential, ask the provider which copy is real."""
    div, _ = duplicates_fn()
    if not div:
        print("  no divergent credentials on this host")
        return 0
    worst = 0
    for var, places in div:
        print(f"  {var}")
        results = []
        for path, fp in places:
            state, detail = verify_fn(var, _vars_in(path).get(var, ""))
            results.append(state)
            mark = {"ok": "WORKS  ", "FAIL": "DEAD   ", "n-a": "unknown"}[state]
            print(f"    {mark} {fp}  {path}")
            if state != "ok":
                print(f"             {detail[:88]}")
        if "ok" in results and "FAIL" in results:
            print("    -> one copy is live and another is dead. The dead copy is a "
                  "trap: whichever reader finds it first reports the credential invalid.")
            worst = max(worst, 1)
        elif results and all(r == "n-a" for r in results):
            print("    -> no verifier; cannot say which copy is real. Declare one.")
    return worst
