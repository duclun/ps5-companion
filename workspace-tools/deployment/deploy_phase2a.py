"""Phase 2A deployment tool for the independent local catalog (issue #9).

Additive, guarded deployment of the merged Phase 2A files from this
repository checkout into a deployed workspace-tools tree (the Windows
laptop). The tool never touches anything outside the managed file set:

  replace  scripts/ps5_local_catalog.py   (Phase 1 deployed -> Phase 2A)
  replace  scripts/README.md              (Phase 1 deployed -> Phase 2A)
  add      scripts/ps5_discovery.py       (new in Phase 2A)
  add      scripts/test_ps5_discovery.py  (new in Phase 2A)

Safety rules, enforced by preflight:
- A file being replaced must hash to either the known Phase 1 deployed
  hash or the Phase 2A hash (idempotent re-run). Anything else is an
  unexpected local change and the deployment REFUSES - local edits are
  never overwritten silently. This is what protects the deployed
  adapter-v5 work and every other dirty file: they are not in the
  managed set, and this tool reads them never and writes them never.
- A file being added must not exist, or must already hash to the
  Phase 2A content.
- Before any write, a backup directory is created holding copies of the
  replaced files plus mapping.json (pre/post SHA-256 for every managed
  file, the upstream provenance, and restore instructions). Rollback is
  `deploy_phase2a.py rollback --target <tree> --backup <dir>`.
- snapshot-sha256.json in the target is updated for the managed files
  only; every other manifest entry is preserved byte-for-byte in value.

Modes: preflight (report only), deploy (--dry-run reports the plan),
rollback. Exit code 0 means the mode completed; 2 means refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time

# Upstream provenance: Phase 2A implementation head and its merge into
# feat/reconciled-on-pr1 (PR #8). The deployed content must hash to NEW.
SOURCE_COMMIT = 'b542d655cee64192f9b48bd83ffd7d49c101ba35'
MERGE_COMMIT = 'bca4dc8775db7752da453580dbc1f54ab7ae4137'

MANAGED = {
    'scripts/ps5_local_catalog.py': {
        'action': 'replace',
        'old': 'b638a373b2c85398c1deb2bb85617c1c6b11c424977f4aa14f6576d0ecae07a0',
        'new': '84b7ca6b27ece7361d0bfa6213bc6edbf88b487b127215b62b54bb731a74ed40'},
    'scripts/README.md': {
        'action': 'replace',
        'old': 'a5e40d63c271f426954fba6f13d9f704c1e8ad90770e8a9dea6d81295ff41549',
        'new': '02d457905610ac820a94f0e0a6028394779c7d99ffeecfd31e7b99ab3805c0f1'},
    'scripts/ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': 'de8a9edf629ad448cb605c2b9bc87ecc21d76367e30b212868e45ac8d7799800'},
    'scripts/test_ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': '796826ea2d28a2d4331ba49932ff0ff9403c41e4f98c4b73f818cf47d8168ec5'},
}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def repo_root():
    return Path(__file__).resolve().parents[1]


def preflight(target):
    """Return (problems, plan): plan rows are (rel, action, state)."""
    problems, plan = [], []
    source = repo_root()
    for rel, spec in MANAGED.items():
        source_file = source / rel
        if not source_file.exists() or sha256(source_file) != spec['new']:
            problems.append(f'source checkout does not hold the Phase 2A content for {rel}')
            continue
        target_file = target / rel
        if spec['action'] == 'replace':
            if not target_file.exists():
                problems.append(f'{rel}: missing from target (expected the Phase 1 deployed file)')
            elif sha256(target_file) == spec['old']:
                plan.append((rel, 'replace', 'phase1 -> phase2a'))
            elif sha256(target_file) == spec['new']:
                plan.append((rel, 'replace', 'already phase2a'))
            else:
                problems.append(f'{rel}: unexpected local change (hash matches neither the '
                                'Phase 1 deployed nor the Phase 2A content); refusing to overwrite')
        else:
            if not target_file.exists():
                plan.append((rel, 'add', 'absent -> phase2a'))
            elif sha256(target_file) == spec['new']:
                plan.append((rel, 'add', 'already phase2a'))
            else:
                problems.append(f'{rel}: a different file already exists at the add path; refusing')
    return problems, plan


def cmd_preflight(args):
    problems, plan = preflight(args.target)
    for rel, action, state in plan:
        print(f'  {action:7} {rel}  ({state})')
    for problem in problems:
        print(f'REFUSED: {problem}')
    print('preflight:', 'OK - deployment may proceed' if not problems else 'FAILED')
    return 0 if not problems else 2


def cmd_deploy(args):
    problems, plan = preflight(args.target)
    if problems:
        for problem in problems:
            print(f'REFUSED: {problem}')
        return 2
    if args.dry_run:
        print('dry-run plan (no writes):')
        for rel, action, state in plan:
            print(f'  {action:7} {rel}  ({state})')
        print('  update  snapshot-sha256.json entries for the managed files only')
        return 0
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = args.target / f'.phase2a-backup-{stamp}'
    backup.mkdir(parents=True)
    mapping = {'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
               'source_commit': SOURCE_COMMIT, 'merge_commit': MERGE_COMMIT,
               'target': str(args.target), 'files': {}}
    source = repo_root()
    for rel, spec in MANAGED.items():
        target_file = args.target / rel
        pre = sha256(target_file) if target_file.exists() else None
        if target_file.exists():
            saved = backup / rel
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target_file, saved)
        shutil.copy2(source / rel, target_file)
        post = sha256(target_file)
        assert post == spec['new'], f'post-deploy hash mismatch for {rel}'
        mapping['files'][rel] = {'action': spec['action'], 'pre_sha256': pre, 'post_sha256': post,
                                 'backup_copy': rel if pre else None}
    manifest_path = args.target / 'snapshot-sha256.json'
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        saved = backup / 'snapshot-sha256.json'
        shutil.copy2(manifest_path, saved)
        for rel in MANAGED:
            manifest['files'][rel] = MANAGED[rel]['new']
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        mapping['files']['snapshot-sha256.json'] = {'action': 'update-managed-entries',
                                                    'backup_copy': 'snapshot-sha256.json'}
    (backup / 'mapping.json').write_text(json.dumps(mapping, indent=2) + '\n')
    print(f'deployed Phase 2A ({SOURCE_COMMIT[:7]} via merge {MERGE_COMMIT[:7]})')
    print(f'backup + rollback mapping: {backup}')
    for rel, info in mapping['files'].items():
        print(f"  {info['action']:7} {rel}  post={info.get('post_sha256', '')[:16]}")
    return 0


def cmd_rollback(args):
    mapping = json.loads((args.backup / 'mapping.json').read_text())
    for rel, info in mapping['files'].items():
        target_file = args.target / rel
        if info.get('backup_copy'):
            shutil.copy2(args.backup / info['backup_copy'], target_file)
            print(f'  restored {rel}')
        elif info['action'] == 'add':
            target_file.unlink(missing_ok=True)
            print(f'  removed added file {rel}')
    print('rollback complete; verify with preflight (managed files report phase1 state or absence)')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['preflight', 'deploy', 'rollback'])
    parser.add_argument('--target', type=Path, required=True,
                        help='the deployed workspace-tools directory')
    parser.add_argument('--backup', type=Path, help='backup directory (rollback mode)')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    args.target = args.target.resolve()
    if not (args.target / 'scripts').exists():
        print(f'REFUSED: {args.target} does not look like a workspace-tools tree (no scripts/)')
        return 2
    if args.mode == 'preflight':
        return cmd_preflight(args)
    if args.mode == 'deploy':
        return cmd_deploy(args)
    if not args.backup:
        print('REFUSED: rollback requires --backup')
        return 2
    return cmd_rollback(args)


if __name__ == '__main__':
    raise SystemExit(main())
