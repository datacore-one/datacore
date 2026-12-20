---
name: today
description: Your AI Chief of Staff's morning briefing — the main product deliverable of Data
recall:
  # Per DIP-0029, engrams matching these references are injected before this command runs.
  scopes:
    - command:today
  tags:
    - today
    - daily-briefing
  query:
    - "/today briefing structure"
    - "/today personalization"
---

# Today

Your AI Chief of Staff's morning briefing. The main product deliverable of Data.

## Command Context

### Philosophy

This is not a dashboard. It is a personal briefing from someone who knows you —
your energy, your patterns, your priorities, your life. The tone is a trusted
chief of staff who also coaches: direct, warm, occasionally challenging.

The briefing tells a story in three acts:
1. **The World** — what happened while you slept (news, markets, overnight work)
2. **Your Day** — what needs you today (agenda, email, GitHub, decisions)
3. **Your Horizon** — what is coming and what matters (week ahead, strategic view)

### Design Principles

- **Personalization over information** — know the user, don't just report data
- **Coach, don't report** — gentle nudges, not bullet lists. "Your body says moderate today" not "Readiness: 72"
- **Module slots, not hardcoded sections** — modules fill slots in the narrative flow
- **News first** — set world context before personal agenda
- **Done-first** — show what Data accomplished overnight before asking for decisions
- **Capacity-aware** — every recommendation adjusted to Oura readiness
- **Future-extensible** — family, personal finance, health goals will plug in naturally

### One generator

The `## Daily Briefing` section has ONE generator: datacore-app's
`cos_reasoning.generate()`. The box runs it every morning (cos_morning ->
cos_generate, origin `box`); the app runs the same function as its fallback
when no box briefing exists (origin `app-fallback`). chief-of-staff's
`cos_journal.py` renders that artifact into the journal. /today never composes,
edits or appends to the section.

Why: two of the briefing's rules are code inside `generate()`, and a briefing a
model writes from this file passes neither. A decision scheduled weeks ago, or
one naming a release older than the shipped one, is stale and is never today's
decision (it is listed under "Stale: close or reschedule"). A count of PRs to
merge or review must equal the count in today's GitHub triage report, or the
sentence is dropped. On 2026-10-01 a composed briefing asked the owner to
decide a release that had already shipped and to merge "12 green PRs" when the
triage named one.

Steps 3-14 gather context for the conversation, the standup and the post-hooks;
what they find does not go into the `## Daily Briefing` section.

### Quick Reference

| Question | Answer |
|----------|--------|
| Output location? | Personal space journal: `0-personal/notes/journals/YYYY-MM-DD.md` |
| Nightshift outputs? | `*/0-inbox/nightshift-*.md` |
| Calendar source? | Google Calendar — multiple accounts (from `settings.local.yaml`) |
| Market phase? | Pre-computed by a timer on the executor host → `[N]-trading/0-inbox/reports/market-phase/market-phase-YYYY-MM-DD.md` (the trading space named in the registry); filed to `1-tracks/trading/reports/` after the briefing |
| What DIPs govern this? | DIP-0009 (GTD), DIP-0011 (Nightshift) |

### Cron Schedule (nightshift server, UTC)

| Time | CEST | Job |
|------|------|-----|
| 05:30 | 07:30 | `/analyze-market-phase` — trading signals for briefing |
| — | — | `/today` on nightshift: timer disabled since 2026-09-07; the box generates the briefing (see One generator) |

---

## Step 1: Create Tracked Checklist

**Before doing anything else**, start the run's checklist with the Datacore step
tracker. It works the same in every harness (Claude Code with or without its own
task tools, any MCP client, Hermes/OpenClaw agents, unattended runs), because the
checklist lives in today's personal journal, not in the harness.

```bash
python3 .datacore/modules/gtd/lib/command_steps.py resume today     # an unfinished run from earlier today? continue it
python3 .datacore/modules/gtd/lib/command_steps.py start today      # otherwise: writes every "## Step N" below as "- [ ]"
python3 .datacore/modules/gtd/lib/command_steps.py tick <run_id> 1  # this step is done
```

(Over MCP: `datacore_command_steps` with `op: resume | start | tick | status`.)

- `start` prints JSON with the `run_id`, the journal path and every step. Keep the
  `run_id`; if `previous_unfinished` is not empty, say so and ask whether to resume it.
- **Tick each step the moment it completes**: `tick <run_id> <step>` (for example
  `tick <run_id> 8b`). A step that did not run is still ticked, with the reason:
  `tick <run_id> 11 --note "not-applicable (no open positions)"`. Never tick ahead.
- `status <run_id>` shows what is done and pending. Unticked lines in the journal are
  the visible trace of an unfinished run; `resume today` picks it up.
