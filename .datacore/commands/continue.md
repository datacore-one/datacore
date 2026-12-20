---
name: continue
description: Resume incomplete work from continuation tasks, or find the highest-impact next action
recall:
  # Per DIP-0029
  scopes:
    - command:continue
  tags:
    - continue
    - continuation
    - bootstrap
  query:
    - "continuation task bootstrap"
    - "/continue resume"
---

# Continue

## Command Context

### When to Reference DIP-0016

**Always reference when:**
- Resuming incomplete work from previous sessions
- Finding high-impact next actions
- Loading bootstrap context from continuation tasks
- Suggesting work based on system state

**Key decisions this DIP informs:**
- Bootstrap prompt retrieval from :continuation: tasks
- Session memory queries for context
- Task prioritization (impact vs effort)

### Quick Reference

| Question | Answer |
|----------|--------|
| When to run? | Start of session, or when looking for what to work on |
| Duration? | ~1-2 minutes |
| Key output? | Loaded context, suggested next action |
| What DIPs govern this? | DIP-0016 (Session Memory), DIP-0009 (GTD) |

### Agents This Command Invokes

### Integration Points

- **DIP-0016** - Session memory retrieval
- **DIP-0009** - Task scanning and prioritization
- **/wrap-up** - Creates continuation tasks this command consumes
- **/today** - Morning complement (broader scope)

---

Resume incomplete work or find the highest-impact next action.

## CRITICAL: Task Access Pattern

**ALWAYS use org-workspace for task operations. NEVER grep raw org files.**

The GTD module's 11 MCP tools (listed in module.yaml) are NOT registered on any MCP server —
they are phantom tools. Until they are wired into the datacore MCP server, access tasks via:

1. **Python inline** (preferred for structured queries):
   ```python
   python3 -c "
   from org_workspace import OrgWorkspace, Query
   ws = OrgWorkspace()
   ws.load('/path/to/org/inbox.org')
   q = Query(ws)
   tasks = q.by_tag('continuation')  # or by_state, agenda, deadlines, etc.
   for t in tasks:
       print(f'[{t.todo}] {t.heading} scheduled={t.scheduled}')
   "
   ```

2. **CLI adapter** (for specific operations):
   ```bash
   python3 .datacore/modules/gtd/lib/org_workspace_adapter.py list --file [path] --tags continuation --states TODO
   python3 .datacore/modules/gtd/lib/org_workspace_adapter.py agenda --file [path] --days 7
   python3 .datacore/modules/gtd/lib/org_workspace_adapter.py ensure-ids --file [path]
   ```

**Why not grep?** Grep fails silently on glob mismatches, can't parse properties/tags/state,
and misses tasks. org-workspace returns structured NodeView objects with heading, todo, tags,
scheduled, properties, body, parent, children — all parsed correctly.

## Usage

```
/continue [search_term]       # Resume: find and load continuation tasks
/continue                     # Resume: show all continuations or suggest next actions
/continue --save [topic]      # Save: create continuation task, schedule next working day, then /wrap-up
```

**Examples:**
- `/continue` - Show all continuation tasks
- `/continue fairdrop` - Find continuations related to fairdrop
- `/continue --save` - Save current work as continuation and wrap up
- `/continue --save "organization deal"` - Save with explicit topic

**Also triggered by natural language:**
- "continue" / "what should I work on" / "resume" / "what's next" → **Resume mode**
- "save and continue later" / "park this" / "continue this tomorrow" → **Save mode**
- "create continuation task" / "continuation task for this" → **Inline save mode** (creates task without full /wrap-up)

**When**: Start of session (resume), or end of session (save), or mid-session (inline save)
**Duration**: ~1-2 minutes (resume), ~3-5 minutes (save, includes wrap-up), ~30 seconds (inline save)

## Context

This command has three modes:

**Resume mode** (default): You're starting a new session. Either:
1. You have unfinished work from a previous session (continuation tasks)
2. You want guidance on the highest-impact thing to work on

**Save mode** (`--save`): You're ending a session with unfinished work. This:
1. Creates a continuation task from current session context
2. Schedules it on the next working day (skips weekends)
3. Calls `/wrap-up` to complete the session

