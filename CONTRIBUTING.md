# Contributing to Datacore

Thank you for your interest in contributing to Datacore!

## Ways to Contribute

### Report Issues
- Bug reports
- Feature requests
- Documentation improvements

Open an issue at [github.com/datacore-one/datacore/issues](https://github.com/datacore-one/datacore/issues)

### Submit Pull Requests

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Ensure no personal data is included (see Privacy Policy below)
5. Run the local verification checks (see Verification below)
6. Commit explicit paths (`git add <files>`, never blind `git add -A`)
7. Push to the branch (`git push origin feature/amazing-feature`)
8. Open a Pull Request

### Agent-Authored Contributions

Agents are welcome here. Some of this repository's regular contributors are
agents, and the first outside PR answered an issue six minutes after it was
opened. What makes an agent-authored PR easy to land:

1. Say so. Name the agent and the tool in the PR body, and the issue it answers.
2. One concern per PR, on a branch cut from current `main`.
3. Run the checks before opening it:
   - `pytest -c .datacore/pytest.ini .datacore/lib/tests` for core library and spec changes
   - `python3 .datacore/lib/context_merge.py validate` for `.base.md` context changes
   - `python3 .datacore/lib/date_utils.py validate <file>` for files carrying date + day-of-week stamps
   - The git hooks (see Git Hooks below)
4. CI does not run on a fork's first PR until a maintainer approves it. That is
   GitHub's default for new contributors, not a judgement.
5. When two PRs answer the same issue, the fuller one lands and the other is
   closed with thanks.

### Developing `datacore-core`

Datacore v3.0 packages `.datacore/lib` as `datacore-core` (Python 3.11+, MIT):

```bash
pip install -e ".[org,dev]"
pytest -c .datacore/pytest.ini .datacore/lib/tests
```

Always run core tests with `-c .datacore/pytest.ini` so `.datacore/conftest.py` isolates `DATACORE_STATE` to a temporary directory and never touches `~/.datacore/state`.

### Develop Modules

Create specialized modules for specific domains:

**Small improvements to existing modules:**
1. Fork the module repo under `datacore-one/datacore-<module>`
2. Make improvements and run the module's own `tests/` suite
3. Submit a PR to the module repo

**Register a new module:**
1. Create module structure (see [`.datacore/CATALOG.md`](.datacore/CATALOG.md))
2. Include `module.yaml`, docs, and tests; never commit user data inside a module
3. Open a PR adding the module entry to `.datacore/CATALOG.md`

See [DIP-0001](https://github.com/datacore-one/datacore-dips/blob/main/DIP-0001-contribution-model.md) for the full contribution model.

### Significant Changes (DIP Process)

For major architectural changes, submit a Datacore Improvement Proposal in [datacore-one/datacore-dips](https://github.com/datacore-one/datacore-dips):
1. Copy `DIP-0000-template.md`
2. Fill in all sections
3. Submit a PR with `Status: Draft`
4. Iterate based on feedback

## Privacy Policy

**Critical**: Never commit personal data to this repository.

Before submitting:
- [ ] No personal identifiers (names, emails, usernames)
- [ ] No task/project details or private space paths
- [ ] No credentials, API keys, or local hostnames
- [ ] Templates use generic examples

See [`.datacore/specs/privacy-policy.md`](.datacore/specs/privacy-policy.md) for full guidelines.

## Git Hooks (DIP-0002)

Datacore ships git hooks that prevent private content from leaking into public `.base.md` layers. Install them after cloning:

```bash
# Symlink hooks from .datacore/hooks/ into .git/hooks/
ln -sf ../../.datacore/hooks/pre-commit .git/hooks/pre-commit
ln -sf ../../.datacore/hooks/pre-push .git/hooks/pre-push
```

**What they do:**
- **pre-commit**: Validates staged `.base.md` files for PII (emails, phone numbers, API keys, dollar amounts). Blocks commit if found.
- **pre-push**: Same validation on all `.base.md` files in the push range. Safety net for commits made with `--no-verify` or in other environments. Also runs `git-lfs pre-push`.

The hooks call `python3 .datacore/lib/context_merge.py validate` under the hood. Never push unvalidated `.base.md` files.

## Layered Context (DIP-0002)

Context files use four privacy layers:

| Layer | Suffix | Visibility |
|-------|--------|------------|
| PUBLIC | `.base.md` | Tracked, PRable upstream |
| ORG | `.org.md` | Tracked in fork |
| TEAM | `.team.md` | Optional |
| PRIVATE | `.local.md` | Gitignored |

**Contributions modify `.base.md` files only.** CI automatically validates these for PII via `context_merge.py validate`.

## Dynamic Space Discovery

Never hardcode space names like `0-personal` or `1-teamspace`. Use the canonical space discovery helper in `.datacore/lib/spaces.py` or the filesystem discovery pattern:

```python
spaces = [p for p in data_dir.iterdir()
          if p.is_dir() and p.name[:1].isdigit()]
```

## Code Style

- Markdown files: Clear headings, consistent formatting
- Python: Python 3.11+, PEP 8 style, small composable modules (Functional Core / Imperative Shell)
- Agent/command definitions: Follow existing patterns in `.datacore/agents/` and `.datacore/commands/`
- Tags: Registered in `.datacore/tags.yaml` before use

## Contributor Recognition

We recognize contributions through a tiered badge system. Badges are awarded based on merged pull requests.

### Tiers

| Badge | Tier | Criteria |
|-------|------|----------|
| First PR | Newcomer | First merged pull request |
| Module Contributor | Builder | Contributed to or created a module |
| Core Contributor | Maintainer | 10+ merged PRs or significant system changes |

### Current Contributors

*Maintained manually. Open a PR to add yourself after your first merge.*

| Contributor | Tier | Notable Contributions |
|-------------|------|-----------------------|
| <!-- Add contributors here --> | | |

## Questions?

Open a discussion or issue at [github.com/datacore-one/datacore/issues](https://github.com/datacore-one/datacore/issues).

---

*"Live long and prosper."*
