# Datacore Installation Guide

This guide walks you through setting up Datacore on your system.

## Prerequisites

- [Claude Code](https://claude.ai/code) - AI coding assistant
- [Git](https://git-scm.com/) - Version control
- [GitHub CLI](https://cli.github.com/) - For forking and PR workflow
- Python 3.8+ (for utilities)

Optional (for power users):
- [Emacs](https://www.gnu.org/software/emacs/) with org-mode (for GTD)
- [Obsidian](https://obsidian.md/) or [Logseq](https://logseq.com/) (for PKM)

## Quick Start (Interactive)

The recommended way to install Datacore is with Claude's guidance:

```bash
mkdir ~/Data && cd ~/Data
claude
```

Then tell Claude:

**"fork datacore-one/datacore, then clone it HERE (current directory, not a subdirectory) using `git clone <url> .`"**

Claude must run these exact commands:
```bash
gh repo fork datacore-one/datacore --clone=false
git clone https://github.com/YOUR-USERNAME/datacore.git .   # <-- NOTE THE DOT!
git remote add upstream https://github.com/datacore-one/datacore.git
```

**IMPORTANT**: The `.` at the end of `git clone` means "clone into current directory". Without it, git creates a `datacore/` subdirectory which is wrong.

## Manual Installation

If you prefer manual setup, follow the steps below.

### Step 1: Fork and Clone into ~/Data

**Important**: Fork first, then clone into ~/Data directory (not a subdirectory).

```bash
# Create and enter Data directory
mkdir ~/Data && cd ~/Data

# Fork without cloning
gh repo fork datacore-one/datacore --clone=false

# Clone YOUR fork into current directory (note the "." at the end)
git clone https://github.com/YOUR-USERNAME/datacore.git .

# Add upstream for syncing
git remote add upstream https://github.com/datacore-one/datacore.git
```

Verify remotes:
```bash
git remote -v
# origin    https://github.com/YOUR-USERNAME/datacore.git (fetch)
# upstream  https://github.com/datacore-one/datacore.git (fetch)
```

### Step 1b: Install Python Dependencies

```bash
pip install -r .datacore/lib/requirements.txt

# Make `import datacore` work for this interpreter (cron and systemd jobs
# have no PYTHONPATH; module decorators record nothing without it)
python3 .datacore/lib/install_datacore_path.py
```

### Step 2: Activate Templates

Copy template files to create your local configuration:

```bash
# Installation manifest
cp install.yaml.example install.yaml

# GTD org files (0-personal/ is your own space, not part of this repo, so a
# fresh checkout does not have it yet)
mkdir -p 0-personal/org
cp .datacore/templates/org/inbox.org.example 0-personal/org/inbox.org
cp .datacore/templates/org/next_actions.org.example 0-personal/org/next_actions.org
cp .datacore/templates/org/someday.org.example 0-personal/org/someday.org
cp .datacore/templates/org/habits.org.example 0-personal/org/habits.org
cp .datacore/templates/org/priorities.yaml.example 0-personal/org/priorities.yaml

# Build CLAUDE.md from layers (see Layered Context Pattern below)
python .datacore/lib/context_merge.py rebuild --path .

# Who this machine writes as, and an event log for your personal space, so
# the first task you create reaches the history (use your own name)
mkdir -p ~/.datacore && echo 'DATACORE_ACTOR=your-name' >> ~/.datacore/identity.env
mkdir -p 0-personal/.datacore/events
```

### Step 3: Configure install.yaml

Edit `install.yaml` with your details:

```yaml
meta:
  name: "My Datacore"
  root: ~/Data
  version: 1.0.0

# Root-level modules (optional)
modules:
  # - repo: datacore/module-core
  #   path: .datacore/modules/core

# Personal space (tracked in root repo)
personal:
  path: 0-personal
  modules: []
    # Example: private trading module
    # - repo: username/module-trading
    #   path: .datacore/modules/trading
    #   private: true

# Team spaces (each is a separate repo)
spaces: {}
  # Example team space:
  # myteam:
  #   repo: org/team-space
  #   path: 1-myteam
  #   modules:
  #     - repo: datacore/module-comms
```

### Step 4: Configure MCP Servers

MCP (Model Context Protocol) servers give Claude Code structured access to Datacore tools and external services.

```bash
# Copy example and fill in your API keys
cp .mcp.json.example .mcp.json

# Create env file for shared secrets
cp .datacore/env/.env.example .datacore/env/.env
```

**Required — Datacore MCP** (`@datacore-one/mcp`): Exposes GTD, journal, knowledge, agents, and command tools to your AI assistant. This is pre-configured in `.mcp.json.example` as the first entry and requires no API key — it reads from your `~/Data/` directory automatically.

**PLUR memory MCP** (`@plur-ai/mcp`): Connect the installed, qualified memory
provider for this security context. Choose local/project scope when access is
specific to Datacore. Use user scope only when the same credentials and data
access are intended for every project on that account. Configuration scope does
not provide OS or credential isolation.

Install and verify the declared [Node/PLUR profile](.datacore/lib/node_runtime/README.md)
first. Configure its absolute Node and server entry-point paths; do not acquire
packages with `npx` while starting a server. For example, after replacing both
paths with the verified installation paths:

```bash
claude mcp add --transport stdio --scope local plur -- \
  /absolute/path/to/qualified/node \
  /absolute/path/to/qualified/node_modules/@plur-ai/mcp/dist/index.js
```

Claude Code stores local and user configuration in `~/.claude.json`; project
configuration uses `.mcp.json`. Its CLI handles scope-specific updates. See the
[official MCP scope documentation](https://code.claude.com/docs/en/mcp#mcp-installation-scopes).

**Optional — External research servers** (add API keys to `.datacore/env/.env` to enable):
- **Perplexity** (`PERPLEXITY_API_KEY`): Web-grounded search and research
- **Exa** (`EXA_API_KEY`): Semantic web search
- **Jina** (`JINA_API_KEY`): Web content extraction
- **Google Gemini** (`GOOGLE_API_KEY`): Research assistant
- **Gamma** (`GAMMA_API_KEY`): Presentation generation (set in `.mcp.json`)

See `.mcp.json.example` for the full server configuration.

> **Note:** Interactive Claude Code sessions request approval for project MCP servers. If a server is disabled by an earlier choice, inspect `/mcp` and use `claude mcp reset-project-choices` to reconsider that choice. Connection status alone does not prove that its tools work.

> **CLI**: `@datacore-one/cli` — setup and management utilities. Install with `npm install -g @datacore-one/cli`.

### Step 5: Personalize Context (Layered Pattern)

Datacore uses a **layered context pattern** (DIP-0002) for all configuration files:

| Layer | Suffix | Purpose | Tracked |
|-------|--------|---------|---------|
| PUBLIC | `.base.md` | Generic methodology (PRable to upstream) | Yes |
| ORG | `.org.md` | Organization-wide customizations | Yes (in fork) |
| TEAM | `.team.md` | Team-specific additions | Optional |
| PRIVATE | `.local.md` | Personal notes (never shared) | No |

**To customize**, create a `.local.md` file with your personal additions:

```bash
# Create your private layer
cat > CLAUDE.local.md << 'EOF'
## My Focus Areas

- **Trading**: Crypto perpetuals, momentum strategies
- **Side projects**: AI tools, personal automation
- **Health**: Longevity research, biometrics

## Personal Preferences

- Prefer concise communication
- Morning focus time: 6-10am
EOF

# Rebuild composed CLAUDE.md
python .datacore/lib/context_merge.py rebuild --path .
```

**To contribute improvements**, edit `.base.md` and submit PR:

```bash
# Make a generic improvement
vim CLAUDE.base.md

# Commit and PR to upstream
git add CLAUDE.base.md
git commit -m "Improve GTD workflow documentation"
git push && gh pr create
```

Edit your `.local.md` layer files (never the composed `.md` files):

1. **Root `CLAUDE.local.md`**: Add personal workflows or system modifications
2. **`0-personal/CLAUDE.local.md`**: Define your focus areas:

```markdown
## Focus Areas (1-active/)

- **work/**: Day job projects
- **side-projects/**: Personal ventures
- **learning/**: Skills development
- **health/**: Health tracking
```

Then rebuild: `python .datacore/lib/context_merge.py rebuild --path .`

### Step 6: Initialize Databases

```bash
# Initialize knowledge database
python .datacore/modules/datacortex/lib/zettel_db.py init-all

# Process existing notes (if any)
python .datacore/modules/datacortex/lib/zettel_processor.py --full-process
```

### Step 7: Install Pre-commit Hook

The pre-commit hook validates that public layer files (`.base.md`) don't contain private content, scans for PII, and blocks `.env` files from being committed.

```bash
ln -sf ../../.datacore/hooks/pre-commit .git/hooks/pre-commit
ln -sf ../../.datacore/hooks/pre-push .git/hooks/pre-push
```

### Step 8: Verify Installation

```bash
# Check structure
ls -la ~/Data/
ls -la ~/Data/0-personal/org/
ls -la ~/Data/.datacore/

# Test sync (the transport; the old ./sync script is retired)
python3 .datacore/lib/gitsync.py check

# Everything still missing, with the fix for each (identity, principals,
# event logs, personal inbox, jobs); `datacore doctor` includes the same list
python3 .datacore/lib/install_doctor.py
```

## Adding Team Spaces

### Joining an Existing Team Space

If you've been granted access to a team space (e.g., team-space), simply clone it:

```bash
cd ~/Data
git clone https://github.com/datacore-one/team-space.git 1-teamspace
```

Then register it in your `install.yaml`:

```yaml
spaces:
  teamspace:
    repo: datacore-one/team-space
    path: 1-teamspace
    modules: []
```

That's it. The space is now available at `~/Data/1-teamspace/`.

### Creating a New Team Space

Team spaces use the **fork-and-overlay** model for maximum contribution potential.

### How It Works

```
datacore-org (template)     Your fork              Your content
        │                       │                       │
        │    fork               │                       │
        └──────────────────────>│                       │
                                │    clone              │
                                └──────────────────────>│ ~/Data/1-teamname/
                                                        │
                                                        ├── System (tracked)
                                                        │   - .datacore/agents/
                                                        │   - .datacore/commands/
                                                        │   - CLAUDE.md
                                                        │
                                                        └── Content (gitignored)
                                                            - org/*.org
                                                            - journal/
                                                            - 2-knowledge/
```

### Step 1: Fork the Template

1. Go to [github.com/datacore-one/datacore-org](https://github.com/datacore-one/datacore-org)
2. Click "Fork" to create `your-org/datacore-org`

### Step 2: Clone Your Fork

```bash
# Clone YOUR fork (not datacore-one)
git clone https://github.com/your-org/datacore-org.git ~/Data/1-teamname
cd ~/Data/1-teamname

# Add upstream for syncing improvements
git remote add upstream https://github.com/datacore-one/datacore-org.git
```

### Step 3: Register in install.yaml

```yaml
spaces:
  teamname:
    repo: your-org/datacore-org
    path: 1-teamname
    modules: []
```

### Step 4: Customize CLAUDE.md

Edit `CLAUDE.md` with your organization's context:
- Team description
- Key projects
- Important links
- Custom workflows

### Contributing Improvements

When you improve an agent, command, or structure:

```bash
# Your improvement is in a system file (tracked)
git add .datacore/agents/my-improved-agent.md
git commit -m "Improve agent X to handle Y"
git push origin main

# Open PR to upstream
# Go to github.com/datacore-one/datacore-org
# Click "New Pull Request" → "compare across forks"
# Select your fork and branch
```

### Syncing Upstream Improvements

Get improvements from the community:

```bash
cd ~/Data/1-teamname/
git fetch upstream
git merge upstream/main
# Resolve any conflicts in system files
git push origin main
```

### What's Tracked vs Local

| Tracked (contribute via PR) | Local (gitignored) |
|----------------------------|-------------------|
| `.datacore/agents/*.md` | `org/*.org` |
| `.datacore/commands/*.md` | `journal/*.md` |
| `CLAUDE.md` | `2-knowledge/**/*.md` |
| `*/_index.md`, `*/README.md` | `1-departments/**/*.md` |

## Installing Modules

Modules add specialized functionality (trading, research, etc.).

**See [.datacore/CATALOG.md](.datacore/CATALOG.md) for full list of available modules and space templates.**

### Install a Module

```bash
# Clone module to modules folder
git clone https://github.com/datacore-one/datacore-trading .datacore/modules/trading

# Module commands and agents are automatically available
```

### Register in install.yaml

```yaml
modules:
  - repo: datacore-one/datacore-trading
    path: .datacore/modules/trading
```

### Core Modules — Shipped, But Some Need a Setup Step

A handful of modules are tracked in this repository, so you already have them
after Step 1 — there is nothing to clone and nothing to register:

| Module | What it does |
|--------|--------------|
| `gtd` | Task management — inbox, next actions, weekly review |
| `github` | GitHub triage — mentions and assignments become tasks |
| `analytics` | Website metrics via PostHog, feeds the daily briefing |
| `decisions` | Decision log, MADR-style, under `[space]/3-knowledge/decisions/` |
| `goals` | Hierarchical goals and OKRs (5y / year / quarter / month / week) |
| `outbox` | Routes finished content out of active workspaces |
| `research` | Research pipeline — sources to literature notes and zettels |
| `tab-capture` | One-click browser tab capture straight into `inbox.org` |
| `voice-terminal` | Spoken briefings and voice capture |
| `whatsapp` | WhatsApp import — chat exports into CRM contacts |

Most work as soon as Datacore does. **`tab-capture` is the exception: it needs a
one-time install because it talks to your browser**, and it is easy to miss
precisely because it ships with the repo rather than being something you chose
to add.

```bash
# Registers the Native Messaging host with your browser
python3 .datacore/modules/tab-capture/lib/install.py

# Then load the extension:
#   Brave/Chrome -> Extensions -> Developer mode -> Load unpacked
#   -> select .datacore/modules/tab-capture/extension/
```

Supports Brave, Chrome and Chromium (`--browser brave|chrome|chromium`);
`--uninstall` reverses it. Captured tabs land in the `inbox_path` set in
`.datacore/modules/tab-capture/lib/config.json`, which defaults to
`~/Data/0-personal/org/inbox.org`.

Note for Brave on macOS: Brave uses Chrome's `NativeMessagingHosts` directory,
not a BraveSoftware one. The installer handles this; it is worth knowing if you
ever debug the manifest by hand.

## Post-Installation

### Configure Emacs

Add to your Emacs config:

```elisp
;; Org-mode GTD setup
(setq org-directory "~/Data/0-personal/org")
(setq org-default-notes-file "~/Data/0-personal/org/inbox.org")

;; Org agenda files
(setq org-agenda-files '("~/Data/0-personal/org/"))
```

### Configure Obsidian

1. Open Obsidian
2. Open vault: `~/Data/0-personal/`
3. Enable plugins: Daily notes, Templates

### Test Commands

With Claude Code, try:

```
/today              # Generate daily briefing
/continue           # Resume work or find highest-impact next action
```

## Upgrade Process

When Datacore updates are available:

```bash
# Pull latest changes
git pull origin main

# Rebuild composed CLAUDE.md from updated layers
python .datacore/lib/context_merge.py rebuild --path .

# Reinitialize databases if schema changed
python .datacore/modules/datacortex/lib/zettel_db.py init-all
```

## Troubleshooting

### MCP tools not working

Inspect `/mcp` or `claude mcp list` for the selected server, its scope and startup
errors. Interactive project-server approval choices can be reset with:

```bash
claude mcp reset-project-choices
```

Then restart and approve the intended project server. Verify discovery and a
safe read using the installed server; a connection indicator is insufficient.

If versions differ from the release profile, reconcile the explicit executable,
entry point and locked dependencies, then rerun protocol and persistence checks.
Do not use `@latest` or clear caches as an unverified runtime upgrade.

Claude Code resolves same-name configurations by precedence: local, then project,
then user. Inspect the selected entry instead of assuming a duplicate is merged
or random. Different clients may use different configuration locations. See the
[official MCP configuration reference](https://code.claude.com/docs/en/mcp#mcp-installation-scopes).

### Database errors

```bash
# Reinitialize databases
rm .datacore/knowledge.db
python .datacore/modules/datacortex/lib/zettel_db.py init-all
```

### Sync issues

```bash
# Status of every registered repo (touches nothing)
python3 .datacore/lib/gitsync.py check

# Converge knowledge repos, fast-forward code repos
python3 .datacore/lib/gitsync.py run
```

Since 13 December 2026 (DIP-0051) a repository whose `.datacore/sync-phase` says `gitsync` is synced by the one door, `.datacore/lib/gitsync.py`, whichever of these commands is called; `python3 .datacore/lib/gitsync.py run` runs it directly and `gitsync.py check` shows what each repository holds that exists only here. A refusal alerts the owner; `sync-attention.txt` in the state folder lists what is still open on this machine.

### Permission issues

```bash
# Ensure sync script is executable
chmod +x sync
```

## File Structure After Installation

```
~/Data/
├── .datacore/              # System (from repo)
├── 0-personal/             # Your personal space
│   ├── org/                # GTD files (from templates)
│   │   ├── inbox.org
│   │   ├── next_actions.org
│   │   ├── someday.org
│   │   └── habits.org
│   ├── notes/              # PKM (Obsidian/Logseq)
│   ├── code/               # Projects
│   └── content/            # AI-generated
├── 1-teamname/             # Team space (optional)
├── CLAUDE.md               # Your config (from template)
├── install.yaml            # Your manifest (from example)
└── sync                    # Multi-repo sync
```

## Getting Help

- Issues: [github.com/datacore-one/datacore/issues](https://github.com/datacore-one/datacore/issues)
- Discussions: [github.com/datacore-one/datacore/discussions](https://github.com/datacore-one/datacore/discussions)

---

*For technical specifications, see the [DIP index](.datacore/dips/README.md).*