- **Optional mirror:** if your harness has a checklist tool (Claude Code's
  TaskCreate/TaskUpdate), you may mirror the steps there for the on-screen view. The
  journal checklist stays the record; never let the mirror replace a `tick`.

---

## Step 2: Check for Existing Briefing

Check if today's briefing already exists, and whether it is a real one:

```bash
python3 .datacore/modules/chief-of-staff/lib/briefing_state.py      # NO_FILE | NO_BRIEFING | STUB | EXISTS
```

`STUB` is a `## Daily Briefing` without its narrative sections (Good Morning,
The World), e.g. the chief-of-staff agent's fallback when its writer's draft was
withheld (only a raw "Facts" list). Checking for the heading alone called that
EXISTS and would have skipped the briefing entirely.

**If EXISTS (incremental mode):**
1. Pull repos (quick sync only — step 3)
2. Read and display the existing briefing
3. Check for new commits since the briefing was written
4. If new activity found, append `## Updates since briefing` section
5. Skip to step 16 (standup generation) — this is always interactive
6. Start interactive session

**If STUB, NO_BRIEFING or NO_FILE:**
Run Step 16 now: it puts the one generator's briefing into the journal. It
pulls the box's briefing first, and generates one with `cos_reasoning.generate()`
only when the box has none. Then continue
with step 3 to gather context for the conversation. A STUB is the generator's
own plain-facts fallback; Step 16 replaces it only with a newer artifact from
the same generator, never with text composed here.

---

## Step 3: Sync Repositories

Pull latest from all repos (brings nightshift outputs from server).

```bash
python3 .datacore/lib/gitsync.py run --root ~/Data            # all repos (DIP-0051)
```

Since 13 December 2026 (DIP-0051) a repository whose `.datacore/sync-phase` says `gitsync` is synced by the one door, `.datacore/lib/gitsync.py`, whichever of these commands is called; `python3 .datacore/lib/gitsync.py run` runs it directly and `gitsync.py check` shows what each repository holds that exists only here. A refusal alerts the owner; `sync-attention.txt` in the state folder lists what is still open on this machine.

**NEVER use `git stash`, `git pull --rebase`, or `--autostash`.** When an
autostash pop conflicts, the stash is silently kept and the work is stranded
invisibly — orphaned stashes have accumulated for weeks and blocked briefing
delivery for days. This step
itself used to say `pull --rebase --autostash` two lines under that warning.

One transport does every repo (DIP-0046). It commits local work first —
findable and pushable, unlike a stash — then merges. It does not rebase:
per-writer logs are disjoint files, so a merge is a union that cannot
conflict, and rebase is what stranded 610 commits on a parked branch.

Outcomes, and what each means for the briefing:

| | |
|---|---|
| `clean` | nothing to say |
| `offline` | transient, self-clearing — local work is committed and goes out later |
| `blocked` | **surface it**: auth denied, host key untrusted, or remote gone. Never clears on its own |
| `conflict` | **surface it**: a genuine content conflict, left with markers intact for a human |
| `skipped` | repo absent from `registry/repositories.yaml`, so no rule applies |

The `rescued` outcome is retired — nothing is discarded to make a sync
succeed, so there is nothing to rescue.

---

## Step 4: Fetch Oura Vitals

**Do not call the Oura API and do not look for a token.** `.datacore/env/oura.env`
does not exist (only `oura.env.example`), and `OURA_PERSONAL_ACCESS_TOKEN` is not
indexed in the creds broker — this step used to say "read the token from
`.datacore/env/oura.env`", which is why the server briefing reported "vitals not
available" every morning while the data was already on disk.

The health module syncs Oura and Withings into
`0-personal/1-active/health-longevity/data/metrics/` on its own schedule. Read from
there via MCP:

- `datacore_health_readiness` → readiness, sleep score, sleep hours, HRV, resting HR,
  body-temperature delta, weight
- `datacore_health_metrics` (`metric`: hrv | readiness_score | sleep_score | steps |
  resting_hr | weight, `days`: N) → trend, min/max/avg, change
- `datacore_health_sync_status` → per-source `last_data_date`, `days_stale`, `status`

**Always check `datacore_health_sync_status` first.** If the source is stale
(`days_stale` > 0), say health data is NOT AVAILABLE and withhold the capacity
verdict — never present an older day's numbers as today's reading.

If MCP is unavailable, read the parquet metrics store directly at the path above.

**Readiness-to-capacity mapping:**

| Score | Level | Deep Work | Workout | Meetings |
|-------|-------|-----------|---------|----------|
| 85+ | High | 6-8h | Full | Unlimited |
| 70-84 | Moderate | 4-5h | Normal | 3-4 max |
| 55-69 | Low | 2-3h | Light only | 1-2 max |
| <55 | Recovery | 1h max | Rest | Reschedule |

---

## Step 5: Fetch Calendar Events

Query ALL configured Google Calendar accounts from `settings.local.yaml`.

