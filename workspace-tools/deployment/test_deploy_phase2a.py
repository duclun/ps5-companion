"""Regression tests for the Phase 2A deployment tool (issue #9 review).

The tool's pins are patched with synthetic contents so the recovery
semantics are tested without the real deployment payloads: transactional
deploy, journaled interruption, validated rollback, untrusted mappings,
and the approved README variant append.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import deploy_phase2a as deploy


def sha(data):
    return hashlib.sha256(data).hexdigest()


OLD_LOCAL = b'phase1 local catalog\n'
NEW_LOCAL = b'phase2a local catalog\n'
OLD_README = b'# tools\nphase1 docs\n'
NEW_README = OLD_README + b'\n### Phase 2A section\nmore docs\n'
DELTA = b'\n### Phase 2A section\nmore docs\n'
VARIANT_README = OLD_README + b'local laptop documentation\n'
NEW_DISCOVERY = b'phase2a discovery\n'
NEW_TEST = b'phase2a tests\n'


class DeployCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.source = self.tmp / 'repo' / 'workspace-tools'
        self.target = self.tmp / 'deployed' / 'workspace-tools'
        for root, files in ((self.source, {'scripts/ps5_local_catalog.py': NEW_LOCAL,
                                           'scripts/README.md': NEW_README,
                                           'scripts/ps5_discovery.py': NEW_DISCOVERY,
                                           'scripts/test_ps5_discovery.py': NEW_TEST}),
                            (self.target, {'scripts/ps5_local_catalog.py': OLD_LOCAL,
                                           'scripts/README.md': OLD_README})):
            for rel, data in files.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        manifest = {'files': {'scripts/ps5_local_catalog.py': sha(OLD_LOCAL),
                              'scripts/README.md': sha(OLD_README),
                              'scripts/ps5_catalog.py': 'unmanaged-entry'}}
        (self.target / 'snapshot-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')
        managed = {
            'scripts/ps5_local_catalog.py': {'action': 'replace', 'old': sha(OLD_LOCAL), 'new': sha(NEW_LOCAL)},
            'scripts/README.md': {'action': 'replace', 'old': sha(OLD_README), 'new': sha(NEW_README),
                                  'old_variants': {sha(VARIANT_README): 'append-delta'}},
            'scripts/ps5_discovery.py': {'action': 'add', 'old': None, 'new': sha(NEW_DISCOVERY)},
            'scripts/test_ps5_discovery.py': {'action': 'add', 'old': None, 'new': sha(NEW_TEST)},
        }
        self.delta_file = self.tmp / 'delta.md'
        self.delta_file.write_bytes(DELTA)
        patchers = [mock.patch.object(deploy, 'MANAGED', managed),
                    mock.patch.object(deploy, 'repo_root', lambda: self.source),
                    mock.patch.object(deploy, 'DELTA_PATH', self.delta_file),
                    mock.patch.object(deploy, 'DELTA_SHA256', sha(DELTA)),
                    mock.patch.object(deploy, 'APPROVED_README_VARIANT', sha(VARIANT_README))]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def args(self, mode, **kwargs):
        base = {'mode': mode, 'target': self.target, 'backup': None, 'dry_run': False}
        base.update(kwargs)
        return type('Args', (), base)()

    def deploy_ok(self):
        self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 0)
        backups = list(self.target.glob('.phase2a-backup-*'))
        self.assertEqual(len(backups), 1)
        return backups[0]

    def test_happy_path_deploy_and_rollback(self):
        backup = self.deploy_ok()
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)
        manifest = json.loads((self.target / 'snapshot-sha256.json').read_text())
        self.assertEqual(manifest['files']['scripts/ps5_catalog.py'], 'unmanaged-entry')
        self.assertEqual(manifest['files']['scripts/ps5_discovery.py'], sha(NEW_DISCOVERY))
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 0)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), OLD_LOCAL)
        self.assertFalse((self.target / 'scripts/ps5_discovery.py').exists())
        manifest = json.loads((self.target / 'snapshot-sha256.json').read_text())
        self.assertEqual(manifest['files']['scripts/ps5_local_catalog.py'], sha(OLD_LOCAL))
        self.assertNotIn('scripts/ps5_discovery.py', manifest['files'])
        self.assertEqual(manifest['files']['scripts/ps5_catalog.py'], 'unmanaged-entry')

    def test_malformed_manifest_refuses_before_any_mutation(self):
        (self.target / 'snapshot-sha256.json').write_text('{ not json')
        before = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 2)
        after = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_interrupted_deploy_leaves_a_usable_rollback(self):
        real_write = deploy._atomic_write
        calls = {'count': 0}

        def failing_write(path, data):
            calls['count'] += 1
            if calls['count'] == 2:
                raise OSError('simulated interruption')
            return real_write(path, data)

        with mock.patch.object(deploy, '_atomic_write', failing_write):
            self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 2)
        backups = list(self.target.glob('.phase2a-backup-*'))
        self.assertEqual(len(backups), 1)
        mapping = json.loads((backups[0] / 'mapping.json').read_text())
        self.assertEqual(mapping['status'], 'prepared')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backups[0])), 0)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), OLD_LOCAL)
        self.assertFalse((self.target / 'scripts/ps5_discovery.py').exists())

    def test_rollback_refuses_after_later_user_edits(self):
        backup = self.deploy_ok()
        edited = self.target / 'scripts/ps5_discovery.py'
        edited.write_bytes(NEW_DISCOVERY + b'user edit\n')
        module = self.target / 'scripts/ps5_local_catalog.py'
        manifest_path = self.target / 'snapshot-sha256.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['files']['brand-new-unrelated'] = 'kept'
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        snapshot = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)
        after = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        self.assertEqual(snapshot, after)

    def test_rollback_refuses_wrong_target_and_traversal(self):
        backup = self.deploy_ok()
        other = self.tmp / 'other' / 'workspace-tools'
        (other / 'scripts').mkdir(parents=True)
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', target=other, backup=backup)), 2)
        mapping_path = backup / 'mapping.json'
        mapping = json.loads(mapping_path.read_text())
        mapping['files']['scripts/ps5_discovery.py']['backup_copy'] = '../outside.txt'
        mapping_path.write_text(json.dumps(mapping, indent=2) + '\n')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)

    def test_rollback_refuses_modified_backup_bytes(self):
        backup = self.deploy_ok()
        saved = backup / 'scripts/ps5_local_catalog.py'
        saved.write_bytes(b'tampered backup')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)

    def test_interruption_after_replacement_still_rolls_back(self):
        real_write = deploy._atomic_write
        state = {'written': False}

        def write_then_raise(path, data):
            result = real_write(path, data)
            if path.name == 'ps5_local_catalog.py' and not state['written']:
                state['written'] = True
                raise OSError('interrupted immediately after replacement')
            return result

        with mock.patch.object(deploy, '_atomic_write', write_then_raise):
            self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 2)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)
        backups = list(self.target.glob('.phase2a-backup-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backups[0])), 0)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), OLD_LOCAL)

    def test_interruption_during_journal_rewrite_keeps_recovery(self):
        real_write = deploy._atomic_write
        calls = {'journal': 0}

        def flaky_write(path, data):
            if path.name == 'mapping.json':
                calls['journal'] += 1
                if calls['journal'] == 2:
                    raise OSError('interrupted during journal rewrite')
            return real_write(path, data)

        with mock.patch.object(deploy, '_atomic_write', flaky_write):
            self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 2)
        backups = list(self.target.glob('.phase2a-backup-*'))
        mapping = json.loads((backups[0] / 'mapping.json').read_text())
        self.assertEqual(mapping['files']['scripts/ps5_local_catalog.py']['post_sha256'], sha(NEW_LOCAL))
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backups[0])), 0)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), OLD_LOCAL)

    def test_null_backup_copy_cannot_turn_restore_into_deletion(self):
        backup = self.deploy_ok()
        mapping_path = backup / 'mapping.json'
        mapping = json.loads(mapping_path.read_text())
        mapping['files']['scripts/ps5_local_catalog.py']['backup_copy'] = None
        mapping_path.write_text(json.dumps(mapping, indent=2) + '\n')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)

    def test_incomplete_files_mapping_refuses(self):
        backup = self.deploy_ok()
        mapping_path = backup / 'mapping.json'
        mapping = json.loads(mapping_path.read_text())
        del mapping['files']['scripts/README.md']
        mapping_path.write_text(json.dumps(mapping, indent=2) + '\n')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)
        self.assertEqual((self.target / 'scripts/ps5_local_catalog.py').read_bytes(), NEW_LOCAL)

    def test_variant_deploy_is_idempotent(self):
        (self.target / 'scripts/README.md').write_bytes(VARIANT_README)
        self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 0)
        first = sorted(self.target.glob('.phase2a-backup-*'))[-1]
        deployed = (self.target / 'scripts/README.md').read_bytes()
        self.assertEqual(deployed, VARIANT_README + DELTA)
        problems, _plan = deploy.preflight(self.target)
        self.assertEqual(problems, [])
        self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 0)
        self.assertEqual((self.target / 'scripts/README.md').read_bytes(), deployed)
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=first)), 0)
        self.assertEqual((self.target / 'scripts/README.md').read_bytes(), VARIANT_README)

    def test_rollback_refuses_linked_target_component(self):
        backup = self.deploy_ok()
        added = self.target / 'scripts/ps5_discovery.py'
        outside = self.tmp / 'outside.py'
        outside.write_bytes(NEW_DISCOVERY)
        added.unlink()
        try:
            added.symlink_to(outside)
        except OSError:
            self.skipTest('symlink creation not permitted here')
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 2)

    def test_invalid_managed_manifest_entry_refuses_before_mutation(self):
        for bad_value in ('not-a-sha256', 123, {'nested': 'object'}):
            with self.subTest(bad_value=bad_value):
                manifest_path = self.target / 'snapshot-sha256.json'
                manifest = json.loads(manifest_path.read_text())
                manifest['files']['scripts/ps5_local_catalog.py'] = bad_value
                manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
                before = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
                self.assertEqual(deploy.cmd_deploy(self.args('deploy')), 2)
                after = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
                self.assertEqual(before, after)
                self.assertEqual(list(self.target.glob('.phase2a-backup-*')), [])
                manifest['files']['scripts/ps5_local_catalog.py'] = sha(OLD_LOCAL)
                manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')

    def test_absent_managed_manifest_entry_still_deploys_and_rolls_back(self):
        manifest_path = self.target / 'snapshot-sha256.json'
        manifest = json.loads(manifest_path.read_text())
        del manifest['files']['scripts/README.md']
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        backup = self.deploy_ok()
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 0)
        self.assertEqual((self.target / 'scripts/README.md').read_bytes(), OLD_README)
        manifest = json.loads(manifest_path.read_text())
        self.assertNotIn('scripts/README.md', manifest['files'])

    def test_approved_readme_variant_is_appended_not_replaced(self):
        (self.target / 'scripts/README.md').write_bytes(VARIANT_README)
        manifest = json.loads((self.target / 'snapshot-sha256.json').read_text())
        manifest['files']['scripts/README.md'] = sha(VARIANT_README)
        (self.target / 'snapshot-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')
        problems, plan = deploy.preflight(self.target)
        self.assertEqual(problems, [])
        self.assertIn(('scripts/README.md', 'append-delta',
                       'approved deployed variant -> append phase2a section'), plan)
        backup = self.deploy_ok()
        content = (self.target / 'scripts/README.md').read_bytes()
        self.assertEqual(content, VARIANT_README + DELTA)
        self.assertIn(b'local laptop documentation', content)
        self.assertEqual(deploy.cmd_rollback(self.args('rollback', backup=backup)), 0)
        self.assertEqual((self.target / 'scripts/README.md').read_bytes(), VARIANT_README)


class TestInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.source = self.tmp / 'repo' / 'workspace-tools'
        files = {'scripts/tool.py': b'tool code\n', 'scripts/other.py': b'other code\n'}
        for rel, data in files.items():
            path = self.source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest = {'files': {rel: sha(data) for rel, data in files.items()}}
        (self.source / 'snapshot-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')
        wrapper = self.source / 'deployment' / 'local-catalog.sh'
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_bytes(b'#!/bin/sh\necho catalog\n')
        self.target = self.tmp / 'deploy' / 'workspace-tools'
        patcher = mock.patch.object(deploy, 'repo_root', lambda: self.source)
        patcher.start()
        self.addCleanup(patcher.stop)

    def args(self, **kwargs):
        base = {'mode': 'install', 'target': self.target, 'backup': None, 'dry_run': False}
        base.update(kwargs)
        return type('Args', (), base)()

    def test_clean_install_copies_verifies_and_records(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')
        record = json.loads((self.target / 'deployment-record.json').read_text())
        self.assertEqual(record['files']['scripts/tool.py'], sha(b'tool code\n'))
        self.assertTrue((self.tmp / 'deploy' / 'local-catalog.sh').exists())
        # Idempotent: a second install is a successful no-op.
        self.assertEqual(deploy.cmd_install(self.args()), 0)

    def test_install_dry_run_writes_nothing(self):
        self.assertEqual(deploy.cmd_install(self.args(dry_run=True)), 0)
        self.assertFalse(self.target.exists())

    def test_install_refuses_conflicting_existing_file(self):
        conflict = self.target / 'scripts/tool.py'
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(b'someone elses tool\n')
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertEqual(conflict.read_bytes(), b'someone elses tool\n')
        self.assertFalse((self.target / 'scripts/other.py').exists())

    def test_install_refuses_conflicting_launcher_tooling_and_manifest(self):
        cases = []
        launcher = self.tmp / 'deploy' / 'local-catalog.sh'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes(b'#!/bin/sh\necho mine\n')
        cases.append(launcher)
        tooling_dest = self.target / 'deployment' / 'local-catalog.sh'
        tooling_dest.parent.mkdir(parents=True, exist_ok=True)
        tooling_dest.write_bytes(b'#!/bin/sh\necho mine\n')
        cases.append(tooling_dest)
        manifest_dest = self.target / 'snapshot-sha256.json'
        manifest_dest.write_text('{"files": {"unrelated": "entry"}}')
        cases.append(manifest_dest)
        before = {p: p.read_bytes() for p in cases}
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse((self.target / 'scripts/tool.py').exists())

    def test_install_refuses_traversal_and_invalid_manifest_entries(self):
        manifest_path = self.source / 'snapshot-sha256.json'
        manifest = json.loads(manifest_path.read_text())
        escaped = self.source.parent / 'escaped.txt'
        escaped.write_bytes(b'escaped\n')
        manifest['files']['../escaped.txt'] = sha(b'escaped\n')
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertFalse((self.tmp / 'deploy' / 'escaped.txt').exists())
        manifest['files'] = {'scripts/tool.py': 'not-a-hash'}
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertFalse(self.target.exists())

    def test_install_detects_destination_write_corruption(self):
        real_write = deploy._atomic_write

        def corrupting_write(path, data):
            if Path(path).name == 'other.py':
                data = data + b'corruption'
            return real_write(path, data)

        with mock.patch.object(deploy, '_atomic_write', corrupting_write):
            self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertFalse((self.target / 'deployment-record.json').exists())

    def _evolve_source(self):
        """Advance the fake source: change one payload, add the new
        module + fixture, refresh the manifest."""
        (self.source / 'scripts/tool.py').write_bytes(b'tool code v2\n')
        (self.source / 'scripts/newmod.py').write_bytes(b'new module\n')
        fixture = self.source / 'scripts' / 'fixtures'
        fixture.mkdir(parents=True, exist_ok=True)
        (fixture / 'data.json').write_bytes(b'{"sample": true}\n')
        manifest = {'files': {'scripts/tool.py': sha(b'tool code v2\n'),
                              'scripts/other.py': sha(b'other code\n'),
                              'scripts/newmod.py': sha(b'new module\n'),
                              'scripts/fixtures/data.json': sha(b'{"sample": true}\n')}}
        (self.source / 'snapshot-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')

    def test_upgrade_applies_new_file_set_and_preserves_state(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        state = self.tmp / 'deploy' / 'catalog-state'
        state.mkdir(parents=True)
        (state / 'keep.json').write_text('{"mine": true}')
        self._evolve_source()
        self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 0)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code v2\n')
        self.assertEqual((self.target / 'scripts/newmod.py').read_bytes(), b'new module\n')
        self.assertEqual((state / 'keep.json').read_text(), '{"mine": true}')
        record = json.loads((self.target / 'deployment-record.json').read_text())
        self.assertEqual(record['files']['scripts/newmod.py'], sha(b'new module\n'))
        self.assertIn('upgraded_at', record)
        # Repeat is a clean no-op.
        self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 0)

    def test_upgrade_refuses_unrelated_edit(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        (self.target / 'scripts/other.py').write_bytes(b'user edit\n')
        self._evolve_source()
        self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 2)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')

    def test_upgrade_failure_rolls_back(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._evolve_source()
        real_write = deploy._atomic_write

        def failing_write(path, data):
            if Path(path).name == 'newmod.py':
                raise OSError('simulated interruption')
            return real_write(path, data)

        with mock.patch.object(deploy, '_atomic_write', failing_write):
            self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 2)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')
        self.assertFalse((self.target / 'scripts/newmod.py').exists())
        record = json.loads((self.target / 'deployment-record.json').read_text())
        self.assertNotIn('upgraded_at', record)

    def _write_journal(self, entries, record_pre=None):
        if record_pre is None:
            record_pre = sha((self.target / 'deployment-record.json').read_bytes())
        journal = {'created_at': 'now', 'target': str(self.target),
                   'entries': entries, 'record_pre_sha256': record_pre}
        (self.target / 'upgrade-journal.json').write_text(json.dumps(journal))

    def test_upgrade_rollback_refuses_out_of_target_journal(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        sentinel = self.tmp / 'deploy' / 'sentinel.txt'
        sentinel.write_bytes(b'keep me\n')
        self._write_journal([{'path': str(sentinel), 'pre': None,
                              'post': sha(b'x'), 'backup': None}])
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 2)
        self.assertEqual(sentinel.read_bytes(), b'keep me\n')
        self.assertTrue((self.target / 'upgrade-journal.json').exists())

    def test_upgrade_rollback_refuses_later_edit_and_corrupt_backup(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._evolve_source()
        backup = self.target / '.upgrade-backup'
        backup.mkdir()
        (backup / '0').write_bytes(b'tool code\n')
        entry = {'path': str(self.target / 'scripts/tool.py'), 'pre': sha(b'tool code\n'),
                 'post': sha(b'tool code v2\n'), 'backup': '0'}
        (self.target / 'scripts/tool.py').write_bytes(b'later user edit\n')
        self._write_journal([entry])
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 2)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'later user edit\n')
        (self.target / 'scripts/tool.py').write_bytes(b'tool code v2\n')
        (backup / '0').write_bytes(b'corrupted\n')
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 2)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code v2\n')

    def test_upgrade_refuses_pending_journal(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._write_journal([])
        self._evolve_source()
        self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 2)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')

    def test_upgrade_rollback_restores_applied_state(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._evolve_source()
        backup = self.target / '.upgrade-backup'
        backup.mkdir()
        (backup / '0').write_bytes(b'tool code\n')
        (self.target / 'scripts/tool.py').write_bytes(b'tool code v2\n')
        self._write_journal([{'path': str(self.target / 'scripts/tool.py'),
                              'pre': sha(b'tool code\n'), 'post': sha(b'tool code v2\n'),
                              'backup': '0'}])
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 0)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')
        self.assertFalse((self.target / 'upgrade-journal.json').exists())

    def test_upgrade_rollback_refuses_mixed_managed_and_unmanaged(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        note = self.target / 'user-note.txt'
        note.write_bytes(b'precious\n')
        backup = self.target / '.upgrade-backup'
        backup.mkdir()
        (backup / '0').write_bytes(b'tool code\n')
        (self.target / 'scripts/tool.py').write_bytes(b'tool code v2\n')
        self._write_journal([
            {'path': str(self.target / 'scripts/tool.py'), 'pre': sha(b'tool code\n'),
             'post': sha(b'tool code v2\n'), 'backup': '0'},
            {'path': str(note), 'pre': None, 'post': sha(b'precious\n'), 'backup': None},
        ])
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 2)
        # the ENTIRE rollback refused: every byte, journal and backup kept
        self.assertEqual(note.read_bytes(), b'precious\n')
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code v2\n')
        self.assertTrue((self.target / 'upgrade-journal.json').exists())
        self.assertEqual((backup / '0').read_bytes(), b'tool code\n')

    def test_upgrade_failed_restore_preserves_recovery_data(self):
        import contextlib
        import io
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._evolve_source()
        real_write = deploy._atomic_write

        def flaky(path, data):
            if path.name == 'newmod.py':
                raise OSError('simulated apply interruption')
            if path.name == 'tool.py' and data == b'tool code\n':
                raise OSError('simulated restore failure')
            return real_write(path, data)

        out = io.StringIO()
        with unittest.mock.patch.object(deploy, '_atomic_write', flaky):
            with contextlib.redirect_stdout(out):
                self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade')), 2)
        # mixed state, but the recovery data survives and no clean
        # rollback is claimed
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code v2\n')
        self.assertTrue((self.target / 'upgrade-journal.json').exists())
        self.assertTrue((self.target / '.upgrade-backup').exists())
        self.assertIn('rollback INCOMPLETE', out.getvalue())
        self.assertNotIn('rolled back cleanly', out.getvalue())
        # a later edit to another journaled file is preserved and refuses
        manifest_copy = self.target / 'snapshot-sha256.json'
        original = manifest_copy.read_bytes()
        manifest_copy.write_bytes(b'{"files": {}}\n')
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 2)
        self.assertEqual(manifest_copy.read_bytes(), b'{"files": {}}\n')
        manifest_copy.write_bytes(original)
        # with the failure released, the preserved journal recovers v1
        self.assertEqual(deploy.cmd_upgrade_rollback(self.args(mode='upgrade-rollback')), 0)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')
        self.assertFalse((self.target / 'scripts/newmod.py').exists())
        self.assertFalse((self.target / 'upgrade-journal.json').exists())

    def test_upgrade_dry_run_writes_nothing(self):
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        self._evolve_source()
        self.assertEqual(deploy.cmd_upgrade(self.args(mode='upgrade', dry_run=True)), 0)
        self.assertEqual((self.target / 'scripts/tool.py').read_bytes(), b'tool code\n')

    def _link(self, link, target_path):
        try:
            link.symlink_to(target_path, target_is_directory=target_path.is_dir())
        except OSError:
            self.skipTest('symlink creation not permitted here')

    def test_install_refuses_linked_destination_directory(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        self.target.mkdir(parents=True)
        self._link(self.target / 'scripts', outside)
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.target / 'deployment-record.json').exists())

    def test_install_refuses_linked_tooling_directory(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (self.target / 'scripts').mkdir(parents=True)
        self._link(self.target / 'deployment', outside)
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertEqual(list(outside.iterdir()), [])

    def test_install_refuses_linked_destination_file_with_identical_content(self):
        outside_file = self.tmp / 'outside.py'
        outside_file.write_bytes(b'tool code\n')
        dest = self.target / 'scripts' / 'tool.py'
        dest.parent.mkdir(parents=True)
        self._link(dest, outside_file)
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertEqual(outside_file.read_bytes(), b'tool code\n')
        self.assertFalse((self.target / 'deployment-record.json').exists())

    def test_install_refuses_linked_launcher(self):
        outside_file = self.tmp / 'outside.sh'
        wrapper = self.source / 'deployment' / 'local-catalog.sh'
        outside_file.write_bytes(wrapper.read_bytes())
        launcher = self.tmp / 'deploy' / 'local-catalog.sh'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        self._link(launcher, outside_file)
        self.assertEqual(deploy.cmd_install(self.args()), 2)
        self.assertFalse((self.target / 'scripts/tool.py').exists())

    @unittest.skipUnless(os.name == 'posix', 'the installed entry point is a POSIX shell script')
    def test_installed_entry_point_runs(self):
        cli = self.source / 'scripts' / 'ps5_local_catalog.py'
        cli.write_bytes(b"import argparse\np = argparse.ArgumentParser()\n"
                        b"p.add_argument('--root')\np.add_argument('rest', nargs='*')\n"
                        b"a = p.parse_args()\nprint('root=' + a.root)\n")
        manifest = {'files': {'scripts/tool.py': sha(b'tool code\n'),
                              'scripts/other.py': sha(b'other code\n'),
                              'scripts/ps5_local_catalog.py': sha(cli.read_bytes())}}
        (self.source / 'snapshot-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')
        wrapper = self.source / 'deployment' / 'local-catalog.sh'
        wrapper.write_bytes(b'#!/bin/sh\nHERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
                            b'exec python3 "$HERE/workspace-tools/scripts/ps5_local_catalog.py" '
                            b'--root "${PS5_LOCAL_CATALOG_ROOT:-$HERE/catalog-state}" "$@"\n')
        self.assertEqual(deploy.cmd_install(self.args()), 0)
        import subprocess
        result = subprocess.run([str(self.tmp / 'deploy' / 'local-catalog.sh'), 'status'],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('catalog-state', result.stdout)


if __name__ == '__main__':
    unittest.main()
