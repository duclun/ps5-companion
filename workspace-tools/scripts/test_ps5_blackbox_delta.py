import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ps5_catalog as c
import ps5_blackbox_delta as bb
from pragmata_transfer import TransferError

BASE = 'a' * 40
FEED_HEAD = 'b' * 40
GENERATED = '2026-12-13T12:26:41Z'


def game(tid, title='Synthetic'):
    return {'id': tid, 'title': title, 'platform': 'ps5', 'providers': [], 'genres': [], 'features': [], 'art': {}}


def record(rid='s1'):
    return {'id': rid, 'filename': 'game.zip', 'format': 'zip', 'url': 'https://example.test/a'}


def fixture(root):
    root.mkdir(parents=True)
    (root / 'releases').mkdir()
    (root / 'pages').mkdir()
    games = [game('PPSA00001', 'Alpha'), game('PPSA00002', 'Doomed')]
    twins = [game('PPSA00003', 'Twin edition')]
    (root / 'catalog.js').write_text('var games = ' + json.dumps(games) + '; var twins = ' + json.dumps(twins) + ';')
    (root / 'releases/PPSA00001.json').write_text(json.dumps([record()]))
    (root / 'releases/PPSA00002.json').write_text('[]')
    (root / 'releases/PPSA00003.json').write_text('[]')
    (root / 'pages/PPSA00001.json').write_text(json.dumps({'about': [], 'shots': []}))
    (root / 'pages/PPSA00002.json').write_text(json.dumps({'about': [], 'shots': []}))
    # Not delta inventory: must be ignored by the filtered inventory even
    # though its content matches nothing in the base tree.
    (root / 'formats.js').write_text('var formats = [];')
    (root / 'releases/README.txt').write_text('not a release file')
    return bb.bb_inventory(root)


def feed():
    # Deliberately NO 'version' key: BlackBox updates carry none by design.
    return {'format': 1, 'base': BASE, 'generated': GENERATED,
            'games': [{'block': 'games', 'line': game('PPSA00001', 'Alpha Revised')},
                      {'block': 'games', 'line': game('PPSA00004', 'New game')}],
            'removed': ['PPSA00002'],
            'releases': {'PPSA00001': [record('s2')], 'PPSA00004': [record()]},
            'pages': {'PPSA00001': None, 'PPSA00004': {'about': ['new'], 'shots': []}}}


def blob_sha(raw):
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


def metadata(blobs, update):
    tree = [{'path': 'native/data/' + p, 'mode': '100644', 'type': 'blob', 'sha': blob_sha(b)} for p, b in blobs.items()]
    tree.append({'path': 'native/data', 'mode': '040000', 'type': 'tree', 'sha': 'd' * 40})
    tree.append({'path': 'native/data/formats.js', 'mode': '100644', 'type': 'blob', 'sha': 'e' * 40})
    tree.append({'path': 'README.md', 'mode': '100644', 'type': 'blob', 'sha': 'f' * 40})

    def fetch(url, *args):
        if url.endswith('/commits/catalog'):
            return json.dumps({'sha': FEED_HEAD}).encode()
        if '/git/trees/' in url:
            return json.dumps({'sha': 'c' * 40, 'truncated': False, 'tree': tree}).encode()
        if url.endswith('/catalog-update.json'):
            return json.dumps(update).encode()
        raise AssertionError(url)
    return fetch


