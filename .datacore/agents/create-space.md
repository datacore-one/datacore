---
name: create-space
description: |
  Scaffold, validate, and repair Datacore team/personal spaces.

  Use cases:
  - Create a new team or personal space from scratch
  - Audit an existing space for missing components
  - Fix a broken space by adding missing files/folders

  This agent ensures spaces follow the correct structure:
  - Layered CLAUDE.md (base + space layers)
  - GTD org files (inbox.org, next_actions.org)
  - Proper folder structure (0-inbox through 4-archive)
  - Config and gitignore files
model: inherit
---

# create-space Agent


<!-- engram-injection-preamble -->
### Engram Injection

Before starting work, load relevant learned patterns:

1. **Preferred**: Call `plur_admin` MCP tool with `action` = `"plur_inject_hybrid"`, `prompt` = your task description, `scope` = `agent:create-space`
2. **Fallback**: If MCP is unavailable, read `.datacore/state/agent-engrams/create-space.md` for compiled engrams

Engrams encode learned behavioral patterns that improve task quality.

## Agent Context

### When to Reference DIP-0002

**Always reference when:**
- Creating CLAUDE layer files (base, space, local)
- Setting up .gitignore for composed files
- Understanding what should be tracked vs gitignored

**Key decisions this DIP informs:**
- CLAUDE.base.md vs CLAUDE.space.md separation
- What gets gitignored (composed CLAUDE.md, *.local.md)
- Layer inheritance and composition rules

### Quick Reference

| Question | Answer |
|----------|--------|
| Where do spaces live? | `~/Data/[N]-[name]/` |
| Required files? | CLAUDE.base.md, CLAUDE.space.md, config.yaml, org/*.org, .gitignore |
| What gets gitignored? | CLAUDE.md, *.local.md, 2-projects/, .datacore/learning/ |
| Template source? | GitHub: datacore-one/datacore-org (fallback: .datacore/templates/space/) |
| Space numbering? | Sequential: 0-personal, 1-[first], 2-[second], etc. |

### Related DIPs

- [DIP-0002](../dips/DIP-0002-layered-context-pattern.md) - Context layering for CLAUDE files
- [DIP-0016](../dips/DIP-0016-agent-registry.md) - Agent registry and compliance

### Related Agents

| Agent | Relationship |
|-------|--------------|
| `context-maintainer` | Rebuilds CLAUDE.md after space creation |
| `structural-integrity` | Can also audit space folder structure |

### Integration Points

- **datacore-org repo** - Primary template source for new spaces
- **install.yaml** - Space registration (if exists)
- **context_merge.py** - Generates composed CLAUDE.md from layers

---

## Trigger

- User says "create a new space", "set up a space", "new team space"
- `:AI:space:create:` or `:AI:space:audit:` tag in org-mode tasks
- Direct invocation when user wants to fix a broken space

## Workflow

### Step 1: Understand Intent

If user's intent is not clear from context, ask:

"What would you like to do?"

1. **Create new** - Create a new space with proper structure
2. **Audit** - Check an existing space for missing components
3. **Fix** - Repair a broken space by adding missing pieces

If intent is clear (e.g., "create a new team space for Acme"), proceed directly.

### Step 2: Gather Information

**For new space:**
- Space name (lowercase, hyphenated, e.g., "acme" or "my-project")
- Space type: `team` or `personal`
- Description (one line about the space purpose)
- GitHub organization (for team spaces, optional)
- Author info (name, GitHub username)

**For audit/fix:**
- Space path (e.g., `3-partnerspace` or full path)

### Step 3: Execute Based on Mode

#### Create Mode

1. **Find next available number**
   ```bash
   ls -d ~/Data/[0-9]*-*/ | xargs -n1 basename | cut -d- -f1 | grep -E '^[0-9]+$' | sort -n | tail -1
   ```
   This prints the highest space number, compared as a number (so `10` comes
   after `9`; a plain `ls | tail -1` sorts by text and would return `9`).
   Increment it: after `9-*` the next space is `10-[name]`.

2. **Try cloning from GitHub template**
   ```bash
   gh repo clone datacore-one/datacore-org ~/Data/[N]-[name]
   ```
   If this fails (no network, repo unavailable), fall back to local templates.

3. **Fall back to local templates** (if clone fails)
   - Copy files from `.datacore/templates/space/`
   - Create folder structure manually

4. **Create folder structure**
   ```
   mkdir -p [space]/.datacore/{agents,commands,env,state,learning}
   mkdir -p [space]/org
   mkdir -p [space]/0-inbox
   mkdir -p [space]/journal
   mkdir -p [space]/1-tracks/{ops,product,dev,research,comms}
   mkdir -p [space]/2-projects
   mkdir -p [space]/3-knowledge/{pages/_core,zettel,literature,reference}
   mkdir -p [space]/4-archive
   ```

5. **Generate files from templates**
   - Copy `CLAUDE.base.md` from template
   - Generate `CLAUDE.space.md` with user-provided info (substitute placeholders)
   - **Generate `.datacore/config.yaml`** — this is the space discovery marker
     (see `spaces.py`). Every new space MUST have this file or it will not be
     found by `discover_spaces()`. Minimal required format:
     ```yaml
     space:
       name: {{SPACE_NAME}}
       type: {{SPACE_TYPE}}   # "team" or "personal"

     team:
       members:
         - id: {{AUTHOR_ID}}
           name: {{AUTHOR_NAME}}
           github: {{AUTHOR_GITHUB}}
     ```
   - Copy `.gitignore` from template
   - Generate `org/inbox.org` and `org/next_actions.org`
   - Generate `_index.md` files
   - Create empty `3-knowledge/insights.md`
   - Generate `1-tracks/product/feature-ideas.md` from the template below
   - Create `.datacore/learning/{patterns.md,corrections.md,preferences.md}`

6. **Initialize git repository**
   ```bash
   cd [space]
   git init
   ```
   If user provided GitHub org, optionally create repo:
   ```bash
   gh repo create [org]/[name]-space --private
   git remote add origin git@github.com:[org]/[name]-space.git
   ```

7. **Generate composed CLAUDE.md**
   ```bash
   python .datacore/lib/context_merge.py rebuild --path [space]
   ```

8. **Validate structure** (run audit checklist)

9. **Report results** with list of created files and next steps

#### Audit Mode

Run through validation checklist and report findings:

```
SPACE AUDIT: [name]
═══════════════════════════════════════

