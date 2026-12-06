# Antigravity adapter

This adapter wires Datacore into Google Antigravity (`agy` CLI, Antigravity App, and Antigravity IDE) as a native global plugin so Datacore works from **any** workspace, including nested project repositories (`<space>/2-projects/<repo>/`).

```bash
python3 .datacore/adapters/antigravity/install.py            # build plugin & link in ~/.gemini/config/plugins/datacore
python3 .datacore/adapters/antigravity/install.py --dry-run  # preview without writing
python3 .datacore/adapters/antigravity/install.py doctor     # live checks: ok / FAIL / n-a
```

| Layer | How Antigravity gets it |
|---|---|
| Discovery | Native plugin generated at `<root>/.datacore/state/antigravity/datacore/` (gitignored) and symlinked at `~/.gemini/config/plugins/datacore`, so nested `.git` boundaries never hide Datacore and `agy plugin list` / `enable` / `disable` manage it natively. |
| Tools | `datacore` (`@datacore-one/mcp`) in the plugin's `mcp_config.json` with `DATACORE_PATH` and `DATACORE_PYTHON`. `plur` is added only if not already registered in `~/.gemini/config/mcp_config.json` (override with `--with-plur` / `--no-plur`). |
| Context | Compact `rules/AGENTS.md` strictly under Antigravity's 24 KB per-file rule cap. |
| Commands & Skills | `skills/` links every skill in `.datacore/skills/*` and every command in `.datacore/commands/*.md` that carries `name:` + `description:` frontmatter. Commands over Antigravity's 24 KB skill body cap (`wrap-up`, `today`, `tomorrow`, `continue`) use a thin progressive-disclosure `SKILL.md` wrapper pointing to `references/<name>.md`, keeping `agy plugin validate --strict` clean and avoiding silent truncation. |
| Guards | `hooks.json` at the plugin root calls `hook.py` on `PreToolUse`. `hook.py` translates Antigravity's camelCase payloads (`run_command`, `edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file`) into the Claude shape and runs Datacore's real guards (`org_date_prewrite.py`, `restricted_hosts_guard.py`), returning `{"decision": "deny", "reason": "..."}` on blocks. |
| Transcripts | `session_archive.py` and `wrap_up_mechanics.py` read Antigravity's `transcript.jsonl` under `~/.gemini/antigravity*/brain/<id>/.system_generated/logs/transcript.jsonl` so `preflight`, `meta`, `audit`, and the nightly learning sweep work identically to Claude Code. |

## Behaviour

- `hook.py` never emits `{"decision": "allow"}`: saying nothing leaves Antigravity's own sandbox and approval flow in charge.
- Non-shell errors fail open; shell events that cannot be evaluated fail **closed** (`decision: "deny"`), because the restricted-hosts guard is contractual.
- `install.py` merges `~/.gemini/config/plugins.json` by ownership, preserving unrelated plugin entries and refusing to overwrite invalid JSON. Re-running `install.py` is idempotent and prunes stale skill symlinks.
