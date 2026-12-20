# Historical v2 proof project

This is the byte-preserved proof tree at main
`7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`, before the v3 audit reconciled it.
Its implementation references and recorded replay results are historical.
It does not establish properties of Datacore v3.

The owner selected a separate historical build. `source-manifest.json` records
the source revision and SHA-256 digest of every original file, including the
toolchain, build configuration, models, decisions, surveys and findings.
The active v3 gate does not import this project. It needs no new dependency.

From this directory, with the recorded Lean toolchain installed:

```sh
lake build
lake env lean AuditAll.lean
```

The v3 preservation check is `tests/test_v3_active_coverage.py` in the active
project. Historical Python replay references may point to deleted or moved
implementation code; building these proofs does not rerun those replays.
