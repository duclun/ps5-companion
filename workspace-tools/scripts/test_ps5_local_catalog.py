import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ps5_catalog as catalog
import ps5_download as download
import ps5_local_catalog as local
from pragmata_transfer import TransferError

def _cli_path():
    """Locate the built Rust CLI, with the Windows .exe suffix. An explicit
    PS5_COMPANION_CLI override wins (e.g. a PR build outside target/)."""
    override = os.environ.get('PS5_COMPANION_CLI')
    if override:
        return Path(override)
    release = Path(__file__).resolve().parents[2] / 'target' / 'release'
    preferred = release / ('ps5-companion.exe' if os.name == 'nt' else 'ps5-companion')
    if preferred.is_file():
        return preferred
    alternate = release / ('ps5-companion' if os.name == 'nt' else 'ps5-companion.exe')
    return alternate if alternate.is_file() else preferred


CLI = _cli_path()


def source(**values):
    row = {'provider': 'Archive.org', 'url': 'https://example.test/game.zip', 'format': 'zip',
           'artifact_format': 'Game folder', 'filename': 'game.zip', 'version': '1.0',
           'advertised_size': 100, 'sha256': 'a' * 64}
    row.update(values)
    return row


def record(**values):
    row = {'title_id': 'PPSA00001', 'title': 'Synthetic Game', 'region': 'EUR', 'sources': [source()]}
    row.update(values)
    return row


def fixture(records, source_id='manual', **extra):
    document = {'schema_version': 1, 'source_id': source_id, 'records': records}
    document.update(extra)
    return document


class LocalCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'local-catalog'
        self.counter = 0

    def write_import(self, document):
        self.counter += 1
        path = Path(self.temp.name) / f'import-{self.counter}.json'
        path.write_text(json.dumps(document) if not isinstance(document, str) else document)
        return path

    def import_and_publish(self, document):
        result = local.import_file(self.root, self.write_import(document))
        store = local.load_candidates(self.root)
        for candidate in store['candidates']:
            if candidate['status'] == 'pending':
                local.decide(self.root, candidate['candidate_id'], 'approved')
        return result, local.publish(self.root)

    def published_entries(self):
        return local.load_published(self.root)['entries']

    # ---------------------------------------------------------- registry

    def test_registry_defaults_validation_and_enable_disable(self):
        registry = local.load_registry(self.root)
        self.assertEqual({s['id'] for s in registry['sources']}, {'manual', 'listing-fixture'})
        for bad in [{'schema_version': 2, 'sources': registry['sources']},
                    {'schema_version': 1, 'sources': registry['sources'] + registry['sources']},
                    {'schema_version': 1, 'sources': [dict(registry['sources'][0], adapter='crawler')]},
                    {'schema_version': 1, 'sources': [dict(registry['sources'][0], policy={'max_bytes': 10 ** 12})]}]:
            with self.assertRaises(TransferError):
                local.validate_registry(bad)
        local.set_source_enabled(self.root, 'manual', False)
        with self.assertRaisesRegex(TransferError, 'disabled'):
            local.import_file(self.root, self.write_import(fixture([record()])))
        local.set_source_enabled(self.root, 'manual', True)
        self.assertEqual(local.import_file(self.root, self.write_import(fixture([record()])))['created'].__len__(), 1)

    # ------------------------------------------------------------ import

    def test_unseen_fixture_import_publishes_without_any_upstream(self):
        result, published = self.import_and_publish(fixture([record()]))
        self.assertEqual(len(result['created']), 1)
        snapshot = Path(published['directory'])
        games = catalog.js_array((snapshot / 'catalog.js').read_text(), 'games')
        self.assertEqual([g['id'] for g in games], ['PPSA00001'])
        rows = json.loads((snapshot / 'releases/PPSA00001.json').read_text())
        self.assertEqual(rows[0]['catalogProvenance']['source'], 'manual')
        self.assertEqual(rows[0]['sizeBytes'], 100)

    def test_reimport_is_idempotent_before_and_after_publish(self):
        path = self.write_import(fixture([record()]))
        first = local.import_file(self.root, path)
        second = local.import_file(self.root, path)
        self.assertEqual(len(first['created']), 1)
        self.assertEqual(second['created'], [])
        self.assertEqual(second['unchanged'], 1)
        self.assertEqual(len(local.load_candidates(self.root)['candidates']), 1)
        local.decide(self.root, first['created'][0], 'approved')
        local.publish(self.root)
        third = local.import_file(self.root, path)
        self.assertEqual(third['created'], [])
        self.assertEqual(third['unchanged'], 1)

    def test_partial_import_quarantines_bad_records_and_keeps_last_good(self):
        _, published = self.import_and_publish(fixture([record()]))
        pointer = (self.root / 'current.json').read_bytes()
        mixed = fixture([record(title='Second Game', title_id='PPSA00002'),
                         record(title_id='PPSA00003', sources=[source(filename='../escape.zip')]),
                         record(title_id='not-an-id')])
        result = local.import_file(self.root, self.write_import(mixed))
        self.assertEqual(len(result['created']), 1)
        self.assertEqual(len(result['rejected']), 2)
        self.assertEqual((self.root / 'current.json').read_bytes(), pointer)
        truncated = self.write_import('{"schema_version": 1, "records": [')
        with self.assertRaises(TransferError):
            local.import_file(self.root, truncated)
        self.assertEqual((self.root / 'current.json').read_bytes(), pointer)

    def test_expression_bearing_and_secret_bearing_input_fails_safe(self):
        script = self.write_import('var games = [{"id": "PPSA00001"}]; stealCredentials();')
        with self.assertRaises(TransferError):
            local.import_file(self.root, script)
        secret = fixture([record(sources=[source(password='hunter2')])])
        with self.assertRaisesRegex(TransferError, 'password_fingerprint only'):
            local.import_file(self.root, self.write_import(secret))
        self.assertEqual(local.load_candidates(self.root)['candidates'], [])
        self.assertNotIn('hunter2', json.dumps(local.load_candidates(self.root)))
        registry = local.load_registry(self.root)
        registry['sources'][0]['policy']['max_bytes'] = 64
        local.save_registry(self.root, registry)
        with self.assertRaisesRegex(TransferError, 'byte limit'):
            local.import_file(self.root, self.write_import(fixture([record()])))

    # -------------------------------------------------------------- dedup

    def test_exact_duplicate_across_sources_merges_keeping_all_origins(self):
        local.import_file(self.root, self.write_import(fixture([record()], source_id='manual')))
        local.import_file(self.root, self.write_import(fixture([record()], source_id='listing-fixture')))
        for candidate in local.load_candidates(self.root)['candidates']:
            local.decide(self.root, candidate['candidate_id'], 'approved')
        published = local.publish(self.root)
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        self.assertEqual(len(rows), 1)
        self.assertEqual({o['source'] for o in rows[0]['catalogOrigins']}, {'manual', 'listing-fixture'})

    def test_same_name_different_platform_region_and_kind_stay_distinct(self):
        records = [record(),
                   record(region='USA'),
                   record(title_id='CUSA00001'),
                   record(kind='dlc', title='Synthetic Game DLC', requires={'title_id': 'PPSA00001'},
                          sources=[source(url='https://example.test/dlc.zip', filename='dlc.zip')]),
                   record(kind='update', title='Synthetic Game Update', requires={'title_id': 'PPSA00001'},
                          sources=[source(url='https://example.test/patch.zip', filename='patch.zip', version='1.1')])]
        self.import_and_publish(fixture(records))
        entries = self.published_entries()
        self.assertEqual(len(entries), 5)
        kinds = {(e['identity']['title_id'], e['identity']['region'], e['identity']['kind']) for e in entries}
        self.assertIn(('PPSA00001', 'EUR', 'base'), kinds)
        self.assertIn(('PPSA00001', 'USA', 'base'), kinds)
        self.assertIn(('CUSA00001', 'EUR', 'base'), kinds)
        self.assertIn(('PPSA00001', 'EUR', 'dlc'), kinds)
        dlc = next(e for e in entries if e['identity']['kind'] == 'dlc')
        self.assertEqual(dlc['identity']['requires']['title_id'], 'PPSA00001')

    def test_same_url_conflicting_metadata_is_flagged_not_merged(self):
        self.import_and_publish(fixture([record()]))
        changed = fixture([record(sources=[source(version='2.0', advertised_size=200)])])
        result = local.import_file(self.root, self.write_import(changed))
        self.assertEqual(len(result['created']), 1)
        candidate = local.load_candidates(self.root)['candidates'][-1]
        self.assertTrue(candidate['conflicts'])
        diff = local.compute_diff(self.root)
        self.assertEqual(len(diff['conflicts']), 1)
        local.decide(self.root, candidate['candidate_id'], 'approved')
        published = local.publish(self.root)
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        self.assertEqual(len(rows), 2)  # contradictory variants are preserved, never erased

    def test_password_fingerprint_distinguishes_sources_without_exporting_secrets(self):
        records = [record(sources=[source(password_fingerprint='sha256:' + 'b' * 64),
                                  source(url='https://example.test/other.zip', filename='other.zip',
                                         password_fingerprint='sha256:' + 'c' * 64)])]
        _, published = self.import_and_publish(fixture(records))
        snapshot = Path(published['directory'])
        rows = json.loads((snapshot / 'releases/PPSA00001.json').read_text())
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['passwordFingerprint'] for r in rows}, {'sha256:' + 'b' * 64, 'sha256:' + 'c' * 64})
        for blob in [snapshot / 'catalog.js', snapshot / 'releases/PPSA00001.json']:
            self.assertNotIn(b'archivePassword', blob.read_bytes())

    # ----------------------------------------------------- review & publish

    def test_tombstone_flow_retains_history_but_drops_export(self):
        self.import_and_publish(fixture([record()], complete=True))
        result = local.import_file(self.root, self.write_import(fixture([record(title_id='PPSA00009', title='Other')], complete=True)))
        self.assertEqual(len(result['tombstones']), 1)
        local.decide(self.root, result['tombstones'][0], 'approved')
        for candidate in local.load_candidates(self.root)['candidates']:
            if candidate['status'] == 'pending':
                local.decide(self.root, candidate['candidate_id'], 'approved')
        published = local.publish(self.root)
        entries = self.published_entries()
        gone = next(e for e in entries if e['identity']['title_id'] == 'PPSA00001')
        self.assertTrue(gone['tombstoned'])
        games = catalog.js_array((Path(published['directory']) / 'catalog.js').read_text(), 'games')
        self.assertEqual([g['id'] for g in games], ['PPSA00009'])

    def test_manual_override_survives_reimport_and_wins_at_publish(self):
        self.import_and_publish(fixture([record(title='Wrong Name')]))
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        local.set_override(self.root, identity, 'title', 'Corrected Name')
        changed = fixture([record(title='Importer Name', sources=[source(version='1.1')])])
        result = local.import_file(self.root, self.write_import(changed))
        local.decide(self.root, result['created'][0], 'approved')
        published = local.publish(self.root)
        games = catalog.js_array((Path(published['directory']) / 'catalog.js').read_text(), 'games')
        self.assertEqual(games[0]['title'], 'Corrected Name')
        entry = self.published_entries()[0]
        self.assertEqual(entry['field_provenance']['title']['source_id'], 'override')

    def test_failed_publish_leaves_last_good_untouched(self):
        _, first = self.import_and_publish(fixture([record()]))
        pointer = (self.root / 'current.json').read_bytes()
        result = local.import_file(self.root, self.write_import(fixture([record(title='New Title', sources=[source(version='1.1')])])))
        local.decide(self.root, result['created'][0], 'approved')
        with patch.object(local, 'audit_export', side_effect=TransferError('injected audit failure')):
            with self.assertRaises(TransferError):
                local.publish(self.root)
        self.assertEqual((self.root / 'current.json').read_bytes(), pointer)
        self.assertEqual(local.load_published(self.root)['snapshot'], first['snapshot'])
        # The approved candidate survives the failed publish and can retry.
        self.assertNotEqual(local.publish(self.root)['snapshot'], first['snapshot'])

    def test_publish_rollback_pointer_consistency(self):
        _, first = self.import_and_publish(fixture([record()]))
        result = local.import_file(self.root, self.write_import(fixture([record(title='Version Two', sources=[source(version='2.0')])])))
        local.decide(self.root, result['created'][0], 'approved')
        second = local.publish(self.root)
        self.assertNotEqual(first['snapshot'], second['snapshot'])
        rolled = local.rollback(self.root)
        self.assertEqual(rolled['snapshot'], first['snapshot'])
        self.assertEqual(self.published_entries()[0]['fields']['title'], 'Synthetic Game')
        forward = local.rollback(self.root)
        self.assertEqual(forward['snapshot'], second['snapshot'])
        self.assertEqual(self.published_entries()[0]['fields']['title'], 'Version Two')

    def test_evidence_dimensions_stay_separate(self):
        self.import_and_publish(fixture([record()]))
        contribution = self.published_entries()[0]['contributions'][0]
        self.assertEqual(set(contribution['evidence']), set(local.EVIDENCE_DIMENSIONS))
        self.assertIsNotNone(contribution['evidence']['listed'])
        for dimension in local.EVIDENCE_DIMENSIONS[1:]:
            self.assertIsNone(contribution['evidence'][dimension])
        self.assertNotIn('verified', json.dumps(self.published_entries()))

    def test_reports_redact_signed_url_parameters(self):
        signed = 'https://example.test/game.zip?sig=SECRETVALUE&token=ABC123&part=1'
        self.import_and_publish(fixture([record(sources=[source(url=signed)])]))
        update = fixture([record(sources=[source(url='https://example.test/mirror.zip?sig=SECRETVALUE',
                                                 filename='mirror.zip', version='1.0')])])
        local.import_file(self.root, self.write_import(update))
        rendered = local.render_diff(local.compute_diff(self.root))
        self.assertNotIn('SECRETVALUE', rendered)
        self.assertNotIn('ABC123', rendered)
        self.assertIn('REDACTED', rendered)
        candidates_text = json.dumps(local.redact(local.load_candidates(self.root)))
        self.assertNotIn('SECRETVALUE', candidates_text)

    # --------------------------------------- review regressions (PR #6)

    def approve_all_pending(self):
        for candidate in local.load_candidates(self.root)['candidates']:
            if candidate['status'] == 'pending':
                local.decide(self.root, candidate['candidate_id'], 'approved')

    def test_regional_variants_export_unique_release_ids(self):
        _, published = self.import_and_publish(fixture([record(), record(region='USA')]))
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row['id'] for row in rows}), 2)
        if not CLI.is_file():
            self.skipTest('release CLI not built')
        sources = subprocess.run([str(CLI), 'sources', 'PPSA00001', '--catalog-dir', published['directory']],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(sources.returncode, 0, sources.stderr)

    def test_dlc_and_update_categories_never_enter_base_game_selection(self):
        records = [record(),
                   record(kind='dlc', title='Synthetic Game DLC', requires={'title_id': 'PPSA00001'},
                          sources=[source(url='https://example.test/asset.zip', filename='asset.zip')]),
                   record(kind='update', title='Synthetic Game Update', requires={'title_id': 'PPSA00001'},
                          sources=[source(url='https://example.test/patch.zip', filename='patch.zip', version='1.1')])]
        _, published = self.import_and_publish(fixture(records))
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        by_kind = {row['kind']: row for row in rows}
        self.assertEqual(by_kind['dlc']['category'], 'dlc')
        self.assertEqual(by_kind['update']['category'], 'update')
        selected = {row['url'] for group in download.candidates(rows) for row in group}
        self.assertIn('https://example.test/game.zip', selected)
        self.assertNotIn('https://example.test/asset.zip', selected)
        self.assertNotIn('https://example.test/patch.zip', selected)

    def test_contradictory_kind_and_category_is_rejected(self):
        dlc_as_game = fixture([record(kind='dlc', title='DLC', requires={'title_id': 'PPSA00001'},
                                      sources=[source(category='game')])])
        with self.assertRaises(TransferError):
            local.import_file(self.root, self.write_import(dlc_as_game))
        base_as_dlc = fixture([record(sources=[source(category='dlc')])])
        with self.assertRaises(TransferError):
            local.import_file(self.root, self.write_import(base_as_dlc))

    def test_second_source_provenance_survives_publish_and_single_source_tombstone(self):
        self.import_and_publish(fixture([record()]))
        result = local.import_file(self.root, self.write_import(fixture([record()], source_id='listing-fixture')))
        self.assertEqual(len(result['created']), 1)  # provenance addition is a reviewable update
        self.approve_all_pending()
        local.publish(self.root)
        contribution = self.published_entries()[0]['contributions'][0]
        self.assertEqual({o['source_id'] for o in contribution['origins']}, {'manual', 'listing-fixture'})
        result = local.import_file(self.root, self.write_import(
            fixture([record(title_id='PPSA00009', title='Other')], complete=True)))
        self.assertEqual(len(result['tombstones']), 1)
        self.approve_all_pending()
        local.publish(self.root)
        entry = next(e for e in self.published_entries() if e['identity']['title_id'] == 'PPSA00001')
        self.assertFalse(entry['tombstoned'])
        self.assertEqual({o['source_id'] for o in entry['contributions'][0]['origins']}, {'listing-fixture'})

    def test_size_only_correction_creates_reviewable_update(self):
        self.import_and_publish(fixture([record()]))
        corrected = fixture([record(sources=[source(advertised_size=200, observed_size=200)])])
        result = local.import_file(self.root, self.write_import(corrected))
        self.assertEqual(len(result['created']), 1)
        candidate = local.load_candidates(self.root)['candidates'][-1]
        self.assertTrue(any('advertised_size' in c['detail'] for c in candidate['conflicts']))
        self.approve_all_pending()
        published = local.publish(self.root)
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        self.assertEqual(len(rows), 1)  # same artifact, corrected observation - not a duplicate
        self.assertEqual(rows[0]['sizeBytes'], 200)
        self.assertEqual(rows[0]['observedSizeBytes'], 200)

    def test_tampered_snapshot_fails_load_and_rollback(self):
        _, first = self.import_and_publish(fixture([record()]))
        result = local.import_file(self.root, self.write_import(fixture([record(title='Version Two', sources=[source(version='2.0')])])))
        local.decide(self.root, result['created'][0], 'approved')
        local.publish(self.root)
        pointer = (self.root / 'current.json').read_bytes()
        canonical = Path(first['directory']) / 'canonical.json'
        canonical.write_bytes(canonical.read_bytes().replace(b'"Synthetic Game"', b'"Tampered Game!"'))
        with self.assertRaises(TransferError):
            local.load_published(self.root, 'previous.json')
        with self.assertRaises(TransferError):
            local.rollback(self.root)
        self.assertEqual((self.root / 'current.json').read_bytes(), pointer)
        self.assertEqual(self.published_entries()[0]['fields']['title'], 'Version Two')

    def test_override_only_publish_and_clear_restores_imported_value(self):
        _, published = self.import_and_publish(fixture([record(title='Imported Name')]))
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        local.set_override(self.root, identity, 'title', 'Corrected Name')
        published = local.publish(self.root)  # no import candidates involved
        self.assertEqual(published['applied'], [])
        games = catalog.js_array((Path(published['directory']) / 'catalog.js').read_text(), 'games')
        self.assertEqual(games[0]['title'], 'Corrected Name')
        local.clear_override(self.root, identity)
        published = local.publish(self.root)
        games = catalog.js_array((Path(published['directory']) / 'catalog.js').read_text(), 'games')
        self.assertEqual(games[0]['title'], 'Imported Name')
        with self.assertRaisesRegex(TransferError, 'nothing to publish'):
            local.publish(self.root)

    def test_override_and_import_share_strict_date_validation(self):
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        for bad in ('not-a-date', '2026-2-3', '2026-02-30'):
            with self.assertRaises(TransferError):
                local.set_override(self.root, identity, 'release_date', bad)
        with self.assertRaises(TransferError):
            local.set_override(self.root, identity, 'genres', [f'genre-{i}' for i in range(17)])
        local.set_override(self.root, identity, 'release_date', '2026-02-03')
        with self.assertRaises(TransferError):
            local.import_file(self.root, self.write_import(fixture([record(release_date='2026-2-3')])))
        result = local.import_file(self.root, self.write_import(fixture([record(release_date='2026-02-03')])))
        self.assertEqual(len(result['created']), 1)

    def test_hand_edited_override_text_is_validated_at_publish(self):
        self.import_and_publish(fixture([record()]))
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        document = {'schema_version': 1, 'overrides': {
            local.identity_key(identity): {'identity': identity,
                                           'fields': {'title': 'Bad\x01Title'},
                                           'updated_at': '2026-12-14T00:00:00+00:00'}}}
        (self.root).mkdir(parents=True, exist_ok=True)
        (self.root / 'overrides.json').write_text(json.dumps(document))
        with self.assertRaises(TransferError):
            local.publish(self.root)
        document['overrides'][local.identity_key(identity)]['fields']['title'] = 'x' * 5009
        (self.root / 'overrides.json').write_text(json.dumps(document))
        with self.assertRaises(TransferError):
            local.publish(self.root)
        # A valid hand-edited override still publishes.
        document['overrides'][local.identity_key(identity)]['fields']['title'] = 'Hand Corrected'
        (self.root / 'overrides.json').write_text(json.dumps(document))
        published = local.publish(self.root)
        games = catalog.js_array((Path(published['directory']) / 'catalog.js').read_text(), 'games')
        self.assertEqual(games[0]['title'], 'Hand Corrected')

    def test_volume_exports_as_string_and_rust_sources_loads(self):
        _, published = self.import_and_publish(fixture([record(sources=[source(part=1, volume=2)])]))
        rows = json.loads((Path(published['directory']) / 'releases/PPSA00001.json').read_text())
        self.assertEqual(rows[0]['volume'], '2')
        if not CLI.is_file():
            self.skipTest('release CLI not built')
        sources = subprocess.run([str(CLI), 'sources', 'PPSA00001', '--catalog-dir', published['directory']],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(sources.returncode, 0, sources.stderr)

    def test_symlinked_snapshots_directory_is_refused(self):
        elsewhere = Path(self.temp.name) / 'elsewhere'
        elsewhere.mkdir()
        self.root.mkdir(parents=True)
        try:
            (self.root / 'snapshots').symlink_to(elsewhere, target_is_directory=True)
        except OSError as exc:
            # Unprivileged Windows accounts cannot create symlinks at all
            # (WinError 1314); that is an environment limit, not coverage
            # of the production rejection, which stays exercised wherever
            # symlink creation works (including Linux CI).
            if getattr(exc, 'winerror', None) == 1314 or exc.errno in (errno.EPERM, errno.EACCES):
                self.skipTest(f'symlink creation not permitted in this environment: {exc}')
            raise
        result = local.import_file(self.root, self.write_import(fixture([record()])))
        local.decide(self.root, result['created'][0], 'approved')
        with self.assertRaisesRegex(TransferError, 'linked'):
            local.publish(self.root)
        self.assertEqual(list(elsewhere.iterdir()), [])

    # ----------------------------------- re-review regressions (PR #6)

    def import_at(self, document, when, approve=True):
        with patch.object(local, 'now', return_value=when):
            result = local.import_file(self.root, self.write_import(document))
        if approve:
            self.approve_all_pending()
        return result

    def publish_at(self, when):
        with patch.object(local, 'now', return_value=when):
            return local.publish(self.root)

    def test_clearing_override_restores_latest_imported_value_and_provenance(self):
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        self.import_at(fixture([record(title='Imported A')]), '2026-12-01T00:00:00+00:00')
        self.publish_at('2026-12-01T01:00:00+00:00')
        with patch.object(local, 'now', return_value='2026-12-02T00:00:00+00:00'):
            local.set_override(self.root, identity, 'title', 'Corrected B')
        self.publish_at('2026-12-02T01:00:00+00:00')
        self.assertEqual(self.published_entries()[0]['fields']['title'], 'Corrected B')
        # The source adopts the corrected value (version bumped to 1.1).
        result = self.import_at(
            fixture([record(title='Corrected B', sources=[source(version='1.1')])]),
            '2026-12-03T00:00:00+00:00')
        self.assertEqual(len(result['created']), 1)
        candidate = local.load_candidates(self.root)['candidates'][-1]
        self.publish_at('2026-12-03T01:00:00+00:00')
        entry = self.published_entries()[0]
        self.assertEqual(entry['fields']['title'], 'Corrected B')  # override still displayed
        replaced = entry['field_provenance']['title']['replaced']
        self.assertEqual(replaced['value'], 'Corrected B')  # underlying truth moved
        self.assertEqual(replaced['provenance']['source_id'], 'manual')
        self.assertEqual(replaced['provenance']['observed_at'], '2026-12-03T00:00:00+00:00')
        self.assertEqual(replaced['provenance']['retrieval'], candidate['retrieval'])
        local.clear_override(self.root, identity)
        self.publish_at('2026-12-04T00:00:00+00:00')
        entry = self.published_entries()[0]
        self.assertEqual(entry['fields']['title'], 'Corrected B')  # not stale 'Imported A'
        provenance = entry['field_provenance']['title']
        self.assertEqual(provenance['source_id'], 'manual')
        self.assertEqual(provenance['observed_at'], '2026-12-03T00:00:00+00:00')
        self.assertEqual(provenance['retrieval'], candidate['retrieval'])

    def test_source_adopting_override_value_without_other_changes_is_reviewable(self):
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        self.import_at(fixture([record(title='Imported A')]), '2026-12-01T00:00:00+00:00')
        self.publish_at('2026-12-01T01:00:00+00:00')
        with patch.object(local, 'now', return_value='2026-12-02T00:00:00+00:00'):
            local.set_override(self.root, identity, 'title', 'Corrected B')
        self.publish_at('2026-12-02T01:00:00+00:00')
        # Identical contribution; only the imported title now equals the
        # visible override. That is still an underlying-truth change.
        result = self.import_at(fixture([record(title='Corrected B')]), '2026-12-03T00:00:00+00:00')
        self.assertEqual(len(result['created']), 1)
        self.publish_at('2026-12-03T01:00:00+00:00')
        local.clear_override(self.root, identity)
        self.publish_at('2026-12-04T00:00:00+00:00')
        entry = self.published_entries()[0]
        self.assertEqual(entry['fields']['title'], 'Corrected B')
        self.assertEqual(entry['field_provenance']['title']['observed_at'], '2026-12-03T00:00:00+00:00')

    def test_identical_reobservation_updates_seen_evidence_at_next_publish(self):
        self.import_at(fixture([record()]), '2026-12-01T00:00:00+00:00')
        first = self.publish_at('2026-12-01T01:00:00+00:00')
        result = self.import_at(fixture([record()]), '2026-12-14T00:00:00+00:00')
        self.assertEqual(result['created'], [])  # semantic no-change: no candidate
        self.assertEqual(result['unchanged'], 1)
        self.assertEqual(result['observations'], 1)  # but the observation is retained
        # The published snapshot is immutable until the next publish.
        contribution = self.published_entries()[0]['contributions'][0]
        self.assertEqual(contribution['last_seen'], '2026-12-01T00:00:00+00:00')
        self.assertEqual(local.status(self.root)['observations'], {'recorded': 1, 'pending': 1})
        self.assertEqual(len(local.compute_diff(self.root)['observations']), 1)
        published = self.publish_at('2026-12-14T01:00:00+00:00')  # observation-only publish
        self.assertEqual(published['applied'], [])
        self.assertEqual(published['observations_applied'], 1)
        self.assertNotEqual(published['snapshot'], first['snapshot'])
        entry = self.published_entries()[0]
        self.assertEqual(entry['first_seen'], '2026-12-01T00:00:00+00:00')
        self.assertEqual(entry['last_seen'], '2026-12-14T00:00:00+00:00')
        self.assertEqual(len(entry['contributions']), 1)  # no duplicate artifact
        contribution = entry['contributions'][0]
        self.assertEqual(contribution['first_seen'], '2026-12-01T00:00:00+00:00')
        self.assertEqual(contribution['last_seen'], '2026-12-14T00:00:00+00:00')
        self.assertEqual(len(contribution['origins']), 1)
        self.assertEqual(contribution['origins'][0]['observed_at'], '2026-12-14T00:00:00+00:00')
        self.assertEqual(contribution['evidence']['listed']['at'], '2026-12-14T00:00:00+00:00')
        self.assertEqual(entry['field_provenance']['title']['observed_at'], '2026-12-14T00:00:00+00:00')
        self.assertEqual(local.status(self.root)['observations'], {'recorded': 1, 'pending': 0})
        with self.assertRaisesRegex(TransferError, 'nothing to publish'):
            self.publish_at('2026-12-14T02:00:00+00:00')
        # A further identical import updates the same bounded record.
        result = self.import_at(fixture([record()]), '2026-12-15T00:00:00+00:00')
        self.assertEqual(result['observations'], 1)
        observations = local.load_observations(self.root)['observations']
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]['count'], 2)
        self.publish_at('2026-12-15T01:00:00+00:00')
        self.assertEqual(self.published_entries()[0]['contributions'][0]['last_seen'],
                         '2026-12-15T00:00:00+00:00')

    def test_corrupt_or_missing_provenance_fails_load_and_rollback(self):
        _, first = self.import_and_publish(fixture([record()]))
        result = local.import_file(self.root, self.write_import(
            fixture([record(title='Version Two', sources=[source(version='2.0')])])))
        local.decide(self.root, result['created'][0], 'approved')
        second = local.publish(self.root)
        # provenance.json is inside the receipt integrity coverage, and
        # lists every described file except itself (no circular hashing).
        receipt = json.loads((Path(second['directory']) / 'snapshot.json').read_text())
        self.assertIn('provenance.json', receipt['files'])
        provenance = json.loads((Path(second['directory']) / 'provenance.json').read_text())
        self.assertEqual(provenance['files'],
                         {name: digest for name, digest in receipt['files'].items()
                          if name != 'provenance.json'})
        current_pointer = (self.root / 'current.json').read_bytes()
        previous_pointer = (self.root / 'previous.json').read_bytes()
        target = Path(first['directory']) / 'provenance.json'
        original = target.read_bytes()
        for damage in ('corrupt', 'missing'):
            if damage == 'corrupt':
                target.write_text('INVALID PROVENANCE')
            else:
                target.unlink()
            with self.assertRaises(TransferError):
                local.load_published(self.root, 'previous.json')
            with self.assertRaises(TransferError):
                local.rollback(self.root)
            # Neither pointer moved; the good current snapshot still loads.
            self.assertEqual((self.root / 'current.json').read_bytes(), current_pointer)
            self.assertEqual((self.root / 'previous.json').read_bytes(), previous_pointer)
            self.assertEqual(self.published_entries()[0]['fields']['title'], 'Version Two')
            target.write_bytes(original)
        # Corrupting the current snapshot's provenance is likewise refused.
        (Path(second['directory']) / 'provenance.json').write_text('INVALID PROVENANCE')
        with self.assertRaises(TransferError):
            local.load_published(self.root)

    def test_export_is_searchable_by_rust_cli(self):
        if not CLI.is_file():
            self.skipTest('release CLI not built')
        _, published = self.import_and_publish(fixture([record()]))
        check = subprocess.run([str(CLI), 'search', 'Synthetic', '--catalog-dir', published['directory']],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn('PPSA00001', check.stdout)
        sources = subprocess.run([str(CLI), 'sources', 'PPSA00001', '--catalog-dir', published['directory']],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(sources.returncode, 0, sources.stderr)
        self.assertIn('example.test', sources.stdout)


class CandidateInboxLimitTests(unittest.TestCase):
    """Issue #20: one 64 MiB local-inbox contract shared by the
    candidate reader and writer, sized on exact persisted bytes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'local-catalog'
        self.root.mkdir(parents=True)

    def _doc(self, count, filler=0):
        candidates = []
        for i in range(count):
            candidates.append({
                'candidate_id': f'cand-{i:020d}', 'batch_id': 'batch-x',
                'source_id': 'manual', 'change': 'new',
                'identity': {'platform': 'ps5', 'title_id': 'PPSA00001',
                             'region': 'EUR', 'kind': 'base'},
                'fields': {'title': 'Synthetic', 'description': 'x' * filler},
                'contributions': [], 'conflicts': [], 'status': 'pending',
                'imported_at': '2026-01-01T00:00:00+00:00',
                'retrieval': 'test', 'decision': None})
        return {'schema_version': 1, 'candidates': candidates}

    def test_real_writer_store_between_32_and_64_mib_loads(self):
        # ~40 MiB of synthetic candidates: above the old 32 MiB read cap,
        # below the shared 64 MiB contract. Written through the real
        # writer, the persisted size must equal the enforced size and the
        # store must load back intact.
        doc = self._doc(2600, filler=14000)
        size = local._candidates_size(doc)
        self.assertGreater(size, 32 * 1024 * 1024)
        self.assertLess(size, local.CANDIDATES_LIMIT)
        local.save_candidates(self.root, doc)
        path = self.root / 'candidates.json'
        self.assertEqual(path.stat().st_size, size)
        loaded = local.load_candidates(self.root)
        self.assertEqual(len(loaded['candidates']), 2600)
        self.assertEqual(loaded['candidates'][2599]['candidate_id'],
                         doc['candidates'][2599]['candidate_id'])

    def test_save_at_exact_limit_and_refusal_above_it(self):
        doc = self._doc(3, filler=100)
        size = local._candidates_size(doc)
        with patch.object(local, 'CANDIDATES_LIMIT', size):
            local.save_candidates(self.root, doc)  # exactly at: allowed
        before = (self.root / 'candidates.json').read_bytes()
        bigger = self._doc(4, filler=100)
        with patch.object(local, 'CANDIDATES_LIMIT', size):
            with self.assertRaisesRegex(TransferError, 'local inbox limit'):
                local.save_candidates(self.root, bigger)
        # Refusal happens BEFORE replacement: last-good bytes untouched.
        self.assertEqual((self.root / 'candidates.json').read_bytes(), before)

    def test_multibyte_text_counts_utf8_bytes(self):
        doc = self._doc(2, filler=0)
        doc['candidates'][0]['fields']['description'] = '€' * 5000
        local.save_candidates(self.root, doc)
        path = self.root / 'candidates.json'
        self.assertEqual(path.stat().st_size, local._candidates_size(doc))
        self.assertEqual(local.load_candidates(self.root)['candidates'][0]
                         ['fields']['description'], '€' * 5000)

    def test_import_overflow_preserves_last_good_inbox(self):
        first = {'schema_version': 1, 'source_id': 'manual',
                 'records': [record()]}
        local.import_document(self.root, first, b'{}')
        good = (self.root / 'candidates.json').read_bytes()
        limit = len(good) + 10  # next import cannot fit
        second = {'schema_version': 1, 'source_id': 'manual',
                  'records': [record(title_id='PPSA00002',
                                      title='Another Game',
                                      sources=[source(url='https://example.test/other.zip',
                                                      filename='other.zip')])]}
        with patch.object(local, 'CANDIDATES_LIMIT', limit):
            with self.assertRaisesRegex(TransferError, 'local inbox limit'):
                local.import_document(self.root, second, b'{}')
        self.assertEqual((self.root / 'candidates.json').read_bytes(), good)
        store = local.load_candidates(self.root)
        self.assertEqual(len(store['candidates']), 1)

    def test_decision_refusal_leaves_prior_decisions_intact(self):
        document = {'schema_version': 1, 'source_id': 'manual',
                    'records': [record()]}
        result = local.import_document(self.root, document, b'{}')
        cid = result['created'][0]
        good = (self.root / 'candidates.json').read_bytes()
        with patch.object(local, 'CANDIDATES_LIMIT', len(good)):
            with self.assertRaises(TransferError):
                local.decide(self.root, cid, 'approved')
        self.assertEqual((self.root / 'candidates.json').read_bytes(), good)
        store = local.load_candidates(self.root)
        self.assertEqual(store['candidates'][0]['status'], 'pending')

    def test_symlinked_candidates_file_still_refused(self):
        target = Path(self.temp.name) / 'elsewhere.json'
        target.write_text(json.dumps({'schema_version': 1, 'candidates': []}))
        try:
            os.symlink(target, self.root / 'candidates.json')
        except OSError as exc:
            self.skipTest(f'symlink creation unavailable on this host: {exc}')
        with self.assertRaises(TransferError):
            local.load_candidates(self.root)

    def _import_approved(self, **record_values):
        document = {'schema_version': 1, 'source_id': 'manual',
                    'records': [record(**record_values)]}
        result = local.import_document(self.root, document, b'{}')
        local.decide(self.root, result['created'][0], 'approved')
        return result['created'][0]

    def test_publish_admission_failure_preserves_publication_state(self):
        # Issue #20 review P2: publish must preflight the prospective
        # post-publish inbox BEFORE flipping pointers or observations.
        self._import_approved()
        first = local.publish(self.root)
        self.assertTrue(first['snapshot'])
        self.assertFalse((self.root / 'previous.json').exists())
        second = self._import_approved(
            title_id='PPSA00002', title='Second Game',
            sources=[source(url='https://example.test/second.zip',
                            filename='second.zip')])
        watched = {}
        for name in ('candidates.json', 'current.json', 'observations.json'):
            path = self.root / name
            watched[name] = path.read_bytes() if path.exists() else None
        store = local.load_candidates(self.root)
        exact = local._candidates_size(store)
        with patch.object(local, 'CANDIDATES_LIMIT', exact):
            with self.assertRaisesRegex(TransferError, 'local inbox limit'):
                local.publish(self.root)
        for name, before in watched.items():
            path = self.root / name
            after = path.read_bytes() if path.exists() else None
            self.assertEqual(after, before, f'{name} changed on refused publish')
        self.assertFalse((self.root / 'previous.json').exists())
        store = local.load_candidates(self.root)
        by_id = {c['candidate_id']: c for c in store['candidates']}
        self.assertEqual(by_id[second]['status'], 'approved')
        self.assertNotIn('published_snapshot', by_id[second])
        published = local.load_published(self.root)
        self.assertEqual(len(published['entries']), 1)

    def test_publish_near_limit_succeeds(self):
        self._import_approved()
        local.publish(self.root)
        second = self._import_approved(
            title_id='PPSA00002', title='Second Game',
            sources=[source(url='https://example.test/second.zip',
                            filename='second.zip')])
        store = local.load_candidates(self.root)
        headroom = local._candidates_size(store) + 4096
        with patch.object(local, 'CANDIDATES_LIMIT', headroom):
            result = local.publish(self.root)
        self.assertEqual(result['applied'], [second])
        store = local.load_candidates(self.root)
        by_id = {c['candidate_id']: c for c in store['candidates']}
        self.assertEqual(by_id[second]['status'], 'published')
        self.assertEqual(by_id[second]['published_snapshot'],
                         result['snapshot'])


if __name__ == '__main__':
    unittest.main()
