# Role & Module Manifest Schema (Datacore 3.0)

Datacore 3.0 standardises `operating_mode` and `authority_policy` across both `role.yaml` (and role markdown frontmatter in `.datacore/templates/roles/*.base.md`) and `module.yaml` (DIP-0022 v2). Solo Datacore, Docker Compose fleets, and K3s/KEDA enterprise hosts read one schema validated by `.datacore/lib/role_manifest.py` and `.datacore/lib/module_manifest.py`.

## `operating_mode`

| Value | Meaning | Typical Host Binding |
|---|---|---|
| `resident` | Long-lived process / always-on loop | systemd service, persistent container, K3s Deployment |
| `periodic` | Scheduled cadence or timer ticks | cron / systemd timer, K3s CronJob |
| `on-demand` | Invoked per task, webhook, or event | CLI runner, KEDA ScaledJob / queue worker |

## `authority_policy`

Structured, fail-closed mapping (unknown keys are rejected):

```yaml
operating_mode: resident
authority_policy:
  can_spend: false
  max_spend_usd: 0
  can_communicate_externally: false
  can_merge: false
  can_deploy: false
  approval_required:
    - external.send
    - spend
    - git.merge
    - deploy
  allowed_effects:
    - task.create
    - task.update
  denied_effects:
    - git.push.force
  escalates_to: principal
```

- Boolean flags (`can_spend`, `can_communicate_externally`, `can_merge`, `can_deploy`): explicit booleans.
- `max_spend_usd`: non-negative finite number; cannot be positive when `can_spend` is `false`.
- List fields (`approval_required`, `allowed_effects`, `denied_effects`): non-empty strings without whitespace or bare `*` wildcards.
- `escalates_to`: non-empty logical principal or role identifier.

Both fields are optional on existing v1/v2 manifests for full backwards compatibility, and strictly validated whenever present.