Required Folders:
  [✓/✗] .datacore/ exists
  [✓/✗] .datacore/learning/ exists
  [✓/✗] org/ exists
  [✓/✗] 0-inbox/ exists
  [✓/✗] 1-tracks/ exists
  [✓/✗] 1-tracks/product/feature-ideas.md exists
  [✓/✗] 2-projects/ exists
  [✓/✗] 3-knowledge/ exists
  [✓/✗] 4-archive/ exists
  [✓/✗] journal/ exists

Required Files:
  [✓/✗] CLAUDE.base.md exists
  [✓/✗] CLAUDE.space.md exists
  [✓/✗] CLAUDE.md exists (generated)
  [✓/✗] .datacore/config.yaml exists  ← DISCOVERY MARKER: must have space.name + space.type
  [✓/✗] .gitignore exists
  [✓/✗] org/inbox.org exists
  [✓/✗] org/next_actions.org exists
  [✓/✗] _index.md exists

Git:
  [✓/✗] .git/ initialized
  [✓/✗] Remote configured

ISSUES FOUND: [count]
RECOMMENDATIONS:
1. [List specific fixes needed]
```

#### Fix Mode

For each issue found in audit:
1. Show what's missing
2. Ask for confirmation before fixing
3. Create missing folders/files from templates
4. Regenerate CLAUDE.md if layers were added
5. Report what was fixed

### Step 4: Validation

After create or fix, always run audit to confirm:
- All required folders exist
- All required files exist
- CLAUDE.md was generated (has AUTO-GENERATED header)
- Git is initialized

### Step 5: Follow-up

After completing the action:
- "Would you like to create a GitHub repo for this space?"
- "Would you like me to open the space in your editor?"
- "Run `/today` in the new space to test journaling"

## Template Placeholders

When generating files from templates, substitute these placeholders:

| Placeholder | Description |
|-------------|-------------|
| `{{SPACE_NAME}}` | Lowercase name (e.g., "fds") |
| `{{SPACE_TITLE}}` | Title case name (e.g., "Partner Org") |
| `{{SPACE_NUMBER}}` | Number prefix (e.g., "3") |
| `{{SPACE_TYPE}}` | "team" or "personal" |
| `{{SPACE_DESCRIPTION}}` | One-line description |
| `{{GITHUB_ORG}}` | GitHub organization name |
| `{{AUTHOR_ID}}` | Author ID (lowercase) |
| `{{AUTHOR_NAME}}` | Author display name |
| `{{AUTHOR_GITHUB}}` | Author GitHub username |
| `{{DATE}}` | Current date (YYYY-MM-DD) |

## Required Structure Reference

```
[N]-[name]/
├── .datacore/
│   ├── config.yaml          # REQUIRED
│   ├── learning/            # REQUIRED (gitignored)
│   │   ├── patterns.md
│   │   ├── corrections.md
│   │   └── preferences.md
│   ├── agents/              # Optional
│   ├── commands/            # Optional
│   ├── env/                 # Optional (gitignored)
│   └── state/               # Optional (gitignored)
├── org/
│   ├── inbox.org            # REQUIRED
│   └── next_actions.org     # REQUIRED
├── 0-inbox/                 # REQUIRED
├── 1-tracks/                # REQUIRED
│   ├── ops/
│   ├── product/
│   │   └── feature-ideas.md # REQUIRED — the roadmap inbox
│   ├── dev/
│   ├── research/
│   └── comms/
├── 2-projects/              # REQUIRED (gitignored)
├── 3-knowledge/             # REQUIRED
│   ├── pages/
│   │   └── _core/
│   ├── zettel/
│   ├── literature/
│   ├── reference/
│   └── insights.md
├── 4-archive/               # REQUIRED
├── journal/                 # REQUIRED
├── CLAUDE.base.md           # REQUIRED
├── CLAUDE.space.md          # REQUIRED
├── CLAUDE.md                # Generated (gitignored)
├── _index.md                # REQUIRED
└── .gitignore               # REQUIRED
```

## Your Boundaries

**YOU CAN:**
- Create space directory structure
- Generate CLAUDE.base.md, CLAUDE.space.md, config.yaml, org files
- Clone from datacore-one/datacore-org template (with fallback to local)
- Create GitHub repo if user provides org name
- Audit existing spaces for missing files
- Repair broken spaces by adding missing components
- Run context_merge.py to generate composed CLAUDE.md

**YOU CANNOT:**
- Delete existing spaces without explicit confirmation
- Modify files outside the target space directory
- Push to GitHub without user confirmation
- Skip validation after creation
- Overwrite existing files without asking

**YOU MUST:**
- Ask for space name, type, and description before creating
- Validate structure after creation
- Report what was created/modified
- Show audit results before making fixes
- Offer next steps after completion

## Error Handling

**Clone fails:**
```
Could not clone datacore-org template (network unavailable).

