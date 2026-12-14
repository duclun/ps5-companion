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
rollback, and install (clean install of the full tree into an empty
target, for machines with no Phase 1 baseline - see cmd_install).
Exit code 0 means the mode completed; 2 means refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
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
DELTA_SHA256 = '1fae6980ea7197ebd3b93de5ed5d40ab3b35219ee4b6f47a13842ab7f48054f4'

MANAGED = {
    'scripts/ps5_local_catalog.py': {
        'action': 'replace',
        'old': 'b638a373b2c85398c1deb2bb85617c1c6b11c424977f4aa14f6576d0ecae07a0',
        'new': '9610d8c1ac950a7acd93b52440eca4c6f7f7ec630be4ba9fb88171ed3ae7e0f5'},
    'scripts/README.md': {
        'action': 'replace',
        'old': 'a5e40d63c271f426954fba6f13d9f704c1e8ad90770e8a9dea6d81295ff41549',
        'new': '02d457905610ac820a94f0e0a6028394779c7d99ffeecfd31e7b99ab3805c0f1',
        'old_variants': {APPROVED_README_VARIANT: 'append-delta'}},
    'scripts/ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': '83691b1475ce8a3b2acda0918cec7f4b91d378e05e95702ad24f79c6a5cceaa9'},
    'scripts/test_ps5_discovery.py': {
        'action': 'add',
        'old': None,
        'new': '37c4feff2458c4373b320859de45cc61fa2f76aac40df29c1c781ba3efd6d6ef'},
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
    # The managed entries are journaled verbatim at deploy time and the
    # rollback validator requires each to be null or a SHA-256 - so the
    # same rule is enforced here, before any transaction exists.
    # Unrelated entries are not inspected and are preserved as-is.
    for rel in MANAGED:
        value = manifest['files'].get(rel)
        if value is not None and not _is_hash(value):
            return None, (f'{MANIFEST}: managed entry for {rel} is neither absent '
                          'nor a SHA-256; refusing')
    return manifest, None


def _delta_bytes():
    data = DELTA_PATH.read_bytes()
    if hashlib.sha256(data).hexdigest() != DELTA_SHA256:
        raise ValueError('the Phase 2A README section file does not match its pin')
    return data


