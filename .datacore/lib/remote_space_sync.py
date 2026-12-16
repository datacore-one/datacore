#!/usr/bin/env python3
"""DIP-0051 Remote Space Sync & OIDC Device-Flow CLI.

Vendor-neutral client for syncing a local Datacore workspace mount with any
DIP-0051 remote space server:
- ``login``          OIDC Device Authorization Grant (RFC 8628); tokens saved in
                     ``~/.datacore/tokens/<space>.json`` (mode 0600, never in space config)
- ``status``         Discovery manifest, auth status, authorized child subspaces
- ``verify``         Compare local projected knowledge & artifact pointers against
                     ``GET /api/space/v1/sync/manifest`` (one-call sync verification)
- ``pull``           Project remote knowledge notes as Markdown with YAML frontmatter
                     and sync lightweight binary artifact pointers (zero binary bloat)
- ``push``           Push local Markdown edits back with optimistic ``If-Match`` ETags
- ``fetch-artifact`` Lazily download & SHA-256-verify a binary artifact into ephemeral cache
- ``put-artifact``   Upload a local binary via ``PUT /api/space/v1/artifacts/{id}`` and print
                     a Markdown ``remote-artifact://<id>`` link
- ``briefing``       Fetch role-scoped daily briefing
- ``delegate``       Delegate a task to a remote agent
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from remote_space import (  # noqa: E402
    RemoteAuthError,
    RemoteConflictError,
    RemoteSpaceClient,
    RemoteSpaceError,
)

_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)


def _token_path(space_name: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", space_name.strip()) or "default"
    return Path.home() / ".datacore" / "tokens" / f"{safe}.json"


def _load_token_record(space_name: str) -> dict[str, Any]:
    path = _token_path(space_name)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_token_record(space_name: str, record: dict[str, Any]) -> Path:
    path = _token_path(space_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _clear_token_record(space_name: str) -> None:
    _token_path(space_name).unlink(missing_ok=True)


def _http_form_post(url: str, form: dict[str, str], timeout: float = 15.0) -> tuple[int, dict[str, Any]]:
    body = urlencode(form).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read() if exc.fp is not None else b""
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            payload = {"error": raw.decode("utf-8", errors="replace")[:200]}
        return int(exc.code), payload if isinstance(payload, dict) else {"error": str(payload)}


def _http_get_json(url: str, timeout: float = 15.0) -> dict[str, Any]:
    req = Request(url, headers={"Accept": "application/json"}, method="GET")
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _resolve_space_dir(space_arg: str) -> tuple[str, Path, dict[str, Any]]:
    import yaml

    root = Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
    cand = Path(space_arg)
    if not cand.is_dir():
        cand = root / space_arg
    if not cand.is_dir():
        # Match by space.name inside any top-level folder's .datacore/config.yaml
        for child in sorted(root.iterdir()):
            cfg_p = child / ".datacore" / "config.yaml"
            if cfg_p.is_file():
                try:
                    loaded = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
                    if (loaded.get("space") or {}).get("name") == space_arg:
                        cand = child
                        break
                except Exception:
                    continue
    cfg_path = cand / ".datacore" / "config.yaml"
    if not cfg_path.is_file():
        raise SystemExit(f"Space config not found: {cfg_path}")
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    space_meta = cfg.get("space") or {}
    remote_meta = space_meta.get("remote") or cfg.get("remote") or {}
    url = str(remote_meta.get("url") or "").strip()
    if not url:
        raise SystemExit(f"No remote.url configured in {cfg_path}")
    name = str(space_meta.get("name") or cand.name)
    return name, cand, {"url": url, "cache_ttl_seconds": int(remote_meta.get("cache_ttl_seconds") or 300), "raw": cfg}


def _make_token_provider(space_name: str) -> Any:
    def _provider() -> str | None:
        env_tok = os.environ.get("DATACORE_REMOTE_TOKEN", "").strip()
        if env_tok:
            return env_tok
        rec = _load_token_record(space_name)
        access = str(rec.get("access_token") or "").strip()
        if not access:
            return None
        expires_at = float(rec.get("expires_at") or 0.0)
        if expires_at and time.time() < expires_at - 30:
            return access
        refresh = str(rec.get("refresh_token") or "").strip()
        token_ep = str(rec.get("token_endpoint") or "").strip()
        client_id = str(rec.get("client_id") or "").strip()
        if refresh and token_ep and client_id:
            code, data = _http_form_post(
                token_ep,
                {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh},
            )
            if code == 200 and data.get("access_token"):
                rec["access_token"] = data["access_token"]
                if data.get("refresh_token"):
                    rec["refresh_token"] = data["refresh_token"]
                rec["expires_at"] = time.time() + int(data.get("expires_in") or 300)
                _save_token_record(space_name, rec)
                return str(rec["access_token"])
        return access

    return _provider


def _make_client(space_name: str, space_dir: Path, meta: dict[str, Any]) -> RemoteSpaceClient:
    return RemoteSpaceClient(
        meta["url"],
        token_provider=_make_token_provider(space_name),
        cache_dir=space_dir / ".datacore" / "cache" / "remote",
        cache_ttl_seconds=meta["cache_ttl_seconds"],
        space_id=space_name,
    )


def _knowledge_dir(space_dir: Path) -> Path:
    return space_dir / "3-knowledge" / "remote"


def _state_dir(space_dir: Path) -> Path:
    return space_dir / ".datacore" / "state"


def _compute_note_etag(title: str, body: str, kind: str, tags: list[str], attachments: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        {
            "title": str(title),
            "body": str(body),
            "kind": str(kind),
            "tags": [str(t) for t in tags],
            "attachments": attachments,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f'"{hashlib.sha256(canonical).hexdigest()}"'


def _render_markdown(item: dict[str, Any]) -> str:
    import yaml

    fm = {
        "id": item.get("id") or "",
        "slug": item.get("slug") or "",
        "title": item.get("title") or "",
        "kind": item.get("kind") or "page",
        "tags": item.get("tags") or [],
        "etag": item.get("etag") or "",
        "updated_at": item.get("updated_at") or "",
        "attachments": item.get("attachments") or [],
    }
    header = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
    body = str(item.get("body") or "").rstrip()
    return f"---\n{header}\n---\n\n{body}\n"


def _parse_markdown(path: Path) -> dict[str, Any]:
    import yaml

    raw = path.read_text(encoding="utf-8")
    m = _FM_RE.match(raw)
    if m:
        fm = yaml.safe_load(m.group(1)) or {}
        body = m.group(2).lstrip("\n")
    else:
        fm = {}
        body = raw
    slug = str(fm.get("slug") or path.stem)
    title = str(fm.get("title") or slug.replace("-", " ").title())
    kind = str(fm.get("kind") or "page")
    tags = [str(t) for t in (fm.get("tags") or [])]
    attachments = fm.get("attachments") if isinstance(fm.get("attachments"), list) else []
    return {
        "id": str(fm.get("id") or ""),
        "slug": slug,
        "title": title,
        "kind": kind,
        "tags": tags,
        "attachments": attachments,
        "etag": str(fm.get("etag") or ""),
        "body": body.rstrip("\n"),
        "local_etag": _compute_note_etag(title, body.rstrip("\n"), kind, tags, attachments),
    }


def _load_sync_state(space_dir: Path) -> dict[str, Any]:
    p = _state_dir(space_dir) / "remote-sync.json"
    if not p.is_file():
        return {"knowledge": {}, "artifacts": {}, "last_manifest_sha256": ""}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"knowledge": {}, "artifacts": {}}
    except (OSError, ValueError):
        return {"knowledge": {}, "artifacts": {}}


def _save_sync_state(space_dir: Path, state: dict[str, Any]) -> None:
    sdir = _state_dir(space_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    p = sdir / "remote-sync.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


# --- Commands ----------------------------------------------------------------


def cmd_login(space_name: str, space_dir: Path, meta: dict[str, Any]) -> int:
    # Unauthenticated discovery returns OIDC bootstrap endpoints
    anon = RemoteSpaceClient(meta["url"], space_id=space_name)
    disc = anon.discover(use_cache=False)
    oidc = disc.get("oidc") or {}
    issuer = str(oidc.get("issuer") or "").rstrip("/")
    client_id = str(oidc.get("client_id") or "datacore-cli")
    if not issuer:
        raise SystemExit("Remote server did not advertise oidc.issuer in /.well-known/datacore-space")

    well_known = _http_get_json(f"{issuer}/.well-known/openid-configuration")
    device_ep = str(oidc.get("device_authorization_endpoint") or well_known.get("device_authorization_endpoint") or "")
    token_ep = str(well_known.get("token_endpoint") or "")
    if not device_ep or not token_ep:
        raise SystemExit("OIDC issuer does not advertise RFC 8628 device_authorization_endpoint")

    code, dresp = _http_form_post(device_ep, {"client_id": client_id, "scope": "openid profile email"})
    if code != 200 or not dresp.get("device_code"):
        raise SystemExit(f"Device flow initiation failed ({code}): {dresp}")

    uri = dresp.get("verification_uri_complete") or dresp.get("verification_uri")
    print(f"\nOpen in your browser to authorize '{space_name}':\n  {uri}")
    if dresp.get("user_code"):
        print(f"Code: {dresp['user_code']}\n")
    sys.stdout.flush()

    interval = max(2, int(dresp.get("interval") or 5))
    deadline = time.time() + int(dresp.get("expires_in") or 600)
    while time.time() < deadline:
        time.sleep(interval)
        tcode, tresp = _http_form_post(
            token_ep,
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": client_id,
                "device_code": dresp["device_code"],
            },
        )
        if tcode == 200 and tresp.get("access_token"):
            record = {
                "space": space_name,
                "url": meta["url"],
                "issuer": issuer,
                "client_id": client_id,
                "token_endpoint": token_ep,
                "access_token": tresp["access_token"],
                "refresh_token": tresp.get("refresh_token", ""),
                "expires_at": time.time() + int(tresp.get("expires_in") or 300),
            }
            saved = _save_token_record(space_name, record)
            print(f"Authenticated! Token saved securely to {saved} (mode 0600).")
            return 0
        err = tresp.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 2
            continue
        raise SystemExit(f"Device login failed: {err} ({tresp.get('error_description', '')})")
    raise SystemExit("Device login timed out.")


def cmd_status(space_name: str, space_dir: Path, meta: dict[str, Any]) -> int:
    client = _make_client(space_name, space_dir, meta)
    try:
        disc = client.discover(use_cache=False)
    except RemoteAuthError as exc:
        _clear_token_record(space_name)
        raise SystemExit(f"Auth error (cache & token purged): {exc}") from None
    print(json.dumps(disc, indent=2, ensure_ascii=False))
    return 0


def cmd_pull(space_name: str, space_dir: Path, meta: dict[str, Any]) -> int:
    client = _make_client(space_name, space_dir, meta)
    kdir = _knowledge_dir(space_dir)
    kdir.mkdir(parents=True, exist_ok=True)
    state = _load_sync_state(space_dir)

    kn = client.list_knowledge(use_cache=False)
    items = kn.get("items") or []
    pulled = 0
    for item in items:
        slug = str(item.get("slug") or item.get("id") or "note")
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", slug).strip("-") or "note"
        out_path = kdir / f"{safe}.md"
        out_path.write_text(_render_markdown(item), encoding="utf-8")
        written_local_etag = _parse_markdown(out_path)["local_etag"]
        state.setdefault("knowledge", {})[slug] = {
            "id": item.get("id") or "",
            "etag": item.get("etag") or "",
            "local_etag": written_local_etag,
            "path": str(out_path.relative_to(space_dir)),
            "updated_at": item.get("updated_at") or "",
        }
        pulled += 1

    # Pull lightweight artifact pointer manifest (no binary downloads!)
    arts = client.list_artifacts(use_cache=False)
    art_items = arts.get("items") or []
    state["artifacts"] = {
        str(a["id"]): {
            "name": a.get("name") or a["id"],
            "sha256": a.get("current_sha256") or "",
            "size_bytes": a.get("size_bytes") or 0,
            "mime_type": a.get("mime_type") or "application/octet-stream",
            "version": a.get("current_version") or 1,
            "etag": a.get("etag") or "",
            "storage_uri": a.get("storage_uri") or "",
        }
        for a in art_items
        if a.get("id")
    }
    manifest = client.get_sync_manifest(use_cache=False)
    state["last_manifest_sha256"] = manifest.get("manifest_sha256") or ""
    _save_sync_state(space_dir, state)
    print(json.dumps({
        "ok": True,
        "space": space_name,
        "knowledge_pulled": pulled,
        "artifact_pointers": len(state["artifacts"]),
        "manifest_sha256": state["last_manifest_sha256"],
    }, indent=2))
    return 0


def cmd_push(space_name: str, space_dir: Path, meta: dict[str, Any]) -> int:
    client = _make_client(space_name, space_dir, meta)
    kdir = _knowledge_dir(space_dir)
    if not kdir.is_dir():
        print(json.dumps({"ok": True, "pushed": 0, "conflicts": []}))
        return 0
    state = _load_sync_state(space_dir)
    pushed: list[str] = []
    conflicts: list[dict[str, str]] = []
    for md in sorted(kdir.glob("*.md")):
        parsed = _parse_markdown(md)
        slug = parsed["slug"]
        recorded = (state.get("knowledge") or {}).get(slug) or {}
        base_etag = recorded.get("etag") or parsed["etag"] or None
        saved_local_etag = recorded.get("local_etag") or ""
        if base_etag and (parsed["local_etag"] == base_etag or (saved_local_etag and parsed["local_etag"] == saved_local_etag)):
            continue
        try:
            res = client.put_knowledge(
                slug,
                title=parsed["title"],
                body=parsed["body"],
                kind=parsed["kind"],
                tags=parsed["tags"],
                attachments=parsed["attachments"],
                if_match=base_etag,
            )
            item = res.get("item") if isinstance(res.get("item"), dict) else res
            if isinstance(item, dict):
                item.setdefault("etag", res.get("etag") or parsed["local_etag"])
                md.write_text(_render_markdown(item), encoding="utf-8")
                state.setdefault("knowledge", {})[slug] = {
                    "id": item.get("id") or "",
                    "etag": item.get("etag") or "",
                    "local_etag": _parse_markdown(md)["local_etag"],
                    "path": str(md.relative_to(space_dir)),
                    "updated_at": item.get("updated_at") or "",
                }
            pushed.append(slug)
        except RemoteConflictError as exc:
            conflicts.append({"slug": slug, "error": str(exc)})
    manifest = client.get_sync_manifest(use_cache=False)
    state["last_manifest_sha256"] = manifest.get("manifest_sha256") or ""
    _save_sync_state(space_dir, state)
    print(json.dumps({"ok": not conflicts, "pushed": pushed, "conflicts": conflicts}, indent=2))
    return 1 if conflicts else 0


def cmd_verify(space_name: str, space_dir: Path, meta: dict[str, Any]) -> int:
    client = _make_client(space_name, space_dir, meta)
    manifest = client.get_sync_manifest(use_cache=False)
    remote_k = manifest.get("knowledge") or {}
    remote_a = manifest.get("artifacts") or {}
    state = _load_sync_state(space_dir)
    kdir = _knowledge_dir(space_dir)

    local_notes: dict[str, dict[str, Any]] = {}
    if kdir.is_dir():
        for md in sorted(kdir.glob("*.md")):
            p = _parse_markdown(md)
            local_notes[p["slug"]] = p

    local_ahead: list[str] = []
    remote_ahead: list[str] = []
    diverged: list[str] = []

    for slug, rmeta in remote_k.items():
        r_etag = str(rmeta.get("etag") or "")
        if slug not in local_notes:
            remote_ahead.append(slug)
            continue
        loc = local_notes[slug]
        rec = (state.get("knowledge") or {}).get(slug) or {}
        base_etag = str(rec.get("etag") or loc["etag"] or "")
        saved_local_etag = str(rec.get("local_etag") or "")
        local_clean = loc["local_etag"] == base_etag or (bool(saved_local_etag) and loc["local_etag"] == saved_local_etag)
        if loc["local_etag"] == r_etag or (r_etag == base_etag and local_clean):
            continue
        if local_clean and r_etag != base_etag:
            remote_ahead.append(slug)
        elif r_etag == base_etag and not local_clean:
            local_ahead.append(slug)
        else:
            diverged.append(slug)

    for slug in local_notes:
        if slug not in remote_k:
            local_ahead.append(slug)

    local_arts = state.get("artifacts") or {}
    missing_art_pointers = [aid for aid in remote_a if aid not in local_arts or local_arts[aid].get("sha256") != remote_a[aid].get("sha256")]

    in_sync = not (local_ahead or remote_ahead or diverged or missing_art_pointers)
    print(json.dumps({
        "status": "IN_SYNC" if in_sync else "OUT_OF_SYNC",
        "space": space_name,
        "remote_manifest_sha256": manifest.get("manifest_sha256") or "",
        "last_synced_manifest_sha256": state.get("last_manifest_sha256") or "",
        "local_ahead": local_ahead,
        "remote_ahead": remote_ahead,
        "diverged": diverged,
        "stale_artifact_pointers": missing_art_pointers,
        "remote_counts": manifest.get("counts") or {},
    }, indent=2))
    return 0 if in_sync else 2


def cmd_fetch_artifact(space_name: str, space_dir: Path, meta: dict[str, Any], artifact_id: str) -> int:
    client = _make_client(space_name, space_dir, meta)
    art = client.get_artifact(artifact_id, use_cache=False)
    actual_sha = hashlib.sha256(art.data).hexdigest()
    state = _load_sync_state(space_dir)
    ptr = (state.get("artifacts") or {}).get(artifact_id) or {}
    expected_sha = str(ptr.get("sha256") or "")
    if expected_sha and actual_sha != expected_sha:
        raise SystemExit(f"SHA-256 mismatch for {artifact_id}: expected {expected_sha}, got {actual_sha}")
    out_dir = space_dir / ".datacore" / "cache" / "remote" / space_name / "artifacts"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(ptr.get("name") or artifact_id))
    out_path = out_dir / f"{artifact_id}-{fname}"
    out_path.write_bytes(art.data)
    print(json.dumps({
        "ok": True,
        "artifact_id": artifact_id,
        "path": str(out_path),
        "sha256": actual_sha,
        "size_bytes": len(art.data),
        "etag": art.etag,
    }, indent=2))
    return 0


def cmd_put_artifact(space_name: str, space_dir: Path, meta: dict[str, Any], file_path: str, artifact_id: str | None) -> int:
    client = _make_client(space_name, space_dir, meta)
    src = Path(file_path).expanduser().resolve()
    if not src.is_file():
        raise SystemExit(f"File not found: {src}")
    aid = artifact_id or re.sub(r"[^a-zA-Z0-9._-]+", "-", src.stem).lower()
    mime, _ = mimetypes.guess_type(str(src))
    data = src.read_bytes()
    res = client.put_artifact(aid, data, content_type=mime or "application/octet-stream")
    sha = hashlib.sha256(data).hexdigest()
    state = _load_sync_state(space_dir)
    state.setdefault("artifacts", {})[aid] = {
        "name": src.name,
        "sha256": sha,
        "size_bytes": len(data),
        "mime_type": mime or "application/octet-stream",
        "etag": res.etag or "",
    }
    _save_sync_state(space_dir, state)
    print(json.dumps({
        "ok": True,
        "artifact_id": aid,
        "sha256": sha,
        "etag": res.etag,
        "markdown_link": f"[{src.name}](remote-artifact://{aid})",
    }, indent=2))
    return 0


def cmd_briefing(space_name: str, space_dir: Path, meta: dict[str, Any], date: str | None) -> int:
    client = _make_client(space_name, space_dir, meta)
    print(json.dumps(client.get_briefing(date=date, use_cache=False), indent=2, ensure_ascii=False))
    return 0


def cmd_delegate(space_name: str, space_dir: Path, meta: dict[str, Any], agent: str, task: str) -> int:
    client = _make_client(space_name, space_dir, meta)
    print(json.dumps(client.delegate(task, agent=agent), indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="remote_space_sync", description="DIP-0051 Remote Space Sync CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("login", "status", "pull", "push", "verify"):
        p = sub.add_parser(name)
        p.add_argument("space", help="Space folder or space.name")

    p_b = sub.add_parser("briefing")
    p_b.add_argument("space")
    p_b.add_argument("--date", default=None)

    p_f = sub.add_parser("fetch-artifact")
    p_f.add_argument("space")
    p_f.add_argument("artifact_id")

    p_p = sub.add_parser("put-artifact")
    p_p.add_argument("space")
    p_p.add_argument("file_path")
    p_p.add_argument("--id", dest="artifact_id", default=None)

    p_d = sub.add_parser("delegate")
    p_d.add_argument("space")
    p_d.add_argument("--agent", default="chief-of-staff")
    p_d.add_argument("task")

    args = parser.parse_args(argv)
    space_name, space_dir, meta = _resolve_space_dir(args.space)
    try:
        if args.cmd == "login":
            return cmd_login(space_name, space_dir, meta)
        if args.cmd == "status":
            return cmd_status(space_name, space_dir, meta)
        if args.cmd == "pull":
            return cmd_pull(space_name, space_dir, meta)
        if args.cmd == "push":
            return cmd_push(space_name, space_dir, meta)
        if args.cmd == "verify":
            return cmd_verify(space_name, space_dir, meta)
        if args.cmd == "briefing":
            return cmd_briefing(space_name, space_dir, meta, args.date)
        if args.cmd == "fetch-artifact":
            return cmd_fetch_artifact(space_name, space_dir, meta, args.artifact_id)
        if args.cmd == "put-artifact":
            return cmd_put_artifact(space_name, space_dir, meta, args.file_path, args.artifact_id)
        if args.cmd == "delegate":
            return cmd_delegate(space_name, space_dir, meta, args.agent, args.task)
    except RemoteAuthError as exc:
        _clear_token_record(space_name)
        print(f"ERROR (auth): {exc} — run `remote_space_sync.py login {args.space}`", file=sys.stderr)
        return 3
    except RemoteSpaceError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