```python
import yaml
from pathlib import Path

settings = yaml.safe_load((Path.home() / 'Data' / '.datacore' / 'settings.local.yaml').read_text())
accounts = settings['sync']['adapters']['calendar'].get('accounts', [])

# For each account, create adapter and fetch events
from sync.adapters.google_calendar import GoogleCalendarAdapter

all_events = []
for acct in accounts:
    adapter = GoogleCalendarAdapter(
        calendar_id=acct['calendar_id'],
        account=acct.get('name')
    )
    service = adapter._get_service()
    if service:
        # Fetch today + next 7 days, merge into all_events
        # Deduplicate by event ID (same event may appear on shared calendars)
```

Include attendee names, meeting duration, and flag prep-needed meetings.

**Event classification** — use Google Calendar `responseStatus` and metadata:

| responseStatus | Attendees | Recurring + self-created | Display as |
|----------------|-----------|--------------------------|------------|
| `accepted` | >0 | any | **Confirmed** — show in agenda timeline |
| `tentative` | >0 | any | **Tentative** — flag for decision |
| `needsAction` | >0 | any | **Unconfirmed** — highlight, needs RSVP |
| `declined` | >0 | any | Skip — don't show |
| `self-created` | 0 | yes | **Time block** — show as background context, not a meeting |
| `self-created` | 0 | no | **Personal** — show in agenda |

In the briefing agenda, prefix each meeting:
- `[C]` Confirmed → just show time + title + attendees
- `[?]` Unconfirmed → "RSVP needed" callout, include in Decisions Due
- `[T]` Tentative → mention but don't plan around it
- Time blocks → group separately: "Blocked: 17:00 Iva (recurring)"

---

## Step 6: Scan Email

Use the mail module scanner to get inbox summary:

```python
from mail.adapters.gmail import GmailAdapter
adapter = GmailAdapter({'address': GMAIL_ADDRESS})  # from settings.local.yaml
service = adapter._get_service()
```

**Goal: email inbox zero.** Classify and auto-archive noise.

| Category | Pattern | Action |
|----------|---------|--------|
| CI notifications | GitHub "Run failed/passed", own repos | Archive |
| Dependabot PRs | dependabot[bot] sender | Archive |
| Newsletters | beehiiv, substack, known senders | Archive, route interesting to research |
| Marketing/promo | Hotels, OKX, Swisscom, SaaS upsells | Archive |
| NPM publish | npm "Successfully published" | Archive |
| GA4 reports | noreply-analytics@google | Archive |
| Security advisories | GitHub security advisory | Route to GTD task |
| Accounting/payroll | Invoices, receipts, expenses | Keep — accounting |
| Team communication | Team member domains | Keep — actionable |
| External outreach | Unknown senders, pitches | Keep — needs decision |
| Calendar updates | Google Calendar invitations | Archive (in calendar) |
| Releases | GitHub Release notifications | Archive |

Report inline: "Email: 244 → 39 (205 archived)"

---

## Step 7: Scan GitHub

Use `gh` CLI across all spaces (read-only queries only):

```bash
gh pr list --search "review-requested:@me" --json number,title,url,updatedAt,mergeable,statusCheckRollup 2>/dev/null
gh pr list --author @me --json number,title,url,state 2>/dev/null
gh api notifications --jq '.[] | select(.unread)' 2>/dev/null
```

(When scanning a specific repo, pass `--repo <owner/repo>`. If a listing omits `mergeable` or `statusCheckRollup`, inspect each PR individually with `gh pr view <number> --json mergeable,statusCheckRollup`.)

**Precheck before surfacing review requests (MEM-55).** Technical pull requests must reach the owner already prechecked — never list an unchecked PR or a broken PR as ready for review:
- Inspect `mergeable` and `statusCheckRollup` for every PR awaiting review.
- Present only clean PRs (`mergeable == "MERGEABLE"` and all checks green) as ready for the owner's review.
- Any PR with a merge conflict (`CONFLICTING`), failing CI (`FAILURE`/`ERROR`), or non-green/missing checks must either be withheld from the ready list or separated and explicitly marked **not ready** with the exact blocker (e.g. `not ready: merge conflict, failing CI`).

Then check sprint files against their PRs, for every space that has sprints:

```bash
python3 .datacore/modules/roadmap/lib/sprint_files.py health --space <space>   # each space with sprints
```

**The nightly GitHub triage board.** The executor agent runs the `github-triage`
skill overnight: public repos and private repos in separate runs. It commits
`0-personal/content/reports/github-triage/<date>-<scope>.{md,board.json}`. For each board
file dated today, render it locally and open it:

```bash
python3 .datacore/skills/github-triage/triage_board.py render 0-personal/content/reports/github-triage/<date>-<scope>.board.json
open <printed path>
```