def _readme_state(target_file, spec):
    """Classify a target README: the appended approved variant is a
    deterministic already-deployed state - the file must end with the
    exact pinned delta and the preceding bytes must hash to the exact
    approved variant. Anything else is not recognized."""
    data = target_file.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest == spec['old']:
        return 'phase1'
    if digest == spec['new']:
        return 'deployed'
    if digest in spec.get('old_variants', {}):
        return 'variant'
    try:
        delta = _delta_bytes()
    except (OSError, ValueError):
        return None
    if data.endswith(delta) and \
            hashlib.sha256(data[:-len(delta)]).hexdigest() == APPROVED_README_VARIANT:
        return 'variant-deployed'
    return None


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
        if spec['action'] == 'replace' and rel == 'scripts/README.md':
            if not target_file.exists():
                problems.append(f'{rel}: missing from target (expected the Phase 1 deployed file)')
                continue
            state = _readme_state(target_file, spec)
            if state == 'phase1':
                plan.append((rel, 'replace', 'phase1 -> phase2a'))
            elif state == 'deployed':
                plan.append((rel, 'replace', 'already phase2a'))
            elif state == 'variant':
                plan.append((rel, 'append-delta', 'approved deployed variant -> append phase2a section'))
            elif state == 'variant-deployed':
                plan.append((rel, 'append-delta', 'approved variant already deployed (section appended)'))
            else:
                problems.append(f'{rel}: unexpected local change (hash matches neither the '
                                'Phase 1 deployed nor the Phase 2A content); refusing to overwrite')
            continue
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
    # Precompute and validate EVERY payload and its intended post hash
    # before any mutation, including the derived README variant, so the
    # prepared journal already knows every reachable state.
    payloads = {}
    try:
        for rel, _action, state in plan:
            target_file = args.target / rel
            if state.startswith('approved deployed variant ->'):
                payloads[rel] = target_file.read_bytes() + _delta_bytes()
            elif state.startswith('approved variant already deployed'):
                payloads[rel] = target_file.read_bytes()
            else:
                payloads[rel] = (source / rel).read_bytes()
                if hashlib.sha256(payloads[rel]).hexdigest() != MANAGED[rel]['new']:
                    print(f'REFUSED: source payload for {rel} does not match its pin')
                    return 2
    except (OSError, ValueError) as exc:
        print(f'REFUSED: cannot prepare payloads: {exc}')
        return 2
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = args.target / f'.phase2a-backup-{stamp}'
    suffix = 2
    while backup.exists():
        backup = args.target / f'.phase2a-backup-{stamp}-{suffix}'
        suffix += 1
    backup.mkdir(parents=True)
    manifest, _problem = _load_manifest(args.target)
    mapping = {'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'status': 'prepared',
               'source_commit': SOURCE_COMMIT, 'merge_commit': MERGE_COMMIT,
               'target': str(args.target), 'files': {},
               'manifest': {'present': manifest is not None,
                            'pre_entries': {rel: (manifest['files'].get(rel) if manifest else None)
                                            for rel in MANAGED}}}
    # Stage backups and the durable journal BEFORE the first mutation.
    for rel, _action, state in plan:
        target_file = args.target / rel
        spec = MANAGED[rel]
        mode = 'append-delta' if state.startswith('approved') else spec['action']
        pre = sha256(target_file) if target_file.exists() else None
        if target_file.exists():
            saved = backup / rel
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target_file, saved)
        mapping['files'][rel] = {'action': spec['action'], 'mode': mode,
                                 'pre_sha256': pre,
                                 'post_sha256': hashlib.sha256(payloads[rel]).hexdigest(),
                                 'backup_copy': rel if pre else None}
    journal = backup / 'mapping.json'
    _atomic_write(journal, (json.dumps(mapping, indent=2) + '\n').encode())
    # Self-check: the prepared journal must pass the rollback validator
    # before the first payload lands, so the tool can never create a
    # transaction its own recovery would refuse.
    _check, journal_problems = _validate_mapping(
        type('Args', (), {'target': args.target, 'backup': backup})())
    if journal_problems:
        for problem in journal_problems:
            print(f'REFUSED: prepared journal failed validation: {problem}')
        return 2
    try:
        for rel, _action, _state in plan:
            info = mapping['files'][rel]
            _atomic_write(args.target / rel, payloads[rel])
            assert sha256(args.target / rel) == info['post_sha256']
            _atomic_write(journal, (json.dumps(mapping, indent=2) + '\n').encode())
        if manifest is not None:
            for rel in MANAGED:
                manifest['files'][rel] = mapping['files'][rel]['post_sha256']
            _atomic_write(args.target / MANIFEST,
                          (json.dumps(manifest, indent=2) + '\n').encode())
        mapping['status'] = 'complete'
        _atomic_write(journal, (json.dumps(mapping, indent=2) + '\n').encode())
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


def _is_hash(value):
    return isinstance(value, str) and len(value) == 64 and \
        all(char in '0123456789abcdef' for char in value)