**Inline save mode** (conversational): User says "create continuation task" mid-session. This:
1. Creates a continuation task from current conversation context
2. Schedules it on the next working day (skips weekends)
3. Does NOT call `/wrap-up` — session continues
4. Uses the same Rich Task Standard format as save mode
5. Always adds `:continuation:` tag — this is critical for /continue to find it later

## Tracked Checklist Note

`/continue` has only 3-4 steps and low skip risk. No mandatory TaskCreate checklist needed. However, if using `--save` mode (which triggers `/wrap-up`), the wrap-up checklist applies — see `/wrap-up` Step 0.

## Sequence

### 0. Save Mode (--save)

If invoked with `--save`:

```
═══════════════════════════════════════════════════
CONTINUE — SAVE MODE
═══════════════════════════════════════════════════

Analyzing current session...
```

**Steps:**

0. **Archive the session — FIRST, before anything else:**

   ```bash
   python3 ~/Data/.datacore/modules/gtd/lib/session_archive.py --json
   ```

   Copies this session's transcript and every subagent transcript into
   `.datacore/state/sessions/archive/<date>/<session-id>/` and queues it for the
   nightly learning sweep (`learning_status: pending`).

   **Why here and not only in /wrap-up.** `--save` is what you run when a
   session is being cut short — which is exactly the session most likely to hold
   an unextracted correction and least likely to reach a proper close.

   The copy is idempotent and the SessionEnd hook runs it again on the way out,
   which matters: the version written *here* is necessarily incomplete (this turn
   is still being recorded), and the hook's later run overwrites it with the
   finished transcript while preserving `learning_status`. So this call is
   insurance against the hook never firing — a killed terminal, a timeout, a
   force restart — not the primary path.

   `~/.claude/projects/` is pruned; without this the transcript is gone within
   about a month. Report the returned `path` in the save confirmation. If the
   status is not `archived`, say so — silently losing the session is worse than
   a noisy save.
   Outside Claude Code the status is `not-applicable` (there is no Claude
   transcript): say "not applicable here" and carry on; it is not a failure.

1. **Summarize session context** — review conversation to extract:

   **Cross-harness handoff:** Include the original project directory and space,
   active command and arguments, checklist `run_id`, artifact paths, validation
   results, blockers and next action. These belong in the continuation task's
   CURRENT_STATUS / KEY_FILES / BOOTSTRAP fields, not only in chat history.
   On resume, inspect `datacore_command_steps` with `op: status`, that `run_id`
   and its `space` before acting; the run may belong to an earlier day. Continue
   its pending steps without repeating verified completed actions. If an action
   happened before its tick was saved, verify its artifact before repeating it.

   - What was being worked on
   - What was accomplished
   - What remains to be done
   - Key files touched or referenced

2. **Determine next working day:**
   - If today is Friday → schedule Monday
   - If today is Saturday → schedule Monday
   - If today is Sunday → schedule Monday
   - Otherwise → schedule tomorrow
   - Format: `<YYYY-MM-DD Day>`

3. **Create continuation task** in `{space}/org/inbox.org` — the inbox of the space the work was in (`org_path` from `focus_mode.py detect`; personal only when the work was personal) — using Rich Task Standard (DIP-0009 Part 3.5):

```org
*** TODO Continue: [topic or auto-generated summary]     :continuation:
SCHEDULED: <next-working-day>
:PROPERTIES:
:CREATED: [YYYY-MM-DD Day HH:MM]
:SOURCE:  conversation
:EFFORT:  [Quick/Moderate/Significant — estimate remaining work]
:CONTEXT: |
  What was being worked on and why.
:KEY_FILES: |
  - [relevant file paths from session]
:CURRENT_STATUS: |
  What was accomplished this session.
  Journal YYYY-MM-DD ## Session N: "Key progress summary"
:ACCEPTANCE_CRITERIA: |
  - What "done" looks like for remaining work
:TOOLS: |
  - Approach hints for resuming
:BOOTSTRAP: |
  [Full bootstrap prompt for next session]
  Next steps: [remaining work]
  Blockers: [any known blockers]
:END:
```

