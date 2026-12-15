# /opt/dsh-agent: what the DeepSeek Harness runtime runs

DeepSeek Harness is an agent loop without a chat gateway. In a pod the gateway
container runs a bridge that stands where Hermes's or OpenClaw's own gateway stands:

1. reads the chat (Mattermost) for messages addressed to the agent,
2. admits each through a gate (who may give work, in which way),
3. opens a ticket in the ledger, runs one harness turn (`dsh --profile headless --json`),
4. posts the answer and leaves the ticket in review for a person to close.

| File | What |
|---|---|
| `bridge.py` | The bridge: chat in, one harness turn, answer out. `mm-post "text"` (on the path) is its progress note |
| `layer.py` | The gate, the tickets and the queue of answers still owed to the chat |
| `smallledger.py` | A stand-in for the small ledger (DIP-0034), until the reference implementation replaces it |
| `cordis.patch.yml` | The harness profile's model settings; `prepare.d/50-dsh` writes them into the profile at every start and adds PLUR's store and scope |

## What the bridge needs

**From the chart** (`runtimes.dsh`): `HOME`, `DSH_HOME`, `DSH_AGENT_STATE` (its folder in the home: `work/` is the harness's working directory, `state/` is what the bridge remembers), and the proxy.

**From the agent's volume**, `$DSH_AGENT_STATE/env`, one `KEY=VALUE` per line, as the fleet keeps every secret but the signing key in the volume:

| Key | Meaning |
|---|---|
| `AGENT_NAME` | The agent's name in the chat |
| `MM_URL`, `MM_TOKEN` | The chat server and the agent's own key for it |
| `OPENROUTER_API_KEY` | The model provider's key (the name the profile's settings read) |
| `TENDERS_WORKSPACE`, `LEDGER_ROOT` | Where the shared workspace and the ledger are mounted |
| `MACHINE_NAME` | The node's name, for the ledger's writer id (`<agent>@<machine>`) |

The agent's instructions are `$DSH_AGENT_STATE/work/AGENTS.md`; the gate's policy is `$DSH_AGENT_STATE/state/policy.json` (absent: the built-in default).

## Runtime layout

The same files work in both pod and Docker Compose layouts: the working and state folders come from `DSH_AGENT_STATE` when set, falling back to `WORK_DIR` / `STATE_DIR` or `$HOME/{work,state}`.