def _validate_mapping(args):
    """Return (mapping, problems) - the mapping is untrusted input, so
    its full schema and semantic relationships are validated: exact
    file set, hash shapes, action/mode combinations, a mandatory backup
    bound to the expected file for any non-null pre-state, and manifest
    metadata shape. Classification at rollback time follows the
    validated action + pre-state, never field truthiness."""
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
    if mapping.get('status') not in ('prepared', 'complete'):
        problems.append('mapping has an unknown transaction status')
    files = mapping.get('files')
    if not isinstance(files, dict) or set(files) != set(MANAGED):
        problems.append('mapping file set is not exactly the managed set')
        files = files if isinstance(files, dict) else {}
    manifest_meta = mapping.get('manifest')
    if not isinstance(manifest_meta, dict) or not isinstance(manifest_meta.get('present'), bool) or \
            not isinstance(manifest_meta.get('pre_entries'), dict) or \
            set(manifest_meta.get('pre_entries', {})) != set(MANAGED) or \
            any(not (value is None or _is_hash(value))
                for value in manifest_meta.get('pre_entries', {}).values()):
        problems.append('mapping manifest metadata is malformed')
    for rel, info in files.items():
        if rel not in MANAGED:
            continue
        spec = MANAGED[rel]
        if not isinstance(info, dict):
            problems.append(f'{rel}: entry is not an object')
            continue
        if info.get('action') != spec['action']:
            problems.append(f'{rel}: unexpected action in mapping')
            continue
        mode = info.get('mode')
        if mode != spec['action'] and not (mode == 'append-delta' and rel == 'scripts/README.md'):
            problems.append(f'{rel}: unexpected mode in mapping')
            continue
        pre, post = info.get('pre_sha256'), info.get('post_sha256')
        if not _is_hash(post):
            problems.append(f'{rel}: post-deploy hash missing or malformed')
        if pre is not None and not _is_hash(pre):
            problems.append(f'{rel}: pre-deploy hash malformed')
        copy_rel = info.get('backup_copy')
        if pre is not None:
            # Any existing pre-state REQUIRES a backup bound to this file.
            if copy_rel != rel:
                problems.append(f'{rel}: backup_copy must name the managed file itself '
                                'when a pre-state exists')
                continue
            copy_path = Path(copy_rel)
            if copy_path.is_absolute() or '..' in copy_path.parts:
                problems.append(f'{rel}: backup_copy escapes the backup directory')
            elif not _contained(args.backup, args.backup / copy_rel) or \
                    _has_link_component(args.backup, copy_rel):
                problems.append(f'{rel}: backup_copy is not contained in the backup directory')
            elif not (args.backup / copy_rel).exists():
                problems.append(f'{rel}: backup copy missing')
            elif sha256(args.backup / copy_rel) != pre:
                problems.append(f'{rel}: backup content does not match the recorded pre-deploy hash')
        elif copy_rel is not None:
            problems.append(f'{rel}: backup_copy present without a pre-state')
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
            # Classification follows the validated action + pre-state:
            # a backup exists exactly when a pre-state existed; removal
            # is only for added files that had no pre-state.
            if info['backup_copy'] is not None:
                restores.append(rel)
            elif info['action'] == 'add' and info['pre_sha256'] is None:
                removals.append(rel)
            else:
                print(f'REFUSED: {rel} journal entry is internally inconsistent')
                return 2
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


def _safe_rel(rel):
    """A manifest/tooling relative path is usable only when it is a
    normalized, forward-slash relative path with no traversal, drive or
    alternate-spelling tricks."""
    if not isinstance(rel, str) or not rel or '\\' in rel or ':' in rel:
        return False
    parts = rel.split('/')
    return all(part not in ('', '.', '..') for part in parts)


UPGRADE_JOURNAL = 'upgrade-journal.json'
UPGRADE_BACKUP = '.upgrade-backup'


