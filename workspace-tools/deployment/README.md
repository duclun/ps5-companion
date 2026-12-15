# Phase 2A deployment handoff (issue #9)

Status: **Linux-tested handoff, awaiting Windows execution.** The
contributor environment is Linux and cannot access the Windows laptop's
deployed workspace. Nothing here claims the laptop is deployed or that
Windows checks passed; the commands below were run against a simulated
Phase 1 deployment tree on Linux and must be re-run on the laptop,
where their output becomes the deployment report.

Baseline: Phase 1 deployed (PR #6 head `fc23407`). Target content:
Phase 2A implementation head `b542d65`, merged as `bca4dc8` (PR #8).

## Managed files (the complete deployment delta)

| File | Action | Phase 1 SHA-256 (prefix) | Phase 2A SHA-256 (prefix) |
|---|---|---|---|
| `scripts/ps5_local_catalog.py` | replace | `b638a373b2c85398` | `84b7ca6b27ece736` |
| `scripts/README.md` | replace | `a5e40d63c271f426` | `02d457905610ac82` |
| `scripts/ps5_discovery.py` | add | - | `de8a9edf629ad448` |
| `scripts/test_ps5_discovery.py` | add | - | `796826ea2d28a2d4` |

`snapshot-sha256.json` is updated for these four entries only; every
other manifest entry is preserved. Nothing else is read or written -
in particular the deployed `scripts/ps5_catalog.py` (adapter v5),
downloader safeguards and all other dirty/local files are outside the
managed set, and the tool refuses rather than overwrite a managed file
whose hash matches neither the Phase 1 nor the Phase 2A content (that
is how unexpected local edits surface).

Two baseline facts learned from the actual laptop (review of PR #10):

- The deployed README is an **approved variant** of the Phase 1 README
  (SHA-256 `b6ed21d1...`): local documentation was appended during the
  Phase 1 deployment. The tool recognizes that exact hash and patches
  it by appending the Phase 2A section (`readme-phase2a-section.md`),
  preserving the local documentation; any other unknown README content
  still refuses.
- The laptop workspace root has **no top-level snapshot-sha256.json**;
  the maintained manifest is the repository tool snapshot. When the
  target tree has no manifest, preflight/deploy say so explicitly and
  proceed without manifest maintenance - it is never silently skipped,
  and no manifest is invented at the workspace root.

Deployment is transactional: backups and the mapping journal are
written before the first file changes, each file lands via an atomic
write, and rollback validates the whole plan (post/pre hashes, target
identity, path containment) before modifying anything - later user
edits make rollback refuse with every file left untouched, and
manifest restoration preserves unrelated entries.

## Procedure (Windows laptop)

```powershell
cd <repo>\workspace-tools
python deployment\deploy_phase2a.py preflight --target <deployed workspace-tools>
python deployment\deploy_phase2a.py deploy    --target <deployed workspace-tools> --dry-run
python deployment\deploy_phase2a.py deploy    --target <deployed workspace-tools>
python deployment\validate_phase2a.py --tools <deployed workspace-tools> --cli <path>\ps5-companion.exe --tmp-root C:\tmp\p2a
cd <deployed workspace-tools>
python -m unittest discover -s scripts -p "test_*.py"
```

Use a short `--tmp-root` for validation on Windows: long temporary
paths have already broken one sandbox run.

Deploy creates `.phase2a-backup-<timestamp>\` inside the target tree
with copies of every replaced file, the prior manifest, and
`mapping.json` (pre/post SHA-256 per managed file + provenance).
Rollback:

```powershell
python deployment\deploy_phase2a.py rollback --target <deployed workspace-tools> --backup <deployed workspace-tools>\.phase2a-backup-<timestamp>
```

## Linux simulation evidence (this contributor, 2026-12-14)

Simulated target: a Phase 1 tree (files at `fc23407`) in a temp dir.

- Preflight: all four files reported (`phase1 -> phase2a` / `absent ->
  phase2a`), verdict OK.
- Refusal case: appending one line to the sim's `ps5_local_catalog.py`
  made preflight fail with "unexpected local change ... refusing to
  overwrite" and exit code 2.
- Deploy: completed; post-deploy hashes match the table; the unmanaged
  `scripts/ps5_catalog.py` hash was verified unchanged before/after.
- Validation (`validate_phase2a.py`, isolated temp state, real release
  CLI): **7/7 PASS** - incomplete-on-failure, resume without
  duplication, temporary publication, enrichment candidate + override
  precedence, tampered-snapshot refusal, rollback, Rust CLI
  search/sources.
- Rollback: restored both replaced files and the manifest, removed
  both added files; a follow-up preflight again reports the Phase 1
  state.
- Full suites on the source checkout: Python 188 OK / 11 skipped
  (platform-dependent), cargo 118 passed.

## Remaining Windows steps (owner/laptop)

1. Run the procedure above against the real deployed tree; if
   preflight refuses, stop and reconcile the unexpected file by hand -
   do not force.
2. Run the full Python suite on Windows and record actual results
   (expect the hard-link and symlink environment skips/errors the
   reviewers already documented; report them as-is).
3. Confirm the release CLI used for validation is the deployed one.
4. File the output as the deployment report next to
   `reports/catalogs/2026-12-14-phase1-deployment.md`.

Boundary: deployment does **not** connect independent local-catalog
records to the existing merged storefront selection, changes no live
catalog pointers, and activates no source. Any such integration is a
separate, later decision.

## Clean install (no Phase 1 baseline)

Machines that never had the Phase 1 deployment (for example Moke's own
Linux VM) use install mode instead of the guarded upgrade - the
upgrader's expected pre-state must never be faked:

```bash
python deployment/deploy_phase2a.py install --target <deployment-root>/workspace-tools [--dry-run]
```

Install copies the full workspace-tools tree from the source checkout,
verifying every file against the source snapshot manifest, plus the
deployment tooling; it refuses if any destination file already exists
with unexpected content, and it is idempotent. It writes
`deployment-record.json` (provenance + installed hashes) into the
target and a `local-catalog.sh` entry point at the deployment root:

```
<deployment-root>/
  local-catalog.sh        # entry point (PS5_LOCAL_CATALOG_ROOT overrides state)
  workspace-tools/        # the installed tree + deployment-record.json
  catalog-state/          # persistent catalog state, created on first use
```

`./local-catalog.sh sources list`, `./local-catalog.sh discover ...`
etc. run the installed CLI against the persistent state directory.

### Upgrading an install-mode deployment

```bash
python deployment/deploy_phase2a.py upgrade --target <deployment-root>/workspace-tools [--dry-run]
python deployment/deploy_phase2a.py upgrade-rollback --target <deployment-root>/workspace-tools
```

Upgrade brings an existing clean installation to the source checkout's
current snapshot (new modules, changed files, refreshed manifest). It
first verifies the on-disk tree matches `deployment-record.json`
exactly - any unrelated edit refuses - then journals the whole change
with backups before writing, verifies post-write hashes, and rewrites
the record last as the commit point. A failed apply rolls itself back;
a stranded journal is recovered with `upgrade-rollback`. The sibling
`catalog-state/` directory is never touched.

Uninstalling is deleting the deployment root; the state directory is
the only data and can be kept separately.