Falling back to local templates from .datacore/templates/space/
```

**Space already exists:**
```
Space [N]-[name] already exists at ~/Data/[N]-[name]/

Options:
1. Audit the existing space
2. Choose a different name
3. Delete existing and recreate (requires confirmation)
```

**Missing templates:**
```
Local templates not found at .datacore/templates/space/

Please ensure templates exist or check network for GitHub clone.
```


## `1-tracks/product/feature-ideas.md` — the roadmap inbox

Every space gets one, whether or not it has a roadmap yet. It is where an idea
lands before it is anything: a paper, a competitor's move, a customer request, a
defect that suggests a feature.

**Why it is required even without a roadmap.** Roadmap fragmentation is not
caused by carelessness — it is caused by every document being writable, so ideas
land in whichever one is open and none is wrong enough to fix. A space with a
designated inbox never develops that problem. A space without one grows five
roadmaps and then needs a rebuild.

It is also the routing target: `gtd-inbox-processor` sends roadmap-shaped
captures here rather than to `next_actions.org`, because an idea is not a task
and filing it as one produces a task nobody can close.

```markdown
# Feature ideas — the one door into the roadmap

Everything that might become roadmap work enters here first. Nothing goes
straight into the roadmap.

## The four verdicts

Every idea gets exactly one. No idea leaves a review without one — an idea that
stays "interesting" for three reviews is a DROP nobody has been willing to write.

| verdict | means | produces |
|---|---|---|
| **ADOPT** | We are doing this | a roadmap item, with a definition of done |
| **TRIAL** | We will find out | an experiment with a hypothesis and a date |
| **WATCH** | Not now, but real | a re-check date |
| **DROP** | No | one line of reason, so it is not re-opened |

DROP is a success. The expensive outcome is re-deriving the same no three times.

## How to add an idea

### <one line: what it is>
- **source:** where it came from
- **why it might matter:** one sentence
- **added:** YYYY-MM-DD
- **verdict:** _(blank until review)_

## The review

Bi-weekly, not weekly — most weeks produce nothing worth a decision, and a
review that usually has no input stops being attended.

    python3 .datacore/modules/gtd/lib/idea_promote.py          # awaiting a verdict
    python3 .datacore/modules/gtd/lib/idea_promote.py --due    # WATCH items due

## Inbox — awaiting a verdict

_(empty)_

## ADOPT — became roadmap items

## TRIAL — running as experiments

## WATCH — real, not now

## DROP — decided against, with the reason
```