class BlackBoxDeltaTests(unittest.TestCase):
    def test_refresh_publishes_snapshot_and_select_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            self.assertNotIn('formats.js', blobs)

            def verify(stage):
                staged = bb.bb_inventory(stage)
                blocks, ids = bb.delta.validate(staged)
                self.assertEqual(ids, {'PPSA00001', 'PPSA00003', 'PPSA00004'})
            with patch.object(c, 'fetch', side_effect=metadata(blobs, feed())):
                result = bb.refresh(base, cache, verify=verify)
            self.assertEqual(result['store'], 'blackbox-delta')
            self.assertEqual(result['feed_commit'], FEED_HEAD)
            self.assertEqual(result['base_commit'], BASE)
            self.assertEqual(result['generated'], GENERATED)
            self.assertEqual(result['changed_entries'], 2)
            self.assertEqual(result['removed_entries'], 1)
            self.assertEqual(result['dropped_records'], 0)
            # The storefront adapter's cache namespace is never touched.
            self.assertFalse((cache / 'blackbox').exists())
            self.assertTrue((cache / 'blackbox-delta/current.json').exists())
            self.assertFalse((cache / 'blackbox-delta/.refresh.lock').exists())
            # Local checkout is byte-identical after refresh.
            self.assertEqual(bb.bb_inventory(base), blobs)
            selected = bb.select(base, cache)
            self.assertEqual(str(selected), result['snapshot'])
            receipt = json.loads((Path(result['snapshot']).parent / 'snapshot.json').read_text())
            self.assertEqual(receipt['schema_version'], 1)
            self.assertEqual(receipt['feed_commit'], FEED_HEAD)
            self.assertEqual(receipt['base_commit'], BASE)
            self.assertEqual(receipt['generated'], GENERATED)
            self.assertEqual(receipt['base_files'], bb.delta.hashes(blobs))
            self.assertEqual(receipt['files'], bb.delta.hashes(bb.bb_inventory(selected)))
            games = {g['id']: g for g in c.js_array((selected / 'catalog.js').read_text(), 'games')}
            self.assertEqual(games['PPSA00001']['title'], 'Alpha Revised')
            self.assertIn('PPSA00004', games)
            self.assertNotIn('PPSA00002', games)
            self.assertEqual(json.loads((selected / 'releases/PPSA00001.json').read_text()), [record('s2')])
            self.assertFalse((selected / 'releases/PPSA00002.json').exists())
            self.assertFalse((selected / 'pages/PPSA00001.json').exists())
            self.assertEqual(json.loads((selected / 'pages/PPSA00004.json').read_text()), {'about': ['new'], 'shots': []})

    def test_missing_version_accepted_but_bad_format_and_timestamp_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            update = feed()
            self.assertNotIn('version', update)
            with patch.object(c, 'fetch', side_effect=metadata(blobs, update)):
                bb.refresh(base, cache, verify=lambda stage: None)
            self.assertTrue((cache / 'blackbox-delta/current.json').exists())
            pointer = (cache / 'blackbox-delta/current.json').read_bytes()
            for mutate in (lambda f: f.update(format=2),
                           lambda f: f.update(format='1'),
                           lambda f: f.update(generated='not-a-date'),
                           lambda f: f.update(generated='2026-13-40T99:99:99Z'),
                           lambda f: f.update(base='xyz')):
                bad = feed(); mutate(bad)
                with self.subTest(bad=bad), patch.object(c, 'fetch', side_effect=metadata(blobs, bad)):
                    with self.assertRaises(TransferError):
                        bb.refresh(base, cache, verify=lambda stage: None)
                self.assertEqual((cache / 'blackbox-delta/current.json').read_bytes(), pointer)
                self.assertFalse((cache / 'blackbox-delta/.refresh.lock').exists())

    def test_base_inventory_mismatch_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            (base / 'releases/PPSA00001.json').write_text('[{"local": "edit"}]')
            with patch.object(c, 'fetch', side_effect=metadata(blobs, feed())):
                with self.assertRaisesRegex(TransferError, 'differs from delta base'):
                    bb.refresh(base, cache, verify=lambda stage: None)
            self.assertFalse((cache / 'blackbox-delta/current.json').exists())
            self.assertFalse((cache / 'blackbox-delta/.refresh.lock').exists())
            (base / 'releases/PPSA00003.json').unlink()
            with patch.object(c, 'fetch', side_effect=metadata(blobs, feed())):
                with self.assertRaisesRegex(TransferError, 'does not match the delta base file set'):
                    bb.refresh(base, cache, verify=lambda stage: None)
            self.assertFalse((cache / 'blackbox-delta/current.json').exists())

    def test_select_refuses_tampered_snapshot_and_changed_base(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            # No pointer yet: select returns the checkout itself.
            self.assertEqual(bb.select(base, cache), base)
            with patch.object(c, 'fetch', side_effect=metadata(blobs, feed())):
                result = bb.refresh(base, cache, verify=lambda stage: None)
            selected = Path(result['snapshot'])
            (selected / 'releases/PPSA00004.json').write_text('[]')
            with self.assertRaisesRegex(TransferError, 'delta snapshot changed'):
                bb.select(base, cache)
            (selected / 'releases/PPSA00004.json').write_text(json.dumps([record()]))
            self.assertEqual(bb.select(base, cache), selected)
            (base / 'releases/PPSA00001.json').write_text('[{"local": "edit"}]')
            with self.assertRaisesRegex(TransferError, 'local catalog changed'):
                bb.select(base, cache)

    def test_multi_url_bundle_records_are_excluded_and_counted(self):
        # BlackBox bundles multi-file sources by joining URLs with CRLF in
        # one record (observed live in a SuperPSX FileKeeper record). The
        # single-URL release model cannot hold them; they are excluded and
        # counted, never split or truncated.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            update = feed()
            bundle = record('bundle')
            bundle['url'] = 'https://example.test/full.pkg\r\nhttps://example.test/fix.pkg'
            bundle['browserUrl'] = bundle['url']
            update['releases']['PPSA00001'] = [record('s2'), bundle]
            with patch.object(c, 'fetch', side_effect=metadata(blobs, update)):
                result = bb.refresh(base, cache, verify=lambda stage: None)
            self.assertEqual(result['dropped_records'], 1)
            selected = bb.select(base, cache)
            self.assertEqual(json.loads((selected / 'releases/PPSA00001.json').read_text()), [record('s2')])

    def test_lock_refused_and_not_stolen(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; fixture(base); cache = root / 'cache'
            directory = cache / 'blackbox-delta'; directory.mkdir(parents=True)
            (directory / '.refresh.lock').touch()
            with self.assertRaisesRegex(TransferError, 'lock exists'):
                bb.refresh(base, cache, verify=lambda stage: None)
            self.assertTrue((directory / '.refresh.lock').exists())

    def test_failed_staging_keeps_last_good_pointer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); base = root / 'data'; blobs = fixture(base); cache = root / 'cache'
            with patch.object(c, 'fetch', side_effect=metadata(blobs, feed())):
                bb.refresh(base, cache, verify=lambda stage: None)
            pointer = (cache / 'blackbox-delta/current.json').read_bytes()
            changed = feed(); changed['games'][0]['line']['title'] = 'Different content'
            with patch.object(c, 'fetch', side_effect=metadata(blobs, changed)):
                with self.assertRaisesRegex(TransferError, 'test verifier'):
                    bb.refresh(base, cache, verify=lambda stage: (_ for _ in ()).throw(TransferError('test verifier failed')))
            self.assertEqual((cache / 'blackbox-delta/current.json').read_bytes(), pointer)


if __name__ == '__main__':
    unittest.main()
