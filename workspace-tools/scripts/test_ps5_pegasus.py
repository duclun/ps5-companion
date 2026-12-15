"""Pegasus DLPS adapter tests (issue #12).

The trimmed fixture is sanitized from the real DLPS document observed
2026-12-14 (6,354,911 bytes, SHA-256 4eafb114..., 2,146 packages):
package titles, title IDs, categories and link labels are the real
metadata; URLs were rewritten to example.test and descriptions
trimmed. Grammar expectations below come from that observation, not
from guesses about the publisher's intent.
"""

import json
from pathlib import Path
import unittest

import ps5_pegasus as pegasus

FIXTURE = Path(__file__).with_name('fixtures') / 'pegasus-dlps-trimmed.json'


def package(**values):
    base = {'titleId': 'PPSA12345', 'title': 'Sample', 'category': 'game',
            'description': 'Region: EUR',
            'downloadLinks': [{'name': 'EUR 12.xx Base - Akirabox',
                               'url': 'https://example.test/f/abc'}]}
    base.update(values)
    return base


class TestLabels(unittest.TestCase):
    def test_base_multipart(self):
        label = pegasus.parse_label('USA 12.xx Base - Vikingfile part 2')
        self.assertEqual(label['region'], 'USA')
        self.assertEqual(label['kind'], 'base')
        self.assertEqual(label['provider'], 'Vikingfile')
        self.assertEqual(label['volume'], 2)
        self.assertEqual(label['max_firmware'], '12.xx')

    def test_update_with_version(self):
        label = pegasus.parse_label('USA 9.xx Update 01.003 - Akirabox')
        self.assertEqual(label['kind'], 'update')
        self.assertEqual(label['version'], '01.003')

    def test_game_version_parenthetical(self):
        label = pegasus.parse_label('EUR 12.xx Game (v01.000.000) (DLC) - Akirabox part 1')
        self.assertEqual(label['kind'], 'dlc')
        self.assertEqual(label['version'], '01.000.000')

    def test_bare_dlc_token_and_descriptive_parenthetical(self):
        self.assertEqual(pegasus.parse_label('USA 8.xx DLC - Rootz')['kind'], 'dlc')
        label = pegasus.parse_label(
            'EUR 12.xx Game (v01.000.000) (Deluxe Edition and Preorder DLC) - Rootz')
        self.assertEqual(label['kind'], 'base')  # descriptive text is not a kind token

    def test_backport_is_unsupported_not_base(self):
        label = pegasus.parse_label('USA 10.xx BackPort 4.xx - Mediafire part 1')
        self.assertIsNotNone(label['unsupported'])
        self.assertIsNone(label['kind'])

    def test_release_prefix_and_provider_only(self):
        label = pegasus.parse_label('Release 2 Base - Rapidgator')
        self.assertEqual((label['kind'], label['provider']), ('base', 'Rapidgator'))
        label = pegasus.parse_label('Vikingfile')
        self.assertEqual(label['provider'], 'Vikingfile')
        self.assertIsNone(label['kind'])


class TestPackages(unittest.TestCase):
    def test_basic_record_shape(self):
        records, held, _ev = pegasus.parse_package(package())
        self.assertEqual(held, [])
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['region'], 'EUR')
        self.assertEqual(record['kind'], 'base')
        contribution = record['sources'][0]
        self.assertEqual(contribution['provider'], 'Akirabox')
        self.assertEqual(contribution['filename'], 'abc')
        self.assertEqual(contribution['format'], 'unknown')

    def test_ps4_identity_accepted(self):
        records, held, _ev = pegasus.parse_package(package(titleId='CUSA12345'))
        self.assertEqual(len(records), 1)
        self.assertEqual(held, [])

    def test_unsupported_identity_quarantined(self):
        records, held, _ev = pegasus.parse_package(package(titleId='XXXX12345'))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'unsupported title identity')

    def test_region_falls_back_to_description(self):
        records, held, _ev = pegasus.parse_package(package(
            downloadLinks=[{'name': '12.xx Base - Akirabox',
                            'url': 'https://example.test/f/abc'}]))
        self.assertEqual(records[0]['region'], 'EUR')

    def test_missing_region_quarantined(self):
        records, held, _ev = pegasus.parse_package(package(
            description='no region here',
            downloadLinks=[{'name': '12.xx Base - Akirabox',
                            'url': 'https://example.test/f/abc'}]))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'link region is not declared')

    def test_update_and_dlc_declare_requires(self):
        records, _, _ev = pegasus.parse_package(package(downloadLinks=[
            {'name': 'EUR 9.xx Update 01.003 - Akirabox', 'url': 'https://example.test/u/1'},
            {'name': 'EUR 9.xx DLC - Akirabox', 'url': 'https://example.test/d/1'}]))
        by_kind = {r['kind']: r for r in records}
        self.assertEqual(by_kind['update']['requires']['title_id'], 'PPSA12345')
        self.assertEqual(by_kind['dlc']['requires']['title_id'], 'PPSA12345')

    def test_dlc_category_conflicts_quarantined(self):
        records, held, _ev = pegasus.parse_package(package(
            category='dlc',
            downloadLinks=[{'name': 'EUR 12.xx Game (v01.000.000) (DLC) - Akirabox',
                            'url': 'https://example.test/f/abc'}]))
        self.assertEqual(records, [])
        self.assertTrue(any('ambiguous' in h['reason'] or 'not declared' in h['reason']
                            for h in held))

    def test_query_token_filename_and_exact_url(self):
        url = 'https://example.test/?lmn967owagqzuut45um1'
        records, held, _ev = pegasus.parse_package(package(
            downloadLinks=[{'name': 'EUR 12.xx Base - 1fichier', 'url': url}]))
        self.assertEqual(held, [])
        self.assertEqual(records[0]['sources'][0]['filename'], 'lmn967owagqzuut45um1')
        self.assertEqual(records[0]['sources'][0]['url'], url)

    def test_affiliate_query_quarantined(self):
        records, held, _ev = pegasus.parse_package(package(
            downloadLinks=[{'name': 'EUR 12.xx Base - 1fichier',
                            'url': 'https://example.test/?abc&af=4186346'}]))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'link URL has no safe filename')

    def test_non_https_quarantined(self):
        records, held, _ev = pegasus.parse_package(package(
            downloadLinks=[{'name': 'EUR 12.xx Base - Akirabox',
                            'url': 'http://example.test/f/abc'}]))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'link URL is not an absolute HTTPS URL')

    def test_chunking_at_canonical_cap(self):
        links = [{'name': f'EUR 12.xx Base - Provider{i % 3} part {i}',
                  'url': f'https://example.test/f/{i}'} for i in range(40)]
        records, held, _ev = pegasus.parse_package(package(downloadLinks=links))
        self.assertEqual(held, [])
        self.assertEqual(sorted(len(r['sources']) for r in records), [8, 32])
        self.assertTrue(all(r['identity'] if 'identity' in r else True for r in records))