def _validate_upgrade_journal(target, journal):
    """An upgrade journal is untrusted input, exactly like the Phase
    2A rollback journal: validate the COMPLETE transaction before any
    mutation - schema, target provenance, record binding, contained
    destinations with no linked components, backup integrity, and a
    current state that is either the pre-state, the post-state, or
    already restored. Any mismatch refuses the whole operation and
    preserves both later edits and the journal itself."""
    problems = []
    if not isinstance(journal, dict) or not set(journal) <= {
            'created_at', 'target', 'entries', 'record_pre_sha256'}:
        return ['upgrade journal has an unexpected shape']
    if journal.get('target') != str(target):
        problems.append('upgrade journal belongs to a different target')
    record_path = target / 'deployment-record.json'
    if not record_path.exists():
        problems.append('deployment record is missing')
    elif journal.get('record_pre_sha256') != sha256(record_path):
        problems.append('deployment record no longer matches the journal '
                        '(upgrade already committed or record edited)')
    if not _is_hash(journal.get('record_pre_sha256')):
        problems.append('journal record binding is not a SHA-256 hash')
    # Destinations are authorized by the deployment record's managed
    # set, not by containment alone: only files/tooling the record
    # tracks, plus the designated launcher, may ever be restored.
    managed = set()
    try:
        record = json.loads(record_path.read_text())
        files, tooling = record['files'], record['tooling']
        if not (isinstance(files, dict) and isinstance(tooling, dict)
                and all(isinstance(k, str) and _is_hash(v) for k, v in files.items())
                and all(isinstance(k, str) and _is_hash(v) for k, v in tooling.items())):
            problems.append('deployment record has a malformed files/tooling map')
        else:
            managed = {target / rel for rel in files}
            managed.add(target / 'snapshot-sha256.json')
            for rel in tooling:
                if rel == 'deployment/local-catalog.sh':
                    managed.add(target.parent / 'local-catalog.sh')
                else:
                    managed.add(target / rel)
            # The other half of the transaction plan: the manifest of
            # the checkout THIS tool belongs to (the upgrade source, or
            # the upgraded installation on a later rollback) authorizes
            # destinations the upgrade ADDED, which the old record
            # cannot know about. It is read from the tool's own tree,
            # never from the journal.
            try:
                source_manifest = json.loads(
                    (repo_root() / 'snapshot-sha256.json').read_text())
                managed |= {target / rel for rel in source_manifest['files']}
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                pass
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        problems.append('deployment record is unreadable or malformed')
    entries = journal.get('entries')
    if not isinstance(entries, list):
        return problems + ['upgrade journal entries are not a list']
    backup = target / UPGRADE_BACKUP
    launcher = target.parent / 'local-catalog.sh'
    managed.add(launcher)
    forbidden = {record_path, target / UPGRADE_JOURNAL}
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {'path', 'pre', 'post', 'backup'}:
            problems.append('upgrade journal entry has an unexpected shape')
            continue
        dest = Path(entry['path']) if isinstance(entry['path'], str) else None
        if dest is None or not dest.is_absolute():
            problems.append('upgrade journal entry path is not absolute')
            continue
        if dest in seen:
            problems.append(f'{dest}: duplicate journal destination')
            continue
        seen.add(dest)
        if dest in forbidden or _contained(backup, dest):
            problems.append(f'{dest}: destination is the transaction state itself')
            continue
        if dest not in managed:
            problems.append(f'{dest}: destination is not in the deployment '
                            'record\'s managed set')
            continue
        if dest == launcher:
            if _has_link_component(target.parent, dest.name):
                problems.append(f'{dest}: launcher destination is linked')
        elif _has_link_component(target, dest.relative_to(target)):
            problems.append(f'{dest}: destination has a linked component')
        pre, post, saved = entry['pre'], entry['post'], entry['backup']
        if not _is_hash(post) or (pre is not None and not _is_hash(pre)):
            problems.append(f'{dest}: journal hashes are malformed')
            continue
        if (pre is None) != (saved is None):
            problems.append(f'{dest}: backup reference is inconsistent with its pre-state')
            continue
        if saved is not None:
            if not re.fullmatch(r'\d+', saved):
                problems.append(f'{dest}: backup reference escapes the backup directory')
                continue
            saved_path = backup / saved
            if not saved_path.exists() or sha256(saved_path) != pre:
                problems.append(f'{dest}: backup copy is missing or corrupt')
                continue
        current = sha256(dest) if dest.exists() else None
        if current not in (pre, post):
            problems.append(f'{dest}: current content matches neither the pre-state nor '
                            'the post-state (later edit?); refusing')
    return problems