3b. **Save what the session learned as engrams** — `plur_learn`, one call per
   insight, correction or learning from this session (a user correction, a
   convention found, an approach that worked or failed, a gotcha). Each engram is
   knowledge someone could reuse on other work; never task status (what is done,
   what is next, blockers), which belongs in the task's CURRENT_STATUS and BOOTSTRAP
   fields and goes stale anywhere else. Set `scope` on every call by content: the
   space or project scope for project details, the team scope for team
   conventions, the default local scope for the owner's own preferences — never
   omit it. Tag each with `continuation` and the space, and name the task's `:ID:`
   in `source` so the lesson can be traced back. No learning this session → write
   none; never invent one to fill the step. List the written ids in the confirmation.

4. **Confirm to user:**

```
CONTINUATION SAVED
──────────────────
Task: Continue: [topic]
Scheduled: <next-working-day>
Location: {space}/org/inbox.org

Launching /wrap-up...
```

5. **Invoke `/wrap-up`** — this handles journals, learnings, sync.

#### Focus Mode Override (Save)

**If `mode: focus`:**
- Create continuation task in `{org_path}/inbox.org` (parent space's inbox, not personal)
- Set `:ASSIGNEE:` property to the contributor name
- Proceed to `/wrap-up` which will also use focus mode

---

### 0b. Inline Save Mode (conversational "create continuation task")

Triggered when the user says "create continuation task", "continuation task for this", or similar mid-session. This creates the task WITHOUT invoking /wrap-up — the session continues.

**Steps:**

1. **Extract context from conversation** — same as save mode step 1
2. **Determine next working day** — same as save mode step 2
3. **Create continuation task** in `{space}/org/inbox.org` (the inbox of the space the work was in, as in save mode) using Rich Task Standard — same format as save mode step 3. **CRITICAL: Always include the `:continuation:` tag on the heading.**
3b. **Save what the session learned as engrams** — same as save mode step 3b: `plur_learn` per insight, correction or learning, with an explicit `scope` chosen by content; never task status, which stays in the task.
4. **Confirm to user:**

```
CONTINUATION TASK CREATED
─────────────────────────
Task: Continue: [topic]
Scheduled: <next-working-day>
Location: {space}/org/inbox.org
Tag: :continuation:

Session continues.
```

**Key difference from save mode:** No /wrap-up invoked. Session stays active.

**No archive step here.** Inline save happens mid-session, so the transcript is still being written — archiving it now would capture a partial session and mark it `pending`, and the sweep would then learn from half a conversation. The SessionEnd hook archives the complete transcript when the session actually ends, and full `--save` archives because that path means the session is being closed.

**Key difference from regular task creation:** Always uses Rich Task Standard format with `:continuation:` tag, BOOTSTRAP property, and session context. A regular "create a task" request does NOT get continuation treatment unless the user explicitly says "continuation task".

---

### 1. Resume Mode — Scan for Continuation Tasks

#### Focus Mode Override (Resume)

If running from a project folder, detect focus mode first:

```bash
python3 ~/Data/.datacore/lib/focus_mode.py detect
```

**If `mode: focus`:**
1. Read yesterday's journal from the parent space: `{journal_path}/YYYY-MM-DD.md`
2. Find the contributor's `## @{contributor}` section
3. Extract the `**Continuation:**` block
4. Present continuation context to the user
5. Also run `.datacore/venv/bin/python .datacore/modules/gtd/lib/continuation_tasks.py --json` and keep the parent space's tasks assigned to the contributor (ledger first, then inbox — see below)

**If `mode: full` or `mode: none`:**
- Proceed as normal (current behavior — scan personal org files)

```
═══════════════════════════════════════════════════
CONTINUE
═══════════════════════════════════════════════════

Scanning for continuation tasks...
[Search term: {search_term or "all"}]
```

**Search the ledger first, then the inbox files — one command, NEVER grep raw org files:**

```bash
.datacore/venv/bin/python .datacore/modules/gtd/lib/continuation_tasks.py [search_term] --json
```

Tasks live in each space's ledger (DIP-0046). `org/next_actions.org` is only its
projection: on a host whose phase-1 cycle has not run it does not exist, and a
stale one misses recent tasks, so the search never reads it. The script folds
every space's ledger (open = TODO, NEXT, WAITING, REVIEW, tagged `:continuation:`),
then reads each `[space]/org/inbox.org`, where a task saved by `--save` sits
until the next ingest; an inbox task the ledger already holds is listed once.
Each result carries `source` (`ledger`/`inbox`), `space`, `id`, `state`, `title`,
`scheduled` and `bootstrap`. Without `--json` it prints one line per task.

Use the venv interpreter: the inbox half needs `org_workspace`. Under a plain
`python3` that lacks it, the script still returns the ledger tasks and says on
stderr that the inbox files were NOT searched — report that, never "none found".

**Search order:**
1. Every space's ledger (`[space]/.datacore/events/`)
2. `[space]/org/inbox.org`, all spaces

### 2a. If Continuation Tasks Found

```
CONTINUATION TASKS FOUND
────────────────────────

[If multiple matches:]
┌───┬────────────────────────────────┬────────────┬──────────┐
│ # │ Task                           │ Created    │ Space    │
├───┼────────────────────────────────┼────────────┼──────────┤
│ 1 │ Continue: ProductX v3 testing   │ 2026-01-22 │ personal │
│ 2 │ Continue: DIP-0019 impl        │ 2026-01-23 │ projectspace│
│ 3 │ Continue: Landing page A/B     │ 2026-01-20 │ teamspace│
└───┴────────────────────────────────┴────────────┴──────────┘

Select task to continue (1-3), or Enter for most recent:
> [user input]

[If single match or user selects:]
Loading continuation context...

───────────────────────────────────────────────────
BOOTSTRAP CONTEXT
───────────────────────────────────────────────────

[Display BOOTSTRAP property content from task]

If the bootstrap records an active command run, inspect it with
`datacore_command_steps` (`op: status`, saved `run_id` and `space`) before
continuing. Load the saved command and arguments through `datacore_command_run`
when needed. Reuse its checklist even if another harness or an earlier day
started it; verify existing artifacts and execute only pending work.

Context: [What was being worked on]
Progress: [What was accomplished]
Next steps: [Specific next actions]
Key files: [Relevant file paths]
Blockers: [Any known blockers]

───────────────────────────────────────────────────

Ready to continue. First step: [extracted from bootstrap]
```

**Then recall memory twice** before the first step, and show both under the bootstrap:

1. **For the task at hand** — `plur_recall_hybrid` with the task's title and
   key terms from its BOOTSTRAP, `scope` set to the task's space or project. This
   brings back what was learned on this same work: decisions, corrections,
   conventions, the content's own context.
2. **For lessons from similar work in other projects** — a second
   `plur_recall_hybrid` on the *kind* of work, not its name (e.g. "release
   checklist", "installer test", "GitHub App auth"), with no space scope, so
   engrams learned on similar work in other projects and spaces come back.
   Drop hits already shown by the first recall.

```
MEMORY
──────
This task:        [engram meaning, one line each]  (ENG-…)
Similar work:     [lesson, and the project it came from]  (ENG-…)
```

An engram that contradicts what the files now show is stale: say so, trust the
files, and give it negative `plur_feedback`. Nothing recalled → say "no memory found".

### 2b. If No Continuation Tasks Match — Fallback Search

**IMPORTANT: When a search term was provided but no `:continuation:` tasks match, search ALL tasks before falling back to suggestions.**

This handles the common case: user says `/continue megaphone` but the task exists without `:continuation:` tag (created conversationally without /wrap-up).

**Fallback search order:**
1. Search `:continuation:` tagged tasks (exact match) ← already done in 2a
2. **Search ALL tasks** matching the search term, ledger first: `python3 .datacore/lib/taskledger.py --space [space] state` for every space (open tasks are those whose `state` is not `DONE` or `CANCELLED`), then each `[space]/org/inbox.org` (title, properties, body)
3. If matches found → display them and offer to load context (same as 2a but note "no :continuation: tag")
4. If still no matches → fall back to system analysis below

```
NO CONTINUATION TASKS MATCHING "{search_term}"
───────────────────────────────────────────────

Searching all tasks...

[Use org_workspace_adapter.py list --file [org files] to query tasks as objects]
[Filter by search_term in heading, CONTEXT, KEY_FILES, BOOTSTRAP properties via NodeView]

[If matches found:]

RELATED TASKS FOUND
────────────────────
┌───┬────────────────────────────────┬────────────┬──────────────┐
│ # │ Task                           │ Status     │ Location     │
├───┼────────────────────────────────┼────────────┼──────────────┤
│ 1 │ Megaphone SaaS architecture    │ TODO       │ inbox.org    │
│ 2 │ Evaluate Megaphone templates   │ NEXT       │ ledger       │
└───┴────────────────────────────────┴────────────┴──────────────┘

Select task to continue (1-2), or Enter for most recent:
> [user input]

[Load selected task's properties — BOOTSTRAP if available, otherwise CONTEXT + KEY_FILES]
```

**If no search term was provided AND no continuation tasks exist**, fall back to system analysis:

**Tool usage for task discovery:**
- Use `gtd.agenda_view` with `states: ['NEXT', 'TODO']` to get the full task list
- Use `gtd.effort_aggregate` to show work distribution across focus areas
- Use `gtd.deadline_warnings` to surface time-sensitive items

```
NO CONTINUATION TASKS
─────────────────────

Analyzing system for high-impact next actions...

[Scan these sources:]
  - gtd.agenda_view tool (pending tasks with priority and deadline)
  - Recent journals (last 7 days - incomplete work mentions)
  - Git repos (uncommitted changes, stale branches)
  - Inbox files (unprocessed items by age)

───────────────────────────────────────────────────
SUGGESTED NEXT ACTIONS
───────────────────────────────────────────────────

Based on system analysis:

HIGH IMPACT:
┌───┬────────────────────────────────┬────────────┬──────────────┐
│ # │ Action                         │ Source     │ Why          │
├───┼────────────────────────────────┼────────────┼──────────────┤
│ 1 │ Finalize DIP-0019 impl         │ inbox.org  │ Scheduled    │
│ 2 │ Process 90 nightshift reports  │ inbox.org  │ Inbox bloat  │
└───┴────────────────────────────────┴────────────┴──────────────┘

LOW HANGING FRUIT:
┌───┬────────────────────────────────┬────────────┬──────────────┐
│ # │ Action                         │ Source     │ Why          │
├───┼────────────────────────────────┼────────────┼──────────────┤
│ 3 │ Push stale branch: feature-x   │ git        │ 2 commits    │
│ 4 │ Mark 3 DONE tasks complete     │ journal    │ Quick wins   │
└───┴────────────────────────────────┴────────────┴──────────────┘

Select action (1-4), or describe what you want to work on:
> [user input]
```

### 3. Load Context and Begin

**If continuation task selected:**
```
LOADING CONTEXT
───────────────
Reading key files from bootstrap...
  - [file 1] ✓
  - [file 2] ✓

Context loaded. You can now:
1. Ask questions about the previous work
2. Continue from the next step
3. See full task details

[Mark task as in-progress in org file]

What would you like to do first?
```

**If suggested action selected:**
```
STARTING: [Action description]
─────────────────────────────────

[Load relevant context for the action]
[Display brief summary of what's involved]

Ready to begin. [First suggested step]
```

## Prioritization Logic

When no continuation tasks exist, rank potential actions by:

### High Impact Criteria
1. **Scheduled for today/overdue** - Time-sensitive
2. **Blocking other work** - Dependency chain
3. **Priority A tasks** - Explicitly marked important
4. **Large inbox accumulation** - System health
5. **Stale drafts** - Work started but abandoned

### Low Hanging Fruit Criteria
1. **Single-step completions** - Mark DONE, push commit
2. **Small file counts** - Quick processing
3. **Clear next action** - No ambiguity
4. **Recent context** - Fresh in memory (last 3 days)

### Scoring Formula
```
Score = (Impact × 0.6) + (Ease × 0.4)

Impact:
  - Scheduled today: +3
  - Overdue: +4
  - Priority A: +3
  - Blocking others: +2
  - Inbox > 50 items: +2

Ease:
  - Single step: +3
  - Recent (< 3 days): +2
  - Has bootstrap context: +2
  - < 5 files involved: +1
```

## Continuation Task Format

Tasks created by `/wrap-up` follow the Rich Task Standard (DIP-0009 Part 3.5):

```org
*** TODO Continue: [task description]                    :continuation:
SCHEDULED: <YYYY-MM-DD Day>
:PROPERTIES:
:CREATED: [YYYY-MM-DD Day HH:MM]
:SOURCE:  conversation
:EFFORT:  [Quick/Moderate/Significant]
:CONTEXT: |
  What was being worked on and why.
:KEY_FILES: |
  - [relevant file paths]
:CURRENT_STATUS: |
  What was accomplished. Journal references.
:ACCEPTANCE_CRITERIA: |
  - What "done" looks like
:BOOTSTRAP: |
  [Full bootstrap prompt for next session]
  Next steps: [remaining work]
  Blockers: [any known blockers]
:END:
```

The `:BOOTSTRAP:` property contains session-specific resumption context. Rich Task Standard fields (CONTEXT, KEY_FILES, CURRENT_STATUS, ACCEPTANCE_CRITERIA) enable nightshift to execute continuation tasks with full context if they carry an `:AI:` tag.

## Files Referenced

**Read:**
- The ledger, `.datacore/events/` (all spaces) — via `continuation_tasks.py`
- `org/inbox.org` (all spaces)
- Recent journal entries (last 7 days)
- Git status across repos

**Update:**
- Selected task status (TODO → NEXT/in-progress)

## Automation Level

| Step | Automation |
|------|------------|
| Continuation scan | Automatic |
| Task selection | User choice (or auto if single match) |
| Bootstrap loading | Automatic |
| System analysis | Automatic (when no continuations) |
| Action suggestion | Automatic (ranked by score) |
| Context loading | Automatic |

## Examples

### Example 1: Single Continuation Match

```
> /continue productx

═══════════════════════════════════════════════════
CONTINUE
═══════════════════════════════════════════════════

Scanning for continuation tasks...
[Search term: "productx"]

Found 1 matching task:

*** TODO Continue: ProductX v3 escrow testing        :continuation:

Loading bootstrap context...

───────────────────────────────────────────────────
BOOTSTRAP CONTEXT
───────────────────────────────────────────────────

Context: Testing ProductX v3 escrow mechanism on Sepolia
Progress: Contract deployed, basic tests passing
Next steps:
  1. Test edge case: expired escrow claim
  2. Test edge case: partial release
  3. Run full integration test suite
Key files:
  - 3-partnerspace/2-projects/productx/contracts/Escrow.sol
  - 3-partnerspace/2-projects/productx/test/escrow.test.ts
Blockers: None

───────────────────────────────────────────────────

Ready to continue. First step: Test edge case for expired escrow claim.
```

### Example 2: No Continuations, System Suggests

```
> /continue

═══════════════════════════════════════════════════
CONTINUE
═══════════════════════════════════════════════════

Scanning for continuation tasks...
[Search term: all]

No continuation tasks found.

Analyzing system for high-impact next actions...

───────────────────────────────────────────────────
SUGGESTED NEXT ACTIONS
───────────────────────────────────────────────────

HIGH IMPACT:
1. Finalize all draft DIPs (scheduled Mon, Priority B)
2. Complete DIP-0017 migration - rename 4-archive (scheduled Fri, Priority A)

LOW HANGING FRUIT:
3. Push 2-projectspace branch (1 commit ahead)
4. Archive 90 nightshift reports in 1-teamspace (clear inbox)

Select action (1-4), or describe what you want to work on:
>
```

## Related

- `/wrap-up` - Session wrap-up (called automatically in save mode)
- `/today` - Morning briefing (broader scope)
- `/tomorrow` - End of day, AI delegation
