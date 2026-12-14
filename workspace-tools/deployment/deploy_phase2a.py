"""Phase 2A deployment tool for the independent local catalog (issue #9).

Additive, guarded deployment of the merged Phase 2A files from this
repository checkout into a deployed workspace-tools tree (the Windows
laptop). The tool never touches anything outside the managed file set:

  replace  scripts/ps5_local_catalog.py   (Phase 1 deployed -> Phase 2A)
  replace  scripts/README.md              (Phase 1 deployed -> Phase 2A;
                                           one approved deployed variant
                                           is patched by appending the
                                           Phase 2A section instead)
  add      scripts/ps5_discovery.py       (new in Phase 2A)
  add      scripts/test_ps5_discovery.py  (new in Phase 2A)

Transactional rules:
- Preflight validates everything before any mutation: source payloads
  and their pins, target file states, and the target manifest (when
  present it must parse; when absent the deployment proceeds without
  manifest maintenance and says so - the maintained manifest is the
  repository tool snapshot, see the runbook).
- Deploy stages a backup of every original managed file plus a durable
  mapping.json journal BEFORE replacing the first file, then applies
  each file with an atomic write. An interruption leaves either an
  untouched target or a usable rollback transaction - never a silent
  half-state.
- Rollback treats the mapping as untrusted input: schema, provenance,
  exact target identity, permitted file set/actions and path
  containment (no absolute/traversal/linked components) are validated,
  and the ENTIRE plan is verified before any write - current content
  must match the recorded post-deploy hashes (or an already-restored
  state) and backup content the recorded pre-deploy hashes. Later user
  edits make rollback REFUSE with every file left untouched. Manifest
  restoration merges: only managed entries are restored, unrelated
  later entries are preserved.

Modes: preflight (report only), deploy (--dry-run reports the plan),
rollback. Exit code 0 means the mode completed; 2 means refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

# Upstream provenance: Phase 2A implementation head and its merge into
# feat/reconciled-on-pr1 (PR #8). The deployed content must hash to NEW.
SOURCE_COMMIT = 'b542d655cee64192f9b48bd83ffd7d49c101ba35'
MERGE_COMMIT = 'bca4dc8775db7752da453580dbc1f54ab7ae4137'

# The approved Phase 1 laptop deployment appended local documentation
# to the README (hash below); that variant is preserved and receives
# the Phase 2A section as an append (readme-phase2a-section.md), never
# a wholesale replacement with the older upstream snapshot.
APPROVED_README_VARIANT = 'b6ed21d11de6c554b37e8ca293271b448af7c561809456c2f7fd2d47e4e13474'
DELTA_PATH = Path(__file__).resolve().parent / 'readme-phase2a-section.md'

MANAGED = {
    'scripts/ps5_local_catalog.py': {
        'action': 'replace',
        'old': 'b638a373b2c85398c1deb2bb85617c1c6b11c424977f4aa14f6576d0ecae07a0',
        'new': '84b7ca6b27ece7361d0bfa6213bc6edbf88b487b127215b62b54bb731a74ed40'},
    'scripts/README.md': {
        'action': 'replace',
        'old': 'a5e40d63c271f426954fba6f13d9f704c1e8ad90770e8a9dea6d81295ff41549',
        'new': '02d457905610ac820a94f0e0a6028394779c7d99ffeecfd31e7b99ab3805c0f1',
        'old_variants': {APPROVED_README_VARIANT: 'append-delta'}},
    'scripts/ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': 'de8a9edf629ad448cb605c2b9bc87ecc21d76367e30b212868e45ac8d7799800'},
    'scripts/test_ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': '796826ea2d28a2d4331ba49932ff0ff9403c41e4f98c4b73f818cf47d8168ec5'},
}
MANIFEST = 'snapshot-sha256.json'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def repo_root():
    return Path(__file__).resolve().parents[1]


def _atomic_write(path, data):
    tmp = path.with_name(path.name + '.phase2a-tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _load_manifest(target):
    """(manifest_dict, None) or (None, problem). Absent manifest is a
    documented state, returned as ({}, None) with presence tracked by
    the caller."""
    manifest_path = target / MANIFEST
    if not manifest_path.exists():
        return None, None
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return None, f'{MANIFEST}: present but unreadable/malformed ({exc}); refusing'
    if not isinstance(manifest, dict) or not isinstance(manifest.get('files'), dict):
        return None, f'{MANIFEST}: unexpected shape (no files mapping); refusing'
    return manifest, None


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
            elif sha256(target_file) in spec.get('old_variants', {}):
                plan.append((rel, 'append-delta', 'approved deployed variant -> append phase2a section'))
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
    _manifest, problem = _load_manifest(target)
    if problem:
        problems.append(problem)
    return problems, plan


def cmd_preflight(args):
    problems, plan = preflight(args.target)
    for rel, action, state in plan:
        print(f'  {action:12} {rel}  ({state})')
    if not (args.target / MANIFEST).exists():
        print(f'  note         {MANIFEST} absent at the target root - deployment proceeds '
              'without manifest maintenance (the maintained manifest is the repository '
              'tool snapshot; see the runbook)')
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
            print(f'  {action:12} {rel}  ({state})')
        if (args.target / MANIFEST).exists():
            print('  update       snapshot-sha256.json entries for the managed files only')
        else:
            print('  note         no target manifest - none will be created or updated')
        return 0
    source = repo_root()
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = args.target / f'.phase2a-backup-{stamp}'
    backup.mkdir(parents=True)
    manifest, _problem = _load_manifest(args.target)
    mapping = {'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'status': 'prepared',
               'source_commit': SOURCE_COMMIT, 'merge_commit': MERGE_COMMIT,
               'target': str(args.target), 'files': {},
               'manifest': {'present': manifest is not None,
                            'pre_entries': {rel: (manifest['files'].get(rel) if manifest else None)
                                            for rel in MANAGED}}}
    # Stage backups and the durable journal BEFORE the first mutation.
    for rel, _action, _state in plan:
        target_file = args.target / rel
        spec = MANAGED[rel]
        mode = 'append-delta' if _state.startswith('approved deployed variant') else spec['action']
        pre = sha256(target_file) if target_file.exists() else None
        if target_file.exists():
            saved = backup / rel
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target_file, saved)
        mapping['files'][rel] = {'action': spec['action'], 'mode': mode,
                                 'pre_sha256': pre, 'post_sha256': None,
                                 'backup_copy': rel if pre else None}
    (backup / 'mapping.json').write_text(json.dumps(mapping, indent=2) + '\n')
    try:
        for rel, _action, _state in plan:
            info = mapping['files'][rel]
            target_file = args.target / rel
            if info['mode'] == 'append-delta':
                delta = DELTA_PATH.read_bytes()
                current = target_file.read_bytes()
                if b'Phase 2A' in current and delta[:64] in current:
                    payload = current  # section already appended; idempotent
                else:
                    payload = current + delta
            else:
                payload = (source / rel).read_bytes()
            _atomic_write(target_file, payload)
            info['post_sha256'] = sha256(target_file)
            expected = MANAGED[rel]['new'] if info['mode'] != 'append-delta' else info['post_sha256']
            assert info['post_sha256'] == expected
            (backup / 'mapping.json').write_text(json.dumps(mapping, indent=2) + '\n')
        if manifest is not None:
            for rel in MANAGED:
                manifest['files'][rel] = mapping['files'][rel]['post_sha256']
            _atomic_write(args.target / MANIFEST,
                          (json.dumps(manifest, indent=2) + '\n').encode())
        mapping['status'] = 'complete'
        (backup / 'mapping.json').write_text(json.dumps(mapping, indent=2) + '\n')
    except Exception as exc:
        print(f'DEPLOY INTERRUPTED: {exc}')
        print(f'a usable rollback transaction is journaled at {backup}')
        print(f'roll back with: deploy_phase2a.py rollback --target {args.target} --backup {backup}')
        return 2
    print(f'deployed Phase 2A ({SOURCE_COMMIT[:7]} via merge {MERGE_COMMIT[:7]})')
    print(f'backup + rollback mapping: {backup}')
    for rel, info in mapping['files'].items():
        print(f"  {info['mode']:12} {rel}  post={info['post_sha256'][:16]}")
    if manifest is None:
        print('  note         no target manifest existed - none created (see runbook)')
    return 0


def _contained(base, candidate):
    base = Path(base).resolve()
    resolved = Path(candidate).resolve()
    return resolved == base or base in resolved.parents


def _has_link_component(base, candidate):
    path = Path(base)
    for part in Path(candidate).parts:
        path = path / part
        if path.is_symlink():
            return True
    return False


def _validate_mapping(args):
    """Return (mapping, problems) - the mapping is untrusted input."""
    problems = []
    try:
        mapping = json.loads((args.backup / 'mapping.json').read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f'mapping unreadable/malformed: {exc}']
    if not isinstance(mapping, dict):
        return None, ['mapping is not an object']
    if mapping.get('source_commit') != SOURCE_COMMIT or mapping.get('merge_commit') != MERGE_COMMIT:
        problems.append('mapping provenance does not match this tool (wrong transaction)')
    if mapping.get('target') != str(args.target):
        problems.append('mapping was written for a different target; refusing')
    files = mapping.get('files')
    if not isinstance(files, dict) or not set(files) <= set(MANAGED):
        problems.append('mapping names files outside the managed set')
        files = {}
    for rel, info in files.items():
        if not isinstance(info, dict) or info.get('action') != MANAGED[rel]['action']:
            problems.append(f'{rel}: unexpected action in mapping')
            continue
        copy_rel = info.get('backup_copy')
        if copy_rel is not None:
            copy_path = Path(copy_rel)
            if copy_path.is_absolute() or '..' in copy_path.parts:
                problems.append(f'{rel}: backup_copy escapes the backup directory')
            elif not _contained(args.backup, args.backup / copy_rel) or \
                    _has_link_component(args.backup, copy_rel):
                problems.append(f'{rel}: backup_copy is not contained in the backup directory')
            elif not (args.backup / copy_rel).exists():
                problems.append(f'{rel}: backup copy missing')
            elif sha256(args.backup / copy_rel) != info.get('pre_sha256'):
                problems.append(f'{rel}: backup content does not match the recorded pre-deploy hash')
        target_file = args.target / rel
        if not _contained(args.target, target_file) or _has_link_component(args.target, rel):
            problems.append(f'{rel}: target path is not contained in the target tree')
    return (mapping if not problems else None), problems


def cmd_rollback(args):
    mapping, problems = _validate_mapping(args)
    if problems:
        for problem in problems:
            print(f'REFUSED: {problem}')
        return 2
    # Verify the ENTIRE plan before any write.
    restores, removals = [], []
    for rel, info in mapping['files'].items():
        target_file = args.target / rel
        current = sha256(target_file) if target_file.exists() else None
        if current == info['post_sha256']:
            (restores if info['backup_copy'] else removals).append(rel)
        elif current == info['pre_sha256']:
            pass  # already restored
        else:
            print(f'REFUSED: {rel} has changed since deployment '
                  '(matches neither the post-deploy nor the pre-deploy hash); '
                  'no file has been modified')
            return 2
    manifest_plan = None
    manifest, problem = _load_manifest(args.target)
    if problem:
        print(f'REFUSED: {problem}')
        return 2
    if mapping['manifest']['present']:
        if manifest is None:
            print('REFUSED: the manifest existed at deploy time but is now absent')
            return 2
        for rel in MANAGED:
            current_entry = manifest['files'].get(rel)
            if current_entry not in (mapping['files'][rel]['post_sha256'],
                                     mapping['manifest']['pre_entries'][rel]):
                print(f'REFUSED: manifest entry for {rel} changed since deployment; '
                      'no file has been modified')
                return 2
        manifest_plan = manifest
    for rel in restores:
        _atomic_write(args.target / rel, (args.backup / mapping['files'][rel]['backup_copy']).read_bytes())
        print(f'  restored {rel}')
    for rel in removals:
        (args.target / rel).unlink(missing_ok=True)
        print(f'  removed added file {rel}')
    if manifest_plan is not None:
        for rel in MANAGED:
            pre_entry = mapping['manifest']['pre_entries'][rel]
            if pre_entry is None:
                manifest_plan['files'].pop(rel, None)
            else:
                manifest_plan['files'][rel] = pre_entry
        _atomic_write(args.target / MANIFEST,
                      (json.dumps(manifest_plan, indent=2) + '\n').encode())
        print('  restored managed manifest entries (unrelated entries preserved)')
    print('rollback complete; verify with preflight')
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
    args.backup = args.backup.resolve()
    return cmd_rollback(args)


if __name__ == '__main__':
    raise SystemExit(main())