class TestDocument(unittest.TestCase):
    def test_schema_drift_refused(self):
        with self.assertRaises(pegasus.SchemaError):
            pegasus.parse_document({'name': 'DLPSGame', 'version': 2, 'packages': []})
        with self.assertRaises(pegasus.SchemaError):
            pegasus.parse_document({'name': 'Other', 'version': 1, 'packages': []})
        with self.assertRaises(pegasus.SchemaError):
            pegasus.parse_document({'name': 'DLPSGame', 'version': 1, 'packages': {}})

    def test_trimmed_fixture(self):
        document = json.loads(FIXTURE.read_text())
        records, held, _ev = pegasus.parse_document(document)
        self.assertGreaterEqual(len(records), 12)
        reasons = {h['reason'] for h in held}
        self.assertIn('backport variant has no canonical kind', reasons)
        self.assertIn('DLC-category package with base-game links is ambiguous', reasons)
        kinds = {r['kind'] for r in records}
        self.assertIn('base', kinds)
        self.assertIn('update', kinds)
        # every emitted record respects the canonical per-record cap
        self.assertTrue(all(len(r['sources']) <= 32 for r in records))


if __name__ == '__main__':
    unittest.main()


class TestReviewFixes(unittest.TestCase):
    def test_descriptive_parentheticals_are_not_kind_tokens(self):
        for name in ('USA Mystery (Base Game) - Provider',
                     'USA Mystery (Update notes) - Provider'):
            label = pegasus.parse_label(name)
            self.assertIsNone(label['kind'], name)

    def test_conflicting_kind_claims_quarantine(self):
        label = pegasus.parse_label('USA Base Update 01.003 - Provider')
        self.assertIsNotNone(label['unsupported'])
        records, held, _ = pegasus.parse_package(package(downloadLinks=[
            {'name': 'USA Base Update 01.003 - Provider',
             'url': 'https://example.test/f/abc'}]))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'conflicting kind claims in link label')

    def test_exfat_fixture_grammar(self):
        label = pegasus.parse_label('USA exFAT 01.005 Base - DATA (exFAT) part 1')
        self.assertEqual(label['format_hint'], 'exfat')
        self.assertEqual(label['version'], '01.005')
        self.assertEqual(label['kind'], 'base')
        records, held, _ = pegasus.parse_package(package(
            description='Region: USA',
            downloadLinks=[{'name': 'USA exFAT 01.005 Base - DATA (exFAT) part 1',
                            'url': 'https://example.test/f/abc'}]))
        self.assertEqual(held, [])
        self.assertEqual(records[0]['sources'][0]['content_format'], 'exfat')

    def test_exfat_variant_does_not_collapse_in_dedup(self):
        import ps5_local_catalog as local
        source = {'id': 'pegasus-dlps', 'policy': dict(local.POLICY_DEFAULTS)}
        plain, _, _ = pegasus.parse_package(package(downloadLinks=[
            {'name': 'EUR 12.xx Base - Akirabox', 'url': 'https://example.test/f/abc'}]))
        exfat, _, _ = pegasus.parse_package(package(downloadLinks=[
            {'name': 'EUR exFAT 12.xx Base - Akirabox', 'url': 'https://example.test/f/abc'}]))
        key = lambda rec: local.normalize_record(rec, source, 'sha256:x', local.now())[2][0]['contribution_id']
        self.assertNotEqual(key(plain[0]), key(exfat[0]))

    def test_malformed_url_quarantined_not_raised(self):
        records, held, _ = pegasus.parse_package(package(downloadLinks=[
            {'name': 'EUR 12.xx Base - Akirabox', 'url': 'https://[bad/a'}]))
        self.assertEqual(records, [])
        self.assertEqual(held[0]['reason'], 'link URL is malformed')
        self.assertIn('link_id', held[0])

    def test_stable_record_and_link_identity(self):
        records, _, evidence = pegasus.parse_package(package())
        self.assertEqual(records[0]['id'], 'pegasus:PPSA12345:EUR:base')
        entry = evidence['pegasus:PPSA12345:EUR:base'][0]
        self.assertEqual(entry['link_id'],
                         pegasus.link_identity('PPSA12345', 'https://example.test/f/abc'))
        self.assertEqual(entry['label'], 'EUR 12.xx Base - Akirabox')
