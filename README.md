# Datacore

**Do more. Work less. 10x yourself.**
*Own Your Intelligence.*

Datacore v3.0 is free, open-source (MIT), local-only cognitive infrastructure for human-AI collaboration. It captures what your AI sessions produce into structured plain-text knowledge, pairs with [PLUR](https://plur.ai) for persistent cross-tool agent memory, and orchestrates autonomous agents under hard guardrails over Git and the Model Context Protocol (MCP).

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE) [![Python 3.11+](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org) [![Node.js 20+](https://img.shields.io/badge/Node.js-20+-green.svg)](https://nodejs.org) [![Modules](https://img.shields.io/badge/Modules-20+-green.svg)](.datacore/CATALOG.md) [![DIPs](https://img.shields.io/badge/DIPs-49-purple.svg)](https://github.com/datacore-one/datacore-dips)

---

## Quick Start

**Option 1: Let your AI install it**

Tell Claude Code, Codex, Cursor, Antigravity, Gemini CLI, OpenCode, Windsurf, or any MCP-compatible assistant:

> "Go to datacore.one and install Datacore for me."

Agents follow [datacore.one/install.txt](https://datacore.one/install.txt) directly.

**Option 2: CLI (installs Datacore + PLUR together)**

```bash
npx @datacore-one/cli init
```

Creates `~/Data`, installs chosen modules, and registers both `@datacore-one/mcp` and `@plur-ai/mcp` across your installed AI tools.

For unattended or agent-driven installs:

```bash
npx @datacore-one/cli init --yes
# or inspect questions as JSON and pass answers without a TTY:
npx @datacore-one/cli init --print-questions
npx @datacore-one/cli init --answers answers.json
```

Shell alternative:

```bash
curl -fsSL https://datacore.one/install | bash
```

**Option 3: MCP server only**

```bash
npx @datacore-one/mcp init
```

Then add both servers to your MCP client config (`.mcp.json`, `.cursor/mcp.json`, or Claude Desktop):

```json
{
  "mcpServers": {
    "datacore": { "command": "datacore-mcp" },
    "plur": { "command": "plur-mcp" }
  }
}
```

Verify with `datacore doctor`, then ask your assistant *"What's my Datacore status?"* and *"What's my PLUR status?"* — or start with `/today` or `/continue`. See [GETTING_STARTED.md](GETTING_STARTED.md) for a full walkthrough.

---

## Why Datacore?

You can wire an agent loop in a weekend. You'll spend the next few weeks hitting the failure modes Datacore v3.0 already engineered out: silent knowledge loss between sessions, double-executed overnight tasks, drifted cron jobs, leaked credentials, and unreviewed agent pushes.

- **Local-only & sovereign** — Plain-text Markdown, org-mode, YAML, and Git on your own drive. No cloud account, no subscription lock-in.
- **Session-to-knowledge capture** — Decisions, research syntheses, and project context produced inside AI sessions are captured into a structured Zettelkasten knowledge base searchable over MCP (`datacore_search`).
- **Persistent memory via PLUR** — [PLUR](https://plur.ai) (`@plur-ai/mcp`, Apache-2.0) is Datacore's memory engine of choice, installed alongside Datacore. Working alongside scoped workspace context files, PLUR distills corrections, preferences, and operational rules into portable YAML engrams recalled automatically across every AI harness.
- **Guarded autonomous execution** — Delegate tasks to overnight or resident agents with single-owner leases, monotonic fencing tokens, hard policy containment, and independent review gates before merge.
- **Works across every harness** — Claude Code, Codex, Cursor, Antigravity, Gemini CLI, OpenCode, Windsurf, Zed, Claude Desktop, OpenClaw, Hermes, and any MCP client.

---

## Datacore v3.0 Architecture

Six core subsystems, backed by formally verified invariants (Lean 4) and [49 open specifications (DIPs)](https://github.com/datacore-one/datacore-dips):

1. **Event-Sourced Task Ledger (DIP-0034)** — Unified task lifecycle (`TODO`, `NEXT`, `WAITING`, `REVIEW`, `DONE`) for humans and agents, projected to human-readable org-mode files, with repeating cadences and immutable command envelopes.
2. **Unified Policy & Capability Engine** — Structural tool containment, secret redaction, workspace path boundaries, and signed single-use capability tokens.
3. **Fenced Autonomous Runner** — Single-owner leases with monotonic fencing tokens, budget caps, and independent review before merge or publication.
4. **Deterministic Git Fleet Sync (`gitsync`)** — Safe multi-repo synchronization across laptops, team spaces, and agent hosts without force-pushes or blind deletion staging.
5. **Knowledge Capture & PLUR Memory** — Dual MCP servers (`@datacore-one/mcp` + `@plur-ai/mcp`), Zettelkasten knowledge layout, and local semantic search.
6. **Embeddable Core (`datacore-core` v3.0.0)** — Installable Python 3.11+ package (`pyproject.toml`, MIT) with thin storage Protocols (`NonceStore`, `LeaseStore`, `ResultPublisher`) so local workspaces run on SQLite while multi-tenant products plug in PostgreSQL without forking.

Read the full breakdown at [datacore.one/architecture.html](https://datacore.one/architecture.html).

### Workspace Layout

```
~/Data/
├── .datacore/                    # System core
│   ├── agents/                   # AI agent definitions
│   ├── commands/                 # Portable slash commands / workflows
│   ├── modules/                  # Installed modules (independent repos)
│   ├── lib/                      # datacore-core Python library & CLI tools
│   ├── specs/                    # System specifications & Lean 4 formal models
│   ├── registry/                 # Agent, command, and source registries
│   ├── state/                    # Runtime state (gitignored)
│   └── env/                      # Secrets & generated env (gitignored)
│
├── 0-personal/                   # Personal space (GTD org/, notes/, projects/)
├── [N]-[name]/                   # Team or venture spaces (separate git repos)
│
├── CLAUDE.md / AGENTS.md / GEMINI.md  # Layered AI context (auto-generated)
└── pyproject.toml                # datacore-core Python package definition
```

### Key Concepts

- **Spaces** — Isolated workspaces for different contexts (personal, teams, ventures). Each space is its own Git repository with its own org files, knowledge base, and journal.
- **Layered Context (DIP-0002)** — Four-layer privacy composition (`.base.md` public, `.org.md` org, `.team.md` team, `.local.md` private/gitignored) so you can contribute improvements upstream without exposing personal data.
- **Portable Commands & Agents** — Multi-step workflows (`/today`, `/continue`, `/tomorrow`, `/wrap-up`) accessible both as slash commands and via `datacore_command_run` / `datacore_command_steps` in any MCP client.
- **Modules** — Self-contained domain extensions under `.datacore/modules/` with their own manifests, hooks, commands, and tests.

---

## Embedding `datacore-core`

Use Datacore's task ledger, policy engine, capability tokens, fenced publication, and sync primitives inside your own Python 3.11+ product:

```bash
pip install -e .
# with optional org-mode projection & dev tooling:
pip install -e ".[org,dev]"
```

Exposed console entry points: `datacore-ledger`, `datacore-taskrun`, `datacore-publish`, `datacore-sync`, `datacore-jobcheck`.

Need help embedding `datacore-core` or standing up a team agent fleet? See [datacore.one/services.html](https://datacore.one/services.html).

---

## Prerequisites

- **Node.js 20+** and **Python 3.11+**
- **Git** (and optionally [GitHub CLI](https://cli.github.com/) for team spaces & PR workflows)
- Any MCP-compatible AI assistant

---

## Modules

Core and community modules available via `.datacore/CATALOG.md`:

| Module | Description |
|--------|-------------|
| **gtd** | Getting Things Done — task capture, inbox processing, org-mode management |
| **nightshift** | Autonomous overnight task execution under leased runner guardrails |
| **research** | Automated research pipelines, literature capture, and synthesis |
| **outbox** | Content routing and archival out of active workspaces |
| **datacortex** | Knowledge graph — semantic search, graph statistics, link analysis |
| **roadmap** | Validated YAML roadmap, intent graph, and sprint tracking |
| **dev** | Formal verification checks, monitoring diagnostics, and `fat-loss` refactoring |
| **crm** | Network intelligence — entities, relationships, interaction history |
| **meetings** | Meeting lifecycle — standups, preparation, transcript processing |
| **mail** | Email integration — classification and inbox routing |

See the [Module Catalog](.datacore/CATALOG.md) for the full list and installation instructions.

---

## Documentation & Specifications

| Resource | Description |
|----------|-------------|
| [Getting Started](GETTING_STARTED.md) | Quick walkthrough for new users |
| [Installation Guide](INSTALL.md) | Complete setup instructions |
| [Architecture (v3.0)](https://datacore.one/architecture.html) | Core subsystems, PLUR integration, and embedding |
| [Agent Index (`llms.txt`)](https://datacore.one/llms.txt) | Machine-readable overview for AI agents |
| [Contributing](CONTRIBUTING.md) | Fork-and-overlay contribution guide & verification checks |
| [Module Catalog](.datacore/CATALOG.md) | Available modules and space templates |
| [DIP Specifications](https://github.com/datacore-one/datacore-dips) | 49 Datacore Improvement Proposals |
| [Agent Registry](.datacore/registry/agents.yaml) | Registered agents |
| [Command Registry](.datacore/registry/commands.yaml) | Registered commands |

---

## Contributing

Datacore uses a **fork-and-overlay** contribution model (DIP-0001). Fork the repo, make improvements to public layer files (`.base.md`) or core libraries, run the verification checks, and open a PR upstream. Your private `.local.md` configuration and spaces stay local and are never shared.

See [CONTRIBUTING.md](CONTRIBUTING.md) for full guidelines.

---

## License

MIT License — see [LICENSE](LICENSE) for details.

---

*Built with Datacore. Powered by [PLUR](https://plur.ai).*

**[datacore.one](https://datacore.one) · [github.com/datacore-one/datacore](https://github.com/datacore-one/datacore) · [plur.ai](https://plur.ai)**