In the briefing, give one line per scope: the report's first "do first" item,
the number of decisions, and the board path. If no board for today exists, say
the nightly triage did not deliver and name the log
(`~/.datacore/state/github-triage/<date>-<scope>.log` on the nightshift host).
Never publish the board anywhere.

**Never quote a sprint item's `state` as fact without this.** A briefing once
named sprint items as open blockers "in review" whose PRs had merged months
earlier. `sprint_files` reads each repo's integration
branch (not whatever is checked out), and names expired-but-active sprints,
in-flight items in closed sprints, and in-flight items whose PR merged. An item
it calls stale is finished work: say the sprint file is behind, not that the
work is blocked.

---

## Step 8: Collect Nightshift Results

Overnight agent work comes out through **three channels**, and the briefing reports
all three. Reading only the first once called the night "Nothing to do" and
missed an agent's sprint PR, a teammate's rejection of it with follow-up issues,
and the agent's CI diagnosis on dependency PRs.

**1. The `:AI:` task queue** (the overnight runner):
- DONE tasks with :NIGHTSHIFT_COMPLETED: property in past 24h
- REVIEW tasks needing attention
- Repairs that became yours: open tasks under a `repair:` key assigned to you, or waiting for a person after three failed tries — one line each (the one job check files them; nobody is messaged per failing job)
- Output files: `*/0-inbox/nightshift-*.md`
- Summarize with quality scores

**2. Venture cadences** (the agents' scheduled jobs from each space's
`venture.yaml`, e.g. pr-review, sprint-claim, sprint-rollover, blog-post). They
never touch the `:AI:` queue. Each writes a run record:

```bash
ls */1-tracks/*/cadence-reports/*-$(date +%F).md */1-tracks/*/cadence-reports/*-$(date -v-1d +%F).md 2>/dev/null
```

Read each record's first section. Report what it did and anything it published
or opened. A run that drafted, published or queued a decision is news; a clean
skip is one word.

**3. GitHub activity by agent accounts** (PRs opened, reviews, comments), and the
humans' replies to it:

```bash
SINCE=$(date -u -v-24H +%Y-%m-%dT%H:%M:%SZ)
# <agent-account>: each agent GitHub account listed in registry/principals.yaml
gh search prs --author <agent-account> --updated ">=$SINCE" --json repository,number,title,state,url
gh search prs --commenter <agent-account> --updated ">=$SINCE" --json repository,number,title,url
```

For each agent PR, read its reviews (`gh pr view N -R repo --json reviews,comments`).
A teammate's CHANGES_REQUESTED or a new issue filed against the agent's work leads
the nightshift section: it means the agent's output was wrong, and that matters
more than anything the agent says about itself.

In the briefing, the Nightshift section has three lines in this order: what went
wrong (rejected or reverted agent work), what agents shipped (PRs, posts, reports),
and the task queue. "Nothing to do" from the runner is never the summary of the
night unless channels 2 and 3 are empty too.

### Bot & Automated Commit Activity

Show what bots and automated processes committed across all spaces in the past 24h.
This gives the user visibility into what changed while they weren't looking.

```bash
# For each space directory (root and every [0-9]*-* space):
git -C [space] log --since="24 hours ago" --oneline --all 2>/dev/null
```

Group commits by actor (nightshift, plur, bots) and by space. Present as a compact
summary in the Spaces section, e.g.:

```
**Overnight commits**: nightshift: 12 (0-personal: 6, 3-trading: 4, 2-team: 2) ·
bot: 3 (4-venture: 2, 2-team: 1) · executor: 1 (5-agents)
```

Show the commit messages (abbreviated) so the user knows WHAT changed, not just counts.

---

## Step 8b: Check the Overnight Learning Sweep

```bash
python3 ~/Data/.datacore/modules/datacortex/lib/session_learning_sweep.py --status | tail -4
tail -3 ~/.datacore/state/session-learning.log
```

The `io.datacore.session-learning` job (05:20, launchd) reads every session archived yesterday and writes the engrams. Report one line in the briefing:

```
Learning: 4 sessions swept, 7 engrams, 3 recurrences reinforced
```

**Report a stalled queue as a problem, not as silence.** If `pending` is non-zero for a day older than yesterday, the sweep failed or never ran. Say so and name the day:

```
Learning: ⚠ 6 sessions pending since 2026-08-14 — sweep has not run for 3 days
  → check ~/.datacore/state/session-learning.error.log
```

This step exists because its absence was a real bug. Wrap-up §6 deferred engram candidates to "the /today daily-review" — a step that did not exist in this command. 37 candidates accumulated unreviewed across five months before anyone noticed, because nothing was ever going to look at them. A queue with no reader is a leak; this is the reader.

**The legacy candidate backlog is separate and is not swept.** `session_learning_sweep.py --drain-candidates` lists it. Surface it once, in the first briefing after this change, then leave it alone — auto-promoting 37 unreviewed claims is what the review gate was there to prevent.