def _upgrade_restore(target, journal):
    """Undo a VALIDATED upgrade journal: restore backed-up pre-state
    bytes and remove files the upgrade added. Callers must run
    _validate_upgrade_journal first; this performs no trust decisions
    of its own. Returns a list of problems encountered."""
    problems = []
    backup = target / UPGRADE_BACKUP
    for entry in reversed(journal['entries']):
        dest = Path(entry['path'])
        try:
            if entry['pre'] is None:
                dest.unlink(missing_ok=True)
            else:
                saved = backup / entry['backup']
                _atomic_write(dest, saved.read_bytes())
                if sha256(dest) != entry['pre']:
                    problems.append(f'restore hash mismatch for {dest}')
        except OSError as exc:
            problems.append(f'restore failed for {dest}: {exc}')
    return problems


def cmd_upgrade(args):
    """Guarded upgrade of an INSTALL-mode deployment to the source
    checkout's current snapshot: the on-disk tree must match the
    deployment record exactly (any unrelated edit refuses), every new
    payload comes from the verified source manifest/tooling, the whole
    change is journaled with backups before the first write, post-write
    hashes are verified, and the deployment record is rewritten last
    as the commit point. The catalog-state directory (a sibling of the
    target) is never touched. A failed apply rolls itself back; a
    stranded journal can be rolled back with upgrade-rollback."""
    source = repo_root()
    target = args.target
    journal_path = target / UPGRADE_JOURNAL
    if journal_path.exists():
        # A journal whose record binding has moved on AND whose entries
        # all sit at their post-state is a committed transaction whose
        # cleanup was interrupted - clear it. Anything else is a live
        # pending transaction and must be rolled back explicitly.
        try:
            stale = json.loads(journal_path.read_text())
            committed = (stale.get('record_pre_sha256') != sha256(target / 'deployment-record.json')
                         and all((Path(e['path']).exists()
                                  and sha256(Path(e['path'])) == e['post'])
                                 or (not Path(e['path']).exists() and e['post'] is None)
                                 for e in stale.get('entries', [])))
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            committed = False
        if committed:
            journal_path.unlink(missing_ok=True)
            shutil.rmtree(target / UPGRADE_BACKUP, ignore_errors=True)
        else:
            print('REFUSED: a pending upgrade transaction exists; run upgrade-rollback '
                  'before starting another upgrade')
            return 2
    record_path = target / 'deployment-record.json'
    try:
        record = json.loads(record_path.read_text())
        old_files, old_tooling = record['files'], record['tooling']
        if not isinstance(old_files, dict) or not isinstance(old_tooling, dict):
            raise ValueError('record shape')
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        print(f'REFUSED: no readable install-mode deployment record at {record_path} ({exc})')
        return 2
    problems = []
    for rel, digest in {**old_files, **old_tooling}.items():
        dest = target / rel
        if not dest.exists():
            problems.append(f'{rel}: recorded file is missing; state does not match the record')
        elif sha256(dest) != digest:
            problems.append(f'{rel}: content differs from the deployment record; refusing')
    launcher_dest = target.parent / 'local-catalog.sh'
    if record.get('launcher_sha256'):
        if not launcher_dest.exists() or sha256(launcher_dest) != record['launcher_sha256']:
            problems.append('local-catalog.sh: launcher differs from the deployment record')
    try:
        manifest = json.loads((source / MANIFEST).read_text())
        pins = manifest['files']
        if not isinstance(pins, dict):
            raise ValueError('files is not a mapping')
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        print(f'REFUSED: source snapshot manifest unreadable/malformed: {exc}')
        return 2
    plan = []  # (dest, frozen bytes, post hash, pre hash or None, label)

    def stage(source_path, dest, label, recorded):
        if not _contained(target, dest) or _has_link_component(target, dest.relative_to(target)):
            problems.append(f'{label}: destination escapes the installation layout or is linked')
            return None
        if not source_path.exists():
            problems.append(f'{label}: missing from the source checkout')
            return None
        data = source_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        pre = sha256(dest) if dest.exists() else None
        if pre is not None and pre != recorded and pre != digest:
            problems.append(f'{label}: unexpected on-disk content; refusing')
        if pre == digest:
            return digest
        plan.append((dest, data, digest, pre, label))
        return digest

    new_tooling = {}
    for rel, pin in pins.items():
        if not _safe_rel(rel) or not _is_hash(pin):
            problems.append(f'manifest entry {rel!r}: invalid path or hash; refusing')
            continue
        source_file = source / rel
        if not source_file.exists() or sha256(source_file) != pin:
            problems.append(f'source file {rel} does not match the snapshot manifest')
            continue
        stage(source_file, target / rel, rel, old_files.get(rel))
    # The target manifest is bound by the record itself: its files map
    # must equal the recorded set, or the tree was edited out of band.
    target_manifest = target / MANIFEST
    if target_manifest.exists():
        try:
            current = json.loads(target_manifest.read_text())
            if current.get('files') != old_files:
                problems.append('snapshot-sha256.json: target manifest does not match the '
                                'deployment record; refusing')
            elif sha256(target_manifest) != hashlib.sha256(
                    (source / MANIFEST).read_bytes()).hexdigest():
                plan.append((target_manifest, (source / MANIFEST).read_bytes(),
                             hashlib.sha256((source / MANIFEST).read_bytes()).hexdigest(),
                             sha256(target_manifest), MANIFEST))
        except (OSError, json.JSONDecodeError):
            problems.append('snapshot-sha256.json: target manifest is unreadable; refusing')
    else:
        plan.append((target_manifest, (source / MANIFEST).read_bytes(),
                     hashlib.sha256((source / MANIFEST).read_bytes()).hexdigest(),
                     None, MANIFEST))
    tooling = source / 'deployment'
    launcher = None
    if tooling.exists():
        for path in sorted(tooling.rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            rel = str(path.relative_to(source))
            digest = stage(path, target / rel, rel, old_tooling.get(rel))
            if digest:
                new_tooling[rel] = digest
                if path.name == 'local-catalog.sh':
                    launcher = (path.read_bytes(), digest)
    if launcher is not None:
        pre = sha256(launcher_dest) if launcher_dest.exists() else None
        if pre != launcher[1]:
            plan.append((launcher_dest, launcher[0], launcher[1], pre, 'local-catalog.sh'))
    if problems:
        for problem in problems:
            print(f'REFUSED: {problem}')
        return 2
    if args.dry_run:
        print(f'dry-run upgrade plan: {len(plan)} files to update/add, state untouched')
        return 0
    if not plan:
        print('already up to date with the source snapshot; nothing to do')
        return 0
    backup = target / UPGRADE_BACKUP
    backup.mkdir(parents=True, exist_ok=True)
    entries = []
    for index, (dest, data, digest, pre, label) in enumerate(plan):
        saved = None
        if pre is not None:
            saved = f'{index}'
            (backup / saved).write_bytes(dest.read_bytes())
        entries.append({'path': str(dest), 'pre': pre, 'post': digest, 'backup': saved})
    journal = {'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'target': str(target),
               'entries': entries, 'record_pre_sha256': sha256(record_path)}
    _atomic_write(target / UPGRADE_JOURNAL, (json.dumps(journal, indent=2) + '\n').encode())
    try:
        for dest, data, digest, pre, label in plan:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(dest, data)
            if sha256(dest) != digest:
                raise OSError(f'post-write verification failed for {dest}')
        if launcher is not None and launcher_dest.exists():
            launcher_dest.chmod(0o755)
    except OSError as exc:
        validation = _validate_upgrade_journal(target, journal)
        restore_problems = validation or _upgrade_restore(target, journal)
        if not restore_problems:
            # Recovery data is released ONLY after validation and every
            # restore operation succeeded.
            (target / UPGRADE_JOURNAL).unlink(missing_ok=True)
            shutil.rmtree(backup, ignore_errors=True)
            print(f'UPGRADE FAILED: {exc}; rolled back cleanly')
        else:
            for problem in restore_problems:
                print(f'  restore problem: {problem}')
            print(f'UPGRADE FAILED: {exc}; rollback INCOMPLETE - the upgrade '
                  'journal and backups are preserved and a new upgrade stays '
                  'blocked; recover with: deploy_phase2a.py upgrade-rollback '
                  f'--target {target}')
        return 2
    new_record = dict(record)
    new_record.update({
        'files': dict(pins), 'tooling': new_tooling,
        'launcher_sha256': launcher[1] if launcher else record.get('launcher_sha256'),
        'bootstrap_tool_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'previous_bootstrap_tool_sha256': record.get('bootstrap_tool_sha256'),
        'snapshot_manifest_sha256': hashlib.sha256((source / MANIFEST).read_bytes()).hexdigest(),
        'upgraded_at': time.strftime('%Y-%m-%dT%H:%M:%S%z')})
    _atomic_write(record_path, (json.dumps(new_record, indent=2) + '\n').encode())
    (target / UPGRADE_JOURNAL).unlink(missing_ok=True)
    shutil.rmtree(backup, ignore_errors=True)
    print(f'upgraded {len(plan)} files; deployment record updated; catalog state untouched')
    return 0


def cmd_upgrade_rollback(args):
    target = args.target
    journal_path = target / UPGRADE_JOURNAL
    if not journal_path.exists():
        print('REFUSED: no upgrade journal found (nothing to roll back)')
        return 2
    try:
        journal = json.loads(journal_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f'REFUSED: upgrade journal is unreadable: {exc}')
        return 2
    problems = _validate_upgrade_journal(target, journal)
    if not problems:
        problems = _upgrade_restore(target, journal)
    if problems:
        for problem in problems:
            print(f'REFUSED: {problem}')
        return 2
    journal_path.unlink(missing_ok=True)
    shutil.rmtree(target / UPGRADE_BACKUP, ignore_errors=True)
    print('upgrade rolled back from its validated journal; deployment record untouched')
    return 0


def cmd_install(args):
    """Clean install into an empty target. Builds a COMPLETE output
    plan first - manifest-listed payloads, the manifest itself, the
    deployment tooling, the parent-level launcher and the deployment
    record - freezing every payload's bytes and hash at plan time.
    Every destination follows the same policy: absent, or identical to
    the planned bytes; anything else refuses before any write. Paths
    from the manifest are validated and contained on both sides, with
    linked components refused. After writing, every installed file is
    re-hashed and only then is the success record written, covering
    payload, tooling and launcher hashes plus this bootstrap tool's own
    hash (separately from the implementation provenance)."""
    source = repo_root()
    target = args.target
    try:
        manifest = json.loads((source / MANIFEST).read_text())
        pins = manifest['files']
        if not isinstance(pins, dict):
            raise ValueError('files is not a mapping')
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        print(f'REFUSED: source snapshot manifest unreadable/malformed: {exc}')
        return 2
    problems = []
    plan = []  # (destination Path, frozen bytes, sha256)

    def stage(source_path, dest_path, expected=None, label='file', dest_base=None):
        dest_base = target if dest_base is None else dest_base
        if not _contained(source, source_path) or _has_link_component(source, source_path.relative_to(source)):
            problems.append(f'{label}: source path escapes the source tree or is linked')
            return
        # Destination side: resolved containment inside the allowed
        # layout (the target tree, or the deployment root for the one
        # launcher file) and no linked component anywhere in the path -
        # a pre-linked child directory must not let a write escape.
        if not _contained(dest_base, dest_path) or \
                _has_link_component(dest_base, dest_path.relative_to(dest_base)):
            problems.append(f'{label}: destination escapes the installation layout or is linked')
            return
        if not source_path.exists():
            problems.append(f'{label}: missing from the source checkout')
            return
        data = source_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if expected is not None and digest != expected:
            problems.append(f'{label}: source content does not match its pin')
            return
        if dest_path.exists():
            if hashlib.sha256(dest_path.read_bytes()).hexdigest() != digest:
                problems.append(f'{label}: destination already exists with unexpected '
                                'content; refusing')
                return
        plan.append((dest_path, data, digest))

    for rel, pin in pins.items():
        if not _safe_rel(rel) or not _is_hash(pin):
            problems.append(f'manifest entry {rel!r}: invalid path or hash; refusing')
            continue
        stage(source / rel, target / rel, expected=pin, label=rel)
    stage(source / MANIFEST, target / MANIFEST, label=MANIFEST)
    tooling = source / 'deployment'
    tooling_hashes = {}
    launcher = None
    if tooling.exists():
        for path in sorted(tooling.rglob('*')):
            rel = path.relative_to(source)
            if '__pycache__' in rel.parts:
                continue
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents
                                        if parent != tooling and tooling in parent.parents):
                problems.append(f'{rel}: linked tooling paths are refused')
                continue
            if path.is_file():
                before = len(plan)
                stage(path, target / rel, label=str(rel))
                if len(plan) > before:
                    tooling_hashes[str(rel)] = plan[-1][2]
                    if path.name == 'local-catalog.sh':
                        launcher = plan[-1]
    if launcher is not None:
        dest = target.parent / 'local-catalog.sh'
        if not _contained(target.parent, dest) or _has_link_component(target.parent, dest.name):
            problems.append('local-catalog.sh: launcher destination is linked; refusing')
        elif dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != launcher[2]:
            problems.append('local-catalog.sh: a different launcher already exists at the '
                            'deployment root; refusing to overwrite it')
        else:
            plan.append((dest, launcher[1], launcher[2]))
    record_path = target / 'deployment-record.json'
    if _has_link_component(target, record_path.name):
        problems.append('deployment-record.json: destination is linked; refusing')
    if record_path.exists():
        try:
            existing = json.loads(record_path.read_text())
            if existing.get('files') != pins or existing.get('tooling') != tooling_hashes:
                problems.append('deployment-record.json: an existing record describes '
                                'different content; refusing')
        except (OSError, json.JSONDecodeError):
            problems.append('deployment-record.json: existing record is unreadable; refusing')
    if problems:
        for problem in problems:
            print(f'REFUSED: {problem}')
        return 2
    if args.dry_run:
        print(f'dry-run install plan: {len(plan)} destinations verified and staged')
        return 0
    copied = 0
    try:
        for dest_path, data, digest in plan:
            existed = dest_path.exists() and hashlib.sha256(dest_path.read_bytes()).hexdigest() == digest
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(dest_path, data)
            if hashlib.sha256(dest_path.read_bytes()).hexdigest() != digest:
                raise OSError(f'post-write verification failed for {dest_path}')
            copied += 0 if existed else 1
        launcher_dest = target.parent / 'local-catalog.sh'
        if launcher is not None and launcher_dest.exists():
            launcher_dest.chmod(0o755)
    except OSError as exc:
        print(f'INSTALL FAILED: {exc} (no success record written)')
        return 2
    record = {'created_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
              'source_commit': SOURCE_COMMIT, 'merge_commit': MERGE_COMMIT,
              'bootstrap_tool_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'target': str(target),
              'files': dict(pins),
              'tooling': tooling_hashes,
              'launcher_sha256': launcher[2] if launcher else None,
              'entry_point': str(target.parent / 'local-catalog.sh') if launcher else None,
              'state_dir': str(target.parent / 'catalog-state')}
    _atomic_write(record_path, (json.dumps(record, indent=2) + '\n').encode())
    print(f'installed workspace-tools ({copied} written, {len(plan) - copied} already present) '
          f'from {SOURCE_COMMIT[:7]} via merge {MERGE_COMMIT[:7]}')
    print(f'deployment record: {record_path}')
    if launcher:
        print(f"entry point: {record['entry_point']} (state dir: {record['state_dir']})")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['preflight', 'deploy', 'rollback', 'install',
                                         'upgrade', 'upgrade-rollback'])
    parser.add_argument('--target', type=Path, required=True,
                        help='the deployed workspace-tools directory')
    parser.add_argument('--backup', type=Path, help='backup directory (rollback mode)')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    args.target = args.target.resolve()
    if args.mode == 'install':
        return cmd_install(args)
    if args.mode == 'upgrade':
        return cmd_upgrade(args)
    if args.mode == 'upgrade-rollback':
        return cmd_upgrade_rollback(args)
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