---

## Step 8c: Read the week this day belongs to

    python3 .datacore/modules/gtd/lib/weekly_plan_fragment.py read

The briefing has always started from tasks and the calendar, as if no week had
been planned. On 2026-09-09 a week was planned in detail — priorities, sequencing
thesis, metrics to move, five falsifiable predictions — and nothing read it. No
code referenced the file, this command contained zero mentions of "weekly", and
the fragment directory held only `health.json`.

The plan is now a fragment on the same contract as health. Read it, and let it
frame the day rather than restating it:

- **Focus comes from the week's priorities**, not only from what happens to be
  scheduled. A task nobody scheduled can still be the most important thing today
  if the week says so.
- **Say when the day has drifted.** If today was planned as a maker day and the
  calendar now holds three meetings, that is worth one sentence.
- **Check the predictions, do not repeat them.** They were frozen to be tested.
  If one is visibly failing on Wednesday, say so on Wednesday rather than at
  Friday's review.
- **Report the numbers against their targets** — the metrics the week meant to
  move, and where they stand now.

**A missing plan stays visibly missing.** If the read returns nothing, say the
week was not planned. Do not reconstruct one from the task list and present it as
though it were the plan — that is the failure this replaces.

**Note the age.** A plan written Monday is still the plan on Friday, but it is
not news, and a briefing that forgets the difference guides Wednesday with
Monday's assumptions after Tuesday invalidated them.

## Step 9: Compute GTD Health

```python
# Inbox count, completed yesterday, total open, oldest open,
# overdue deadlines, scheduled for today
```

Use `org_workspace_adapter.py` — never grep raw .org files.

**Evidence before "overdue".** A passed date only makes a task a candidate. For
each one, look in the journals from its date onward (and sent mail for an email
task) for a record that it was done. Record found → list it as done, naming the
record, and suggest closing it in org. No record → it stays overdue with "not
recorded" written on its own line in the briefing — never "not sent" or "not done".

---

## Step 10: Fetch News Headlines

```bash
python3 .datacore/modules/news/lib/feed_fetcher.py     # always: nothing else refreshes the Mac's copy
python3 .datacore/modules/news/lib/news_briefing.py --json   # scored items from the last 24 h, by tier
```

Always fetch. No job on the Mac refreshes headlines, and each host keeps its own
copy that never syncs (`.datacore/module-data/news/` is gitignored), so the
file is as old as the last /today run. The fetch scores every item as it stores
it (about 20 s in all).

Read the news through `news_briefing.py`, not the raw file. Its tiers hold only
scored items from the last 24 hours. Each item's score is in `relevance_score`
and its tier in `tier`. There are no `score` or `ai_score` keys, and reading them
returns None for every item. If `summary.unscored` is above 0 after the fetch,
say the scoring pass failed and quote the fetcher's "Scored this run" line.
The store itself is `0-personal/.datacore/module-data/news/data/headlines.json`
(`python3 .datacore/modules/news/lib/news_paths.py` prints the folder).

---

## Step 11: Gather Trading Data

If trading module installed:

```bash
python3 ~/.datacore/modules/trading/lib/gateio/today_summary.py --remote
```

Also read the reports waiting in the trading space's inbox. Trading reports
arrive in `[N]-trading/0-inbox/reports/`, are included in this briefing, and are
then filed (owner decision 2026-10-18):

```bash
python3 .datacore/modules/gtd/lib/inbox_reports.py list --space [N]-trading
```

The market phase analysis is one of them. The `nightshift-market-phase` timer on
the executor host computes it early each morning and publishes it to the trading
space repo: `[N]-trading/0-inbox/reports/market-phase/market-phase-YYYY-MM-DD.md`
(today's date). It reaches the Mac with the normal repo sync; if it is not
there, run `git -C [N]-trading pull --ff-only` once and look again. The timer is
its own job and does not wait for the nightshift task queue, so a paused queue
is not a reason for it to be missing. Integrate signals and suggestions into
the briefing's trading section, and give every other listed report a line in
that section: what it is and what it says.

Once the briefing is written to the journal, file exactly the reports you
listed (a report that arrived meanwhile waits for tomorrow):

```bash
python3 .datacore/modules/gtd/lib/inbox_reports.py file --space [N]-trading --to 1-tracks/trading/reports <each listed path>
```

**Learning-loop wake reports.** An agent with a nightly learning loop writes a wake
report: what the night replayed, what it changed and why. The agents and their report
paths are listed under `wake_reports` in `.datacore/settings.local.yaml` (private;
`{date}` is today). Reference each in its `section` with one line: the path, and how
many changes were applied (or "skipped" and why). Never paste a report; for a
`local_only` entry give the path and the count only. A missing file gets the entry's
`missing` line, or no line when that is null.

If there is still no report for today, write that in the trading section:
"No market-phase report for today yet." Add the reason when you can find it:
`ssh nightshift journalctl -u nightshift-market-phase.service --since today`
(read-only). A line starting `NO REPORT:` or `RETAINED:` gives it. If you cannot
check, write "reason not verified". Never leave the market phase out without
saying so.

**IMPORTANT — Educational tone for trading data:**
The user is learning trading. Raw monitoring jargon is NOT helpful. When presenting
trading data (especially BZZ anchor-drift, monitoring bands, bid-ask compression,
pattern density, etc.), always:
1. **Explain what each metric means** in plain English first
2. **Say what it means for the user's money** — is it good, bad, neutral?
3. **Give the "so what"** — does the user need to do anything?
4. Use analogies where helpful (e.g., "anchor-drift is how far BZZ price has drifted
   from your average buy price — like being underwater on a mortgage")
5. Keep raw numbers but wrap them in context: "Anchor-drift at -16.2% (your BZZ
   holdings are worth 16% less than what you paid — still in the caution zone but
   improving toward the -15% comfort threshold)"

Never output raw monitoring vocabulary without translation.

---

## Step 12: Gather Venture Data

If ventures module installed, read `venture.yaml` from each venture space.
Check cadence health, hypothesis status, budget.

---

## Step 13: Check Research Outputs

Look for completed research tasks and generated podcasts:
- `*/0-inbox/nightshift-*-research.md`
- Podcast files from NotebookLM pipeline

---

## Step 14: Execute Inline Module Hooks

Discover and execute all module hooks with `slot: inline` that contribute
content TO the briefing. Their output is woven into the appropriate section.

```python
from pathlib import Path
import yaml

modules_dir = Path.home() / "Data" / ".datacore" / "modules"
for module_yaml in modules_dir.glob("*/module.yaml"):
    with open(module_yaml) as f:
        manifest = yaml.safe_load(f)
    hook = (manifest.get("hooks") or {}).get("today")
    if hook:
        slot = hook.get("slot", "inline") if isinstance(hook, dict) else "inline"
        if slot == "inline":
            # Read hook instructions and execute
            # Output feeds into the briefing section matching the module's slot
```

**The glob above is authoritative — do not maintain a list here.**

An enumerated table drifts silently: this one listed a single module while
nineteen were registering inline hooks. To see the live set:

```bash
python3 -c "
from pathlib import Path; import yaml
for my in sorted((Path.home()/'Data/.datacore/modules').glob('*/module.yaml')):
    m = yaml.safe_load(my.read_text()) or {}
    h = (m.get('hooks') or {}).get('today')
    if h and (h.get('slot','inline') if isinstance(h,dict) else 'inline') == 'inline':
        print(m.get('name'))
"
```

Note `hooks.today` accepts three shapes: a path string (most modules), a dict
with `file`/`slot`, or a block of inline instructions (trading). Handle all
three — assuming a string raises `OSError: File name too long` on the third.

---

## Step 15: Generate Briefing

Do not write the briefing here. The one generator (`cos_reasoning.generate()`,
see One generator) already wrote it; Step 16 puts it in the journal. This step
reads it back: open today's `## Daily Briefing`, and use what steps 3-14
gathered to talk the owner through it. Where they disagree (a meeting the
briefing lacks, a count that moved since it was generated), say so in the
conversation and add it under `## Updates since briefing`; never edit the
briefing section.

### Briefing Structure

What the generator produces, for reading it. Its prompt lives in datacore-app
`daemon/datacored/adapters/cos_reasoning.py`; change the structure there.

The goal is **inbox zero across all inboxes** (email, GitHub, GTD org).
Data processes everything proactively — archive noise, route to org/research,
create tasks. The briefing only shows what remains for the user.

There is NO dedicated "What Data Did" section. The work is visible throughout.

**Data is proactive by default.** Only suggest (don't act) when:
- Sending external communications (emails, messages)
- Financial decisions or transactions
- Deleting/archiving content the user created
- Anything irreversible affecting other people

```markdown
## Daily Briefing

### Good Morning
[Coach-like opening. Reference vitals, yesterday, what was handled overnight.]

### The World
[News synthesis + market prices + trading signals. Research outputs/podcasts.]

### Your Agenda
[What needs YOU today. Meetings + tasks + actionable emails + GitHub items.
Everything else already handled. Capacity-adjusted.]

### Spaces
[Per-space: work done + GitHub triage + priorities + venture status.]

### Decisions Due
[Formal decisions + email decisions needing human input.]

### Horizon
[This week + strategic priorities.]

### Proactive Suggestions
[Things Data can do tonight with approval. External comms = draft only.]

#### Metacognition
[Knowledge base pulse from inline hook. File counts, stubs, suggested command.]

### Data's Observation
[Always last. Pattern analysis in Data's voice.]
```

### Section Details

#### Good Morning

3-5 sentences max. Reference vitals, yesterday, capacity nudge, coach element.

**Vitals detail block** (compact, below the narrative):
```
Recovery: 82 (Moderate) | Sleep: 86 | HRV: 73 | Steps yesterday: 12,721
Deep work: 4-5h | Workout: Normal | Meetings: 3-4 max
```

#### The World

Synthesized narrative, not bullet points:
1. Opening: Overall sentiment, major macro theme
2. Middle: Crypto, tech/AI developments, trading signals from market phase analysis
3. Closing: Key theme to watch today

**Tone:** Analytical, concise, professional. Like a Bloomberg terminal morning note.

#### Your Agenda

Merge meetings (from ALL calendar accounts), priority tasks, email items,
and GitHub items into one chronological + priority view.

**Capacity adjustment:**
- High (85+): 5-7 items
- Moderate (70-84): 3-5 items
- Low (55-69): 2-3 items
- Recovery (<55): 1-2 admin only

**GTD health** — compact inline:
```
GTD: 3 inbox | 236 open | 20 done yesterday | oldest: 461d (archive candidate)
```

#### Spaces

Per-space with narrative context (not commit hashes). GitHub triage integrated.
Group quiet spaces. Include venture status where applicable.

#### Horizon

This week (verify all day names via `datacore.date`), strategic priorities,
proactive suggestions for overnight work.

#### Data's Observation

Always last. Curious, analytical, no contractions, occasionally playful.
Pattern sources: productivity, habit streaks, task trends, readiness correlation.

---

## Step 16: Write to Journal

**Output location:** `0-personal/notes/journals/YYYY-MM-DD.md`

The section comes from the one generator, rendered by chief-of-staff. Pull the
box's briefing first, then render it:

```bash
python3 .datacore/modules/dev/lib/artifact_sync.py --role client
PYTHONPATH=.datacore/modules/chief-of-staff python3 -m cos journal-stub
```

The box writes the briefing every morning, and it can exist while the journal
route through Gitea is down (18 December 2026: the box's briefing was there, and
this step generated a degraded one on the Mac instead). Only when `cos_journal.py`
says there is no artifact for today, generate one with `cos_reasoning.generate()`,
then render again:

```bash
(cd 2-datacore/2-projects/datacore-app/daemon && .venv/bin/python -c "import asyncio, pathlib; from datacored.adapters import cos_reasoning as r; print(asyncio.run(r.generate(pathlib.Path.home() / 'Data'))['status'])")
```

That runs the app checkout's code; check it is on main first
(`git -C 2-datacore/2-projects/datacore-app status -sb`), and say so if it is not.
If generation does not print `ready`, find the cause in its output and fix what
you can before you tell the owner. Never write the section by hand.

**The Daily Briefing ALWAYS goes at the top** (after frontmatter).

It is ONE section: `## Daily Briefing` is the only H2 the briefing writes, and every
part of it (Good Morning, The World, Your Agenda, Spaces, Decisions Due, Horizon,
Proactive Suggestions, Data's Observation) is an H3 inside it, as in the Briefing
Structure above. A part written as its own H2 is a second briefing beside the first
(MEM-45). No other H2 goes above it — not `## Daily Summary`, not an update.

`cos_journal.py` does the placement: it creates the page when it is missing,
inserts the section after the frontmatter, or replaces the existing section
with the artifact's current content.

The `## Command steps: /today (run …)` block that step 1 wrote is not part of the
briefing: leave it where it is and never rewrite it by hand (only `tick` changes it).

**After writing:** `open <journal_path>` to launch in default editor.

---

## Step 17: Generate Standup Drafts (Interactive — Never Skipped)

For each team space where the user is a contributor:

1. Run carryover sync:
   ```bash
   python3 .datacore/modules/meetings/lib/standup_sync.py carryover \
     --space [space_path] \
     --contributor [user]
   ```
2. Read yesterday's team journal `## @{contributor}` sections for new accomplishments
3. Generate draft standup per space
4. Present to user for review and approval
5. On approval: write `## Standup` to today's journal, update yesterday's checkboxes, sync org tasks
6. On skip: proceed without posting standups

---

## Step 18: Execute Post-Hooks

Discover and execute all module hooks with `slot: post`. These run AFTER
the briefing is written.

For each module with `slot: post`:
1. Read the hook's `instructions` field or referenced command file
2. Execute the instructions
3. Log success/failure — don't block on errors

**Currently registered post-hooks:**

| Module | What it does |
|--------|-------------|
| voice-terminal | Write `_spoken.txt` only — **no audio send**; the chief-of-staff agent is the sole audio sender |
| whatsapp | Push briefing notification to mobile |

**Voice-terminal instructions:**

**Do not restate the spec here.** `SUMMARIZE_PROMPT` in
`.datacore/modules/voice-terminal/lib/speak_brief.py` is authoritative for voice,
length and structure; `voice-terminal/module.yaml` summarises it. This file used to
carry its own shorter list ("health, top priorities, meetings, market highlight,
closing thought", 120-180 words) which silently won whenever /today ran from the
command file — that is why audio briefings never covered The World and never said
whether email or GitHub triage had run. Three specs, one of them wrong, is how that
happens. Read the prompt and follow it.

1. Write the spoken summary to `{journal_dir}/{date}_spoken.txt`
   - Voice: "Data" — an android chief of staff. Precise, curious, dry by
     understatement. **No contractions, ever** ("it is", not "it's").
     **No "sir"** or any honorific — open with a plain "Good morning."
   - **About 400 words** (~2.5 min at the configured `tts_speed`). Opening/body
     movement stays to 2-3 sentences — verdict plus capacity, one supporting number
     at most. Natural sentences with commas; stacked fragments read as plodding.
     Seven movements, in order: opening + body;
     **The World** (mandatory); the day + deadlines; **what was handled** (state
     explicitly whether email triage and GitHub triage ran, and what they did —
     never leave it ambiguous); money; **the observation** (3-4 sentences on one
     real pattern from today's report, concrete, never a generic aphorism); close.
   - Numbers as spoken words: "seventy-two", not "72".
   - End with "Your full report is on your desk" or variant.
2. **Do NOT send audio.** The chief-of-staff agent's morning pipeline is the only
   sender of the audio briefing (`voice-terminal/module.yaml`:
   `telegram_delivery: false`). On the workstation, `speak_brief.py --telegram`
   sends through another agent's bot, so running it here produces a second,
   wrong-sender briefing. If the chief-of-staff audio did not arrive, say so in the
   briefing as a problem to fix; never cover for it with a workstation send.

---

## Step 19: Verify Completion

Run `python3 .datacore/modules/gtd/lib/command_steps.py status <run_id>`. Every step except
this one must be in `done`; go back and finish any that is `pending`, then
`tick <run_id> 19`. Print console summary of top 3 priorities.

---

## Module Hook System

Each installed module with a `hooks.today` entry contributes content.

**Slot mapping:**

| Module | Slot | What it provides |
|--------|------|-----------------|
| health | Good Morning | Oura vitals, capacity level |
| news | The World | Synthesized news narrative |
| trading | The World + Spaces | Market signals + bot status |
| mail | Agenda | Processed inbox, remaining items |
| github | Spaces | PRs, issues, security alerts |
| nightshift | Agenda + Spaces + Ops Health | Task results + public-repo audit status |
| research | The World + Agenda | Outputs, pending reviews |
| meetings | Agenda | Meeting prep, standup preview |
| crm | Agenda | Attendee context, follow-ups |
| ventures | Spaces | Venture portfolio status |
| analytics | Spaces | Website metrics |
| verity | Spaces | MCP server health |
| comms | Horizon | Content calendar items |
| gigs | Horizon | Concert matches from the listening library, near home |
| metacognition | inline (after Observation) | Knowledge base pulse |
| chief-of-staff | Spaces + Decisions Due | Autonomous-activity observations, sub-slot contributors |
| uk-ltd | Decisions Due | UK statutory filings close enough to matter — silent when none are |
| gordon | inline | Daily fundraise-sprint contribution |
| lens | inline | Behavioural observation and personalisation signals |
| tutor | inline | Turns the day's work into retained understanding |
| voice-terminal | post | Spoken briefing → Telegram |
| whatsapp | post | Push notification |

**This table is checked, not trusted.** `test_today_hooks_grounded.py` asserts
its module set equals the modules that actually declare `hooks.today` in their
`module.yaml`. It was written because this table had drifted to 16 rows while
20 modules registered a hook — chief-of-staff, gordon, lens and tutor were all
absent — in the same file that already warns "the glob above is authoritative
— do not maintain a list here". That warning was added for the inline-hooks
table above and this second enumeration was missed, which is the whole of bug
class 1: the fix was applied to one copy.

**Future slots:**
- `family` → Good Morning + Agenda
- `personal-finance` → The World
- `coach` → Good Morning

---

## Configuration

From `.datacore/settings.local.yaml`:

```yaml
sync:
  adapters:
    calendar:
      enabled: true
      accounts:
        - name: default
          calendar_id: YOUR_PRIMARY_CALENDAR_ID
        - name: secondary
          calendar_id: YOUR_SECONDARY_CALENDAR_ID
      days_ahead: 14

coach:
  enabled: true
  morning_checkin: true

today:
  time: "06:00"  # UTC (08:00 CEST)
  include:
    - all
```

## Output

- The one generator's briefing in the journal via `cos_journal.py` (no user confirmation needed)
- Journal opened in default editor for review
- Brief console summary of top 3 priorities
- Audio briefing sent to Telegram
- No downstream prompts or questions (except standup review)
