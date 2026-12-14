"""Phase 2A discovery + enrichment tests (issue #7).

Everything runs offline: FixtureTransport replays scripted responses, and
one integration test uses a loopback HTTP server. No live source, no game
downloads."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ps5_local_catalog as local
import ps5_discovery as discovery
import ps5_pegasus as pegasus
from pragmata_transfer import TransferError

pegasus_identity = pegasus.link_identity

ROOT = Path(__file__).resolve().parents[1]
FEED = 'https://feed.example.test/list'
FEED2 = 'https://feed.example.test/list?page=2'


def artifact(**overrides):
    row = {'provider': 'Archive.org', 'url': 'https://example.test/game.zip', 'format': 'zip',
           'artifact_format': 'Game folder', 'filename': 'game.zip', 'version': '1.0',
           'advertised_size': 100, 'sha256': 'a' * 64}
    row.update(overrides)
    return row


def record(**overrides):
    row = {'title_id': 'PPSA00001', 'title': 'Fixture Game', 'region': 'EUR',
           'sources': [artifact()]}
    row.update(overrides)
    return row


def page(records, next_url=None, **headers):
    body = json.dumps({'records': records, 'next': next_url}).encode()
    return {'status': 200, 'headers': {'content-type': 'application/json', **headers}, 'body': body}


def feed_source(source_id='feed-test', budgets=None, **discovery_overrides):
    policy = {'version': 1, 'enabled': True, 'start_url': FEED,
              'origins': [{'host': 'feed.example.test', 'path_prefix': '/'}],
              'media_types': ['application/json'], 'deletion': 'tombstone-on-complete'}
    if budgets:
        policy['budgets'] = budgets
    policy.update(discovery_overrides)
    return {'id': source_id, 'name': source_id, 'enabled': True, 'adapter': 'feed-json',
            'adapter_version': 1, 'schema_version': 1, 'policy': dict(local.POLICY_DEFAULTS),
            'discovery': policy}


def fast_clock():
    state = {'t': 1000.0, 'sleeps': []}

    def clock():
        return state['t']

    def sleeper(seconds):
        state['sleeps'].append(seconds)
        state['t'] += seconds

    return state, clock, sleeper


class DiscoveryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / 'lc'
        self.clock_state, self.clock, self.sleeper = fast_clock()
        sources = local.default_registry()['sources'] + [
            feed_source(),
            {'id': 'enrich-test', 'name': 'Enrichment fixture', 'enabled': True,
             'adapter': 'enrichment-json', 'adapter_version': 1, 'schema_version': 1,
             'policy': dict(local.POLICY_DEFAULTS)},
        ]
        local.save_registry(self.root, {'schema_version': 1, 'sources': sources})

    def run_discovery(self, transport, source_id='feed-test', **kwargs):
        kwargs.setdefault('clock', self.clock)
        kwargs.setdefault('sleeper', self.sleeper)
        return discovery.discover(self.root, source_id, transport=transport, **kwargs)

    def approve_all(self):
        for candidate in local.load_candidates(self.root)['candidates']:
            if candidate['status'] == 'pending':
                local.decide(self.root, candidate['candidate_id'], 'approved')

    def published_titles(self):
        published = local.load_published(self.root)
        return {e['identity']['title_id'] for e in published['entries']} if published else set()


class TestDiscovery(DiscoveryCase):
    def test_two_page_run_creates_candidates_and_publishes(self):
        transport = discovery.FixtureTransport({
            FEED: [page([record()], FEED2)],
            FEED2: [page([record(title_id='PPSA00002', title='Second', region='USA',
                                  sources=[artifact(url='https://example.test/two.zip')])])],
        })
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['pages'], 2)
        self.assertEqual(summary['created'], 2)
        self.approve_all()
        local.publish(self.root)
        self.assertEqual(self.published_titles(), {'PPSA00001', 'PPSA00002'})

    def test_repeat_run_is_unchanged_and_uses_conditional_cache(self):
        transport = discovery.FixtureTransport({
            FEED: [page([record()], None, etag='"v1"'),
                   {'status': 304, 'headers': {}, 'body': b''}],
        })
        first = self.run_discovery(transport)
        self.assertEqual(first['status'], 'complete')
        second = self.run_discovery(transport)
        self.assertEqual(second['status'], 'complete')
        self.assertEqual(second['created'], 0)
        self.assertEqual(transport.calls[-1][1].get('If-None-Match'), '"v1"')

    def test_resume_after_failed_page_without_duplicates(self):
        transport = discovery.FixtureTransport({
            FEED: [page([record()], FEED2)],
            FEED2: [{'error': 'connection reset'}],
        })
        budgets = dict(local.DISCOVERY_DEFAULTS, max_retries=0, min_interval_seconds=0)
        local.save_registry(self.root, {'schema_version': 1, 'sources':
                                        local.load_registry(self.root)['sources'][:-2] +
                                        [feed_source(budgets=budgets),
                                         local.load_registry(self.root)['sources'][-1]]})
        first = self.run_discovery(transport)
        self.assertEqual(first['status'], 'incomplete')
        self.assertEqual(first['created'], 1)
        transport.routes[FEED2] = [page([record(title_id='PPSA00002', title='Second',
                                                sources=[artifact(url='https://example.test/two.zip')])])]
        second = self.run_discovery(transport, resume=True)
        self.assertEqual(second['status'], 'complete')
        self.assertEqual(second['resumed_from'], first['run_id'])
        pending = [c for c in local.load_candidates(self.root)['candidates'] if c['status'] == 'pending']
        self.assertEqual(len(pending), 2)

    def test_page_budget_stops_without_tombstones(self):
        transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)],
                                                  FEED2: [page([record(title_id='PPSA00002', title='Two')])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, max_pages=1, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('page budget', summary['error'])

    def test_request_and_time_budgets(self):
        transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)], FEED2: [page([])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, max_requests=1, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('request budget', summary['error'])

    def test_response_and_total_byte_caps(self):
        big = page([record(title='x' * 500)])
        transport = discovery.FixtureTransport({FEED: [big]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, max_response_bytes=128,
                                          min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('per-response byte cap', summary['error'])

    def test_gzip_body_is_accounted_decompressed(self):
        step = page([record(title='y' * 400)])
        step['gzip'] = True
        transport = discovery.FixtureTransport({FEED: [step]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, max_response_bytes=256,
                                          min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('per-response byte cap', summary['error'])

    def test_rate_limit_sleeps_between_requests_to_one_origin(self):
        transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)], FEED2: [page([])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=5))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'complete')
        self.assertTrue(any(wait >= 5 for wait in self.clock_state['sleeps']))

    def test_retries_on_server_error_then_success(self):
        transport = discovery.FixtureTransport({
            FEED: [{'status': 503, 'headers': {}, 'body': b''}, page([record()])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['requests'], 2)

    def test_redirect_within_origin_followed_and_escape_refused(self):
        transport = discovery.FixtureTransport({
            FEED: [{'status': 302, 'headers': {'location': FEED2}, 'body': b''}],
            FEED2: [page([record()])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        self.assertEqual(self.run_discovery(transport)['status'], 'complete')
        escape = discovery.FixtureTransport({
            FEED: [{'status': 302, 'headers': {'location': 'https://evil.example.test/x'}, 'body': b''}]})
        summary = self.run_discovery(escape)
        self.assertNotEqual(summary['status'], 'complete')

    def test_unsupported_media_and_malformed_pages_are_incomplete(self):
        html = discovery.FixtureTransport({FEED: [{'status': 200, 'headers': {'content-type': 'text/html'},
                                                    'body': b'<html>installer</html>'}]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        self.assertEqual(self.run_discovery(html)['status'], 'incomplete')
        bad = discovery.FixtureTransport({FEED: [{'status': 200, 'headers': {'content-type': 'application/json'},
                                                  'body': b'{not json'}]})
        self.assertEqual(self.run_discovery(bad)['status'], 'incomplete')
        self.assertEqual(local.load_candidates(self.root)['candidates'], [])

    def test_partial_traversal_never_tombstones_but_complete_one_does(self):
        both = discovery.FixtureTransport({FEED: [page([record(), record(
            title_id='PPSA00002', title='Second', sources=[artifact(url='https://example.test/two.zip')])])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        self.run_discovery(both)
        self.approve_all()
        local.publish(self.root)
        broken = discovery.FixtureTransport({
            FEED: [page([record()], FEED2)],
            FEED2: [{'status': 200, 'headers': {'content-type': 'application/json'}, 'body': b'garbage'}]})
        summary = self.run_discovery(broken)
        self.assertEqual(summary['status'], 'incomplete')
        tombstones = [c for c in local.load_candidates(self.root)['candidates'] if c['change'] == 'tombstone']
        self.assertEqual(tombstones, [])
        only_one = discovery.FixtureTransport({FEED: [page([record()])]})
        summary = self.run_discovery(only_one)
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['tombstones'], 1)

    def test_cancellation_is_resumable_and_keeps_page_one(self):
        transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)], FEED2: [page([])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        calls = {'n': 0}

        def cancel_check():
            calls['n'] += 1
            return calls['n'] > 3

        summary = self.run_discovery(transport, cancel_check=cancel_check)
        self.assertEqual(summary['status'], 'cancelled')
        self.assertEqual(summary['created'], 1)
        state = discovery.discover_status(self.root, 'feed-test')['feed-test']
        self.assertIsNotNone(state['checkpoint'])

    def test_dry_run_persists_nothing(self):
        transport = discovery.FixtureTransport({FEED: [page([record()])]})
        summary = self.run_discovery(transport, dry_run=True)
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(local.load_candidates(self.root)['candidates'], [])
        state = discovery.discover_status(self.root, 'feed-test')['feed-test']
        self.assertIsNone(state['checkpoint'])
        self.assertEqual(state['runs'], [])

    def test_source_failures_are_isolated(self):
        broken = feed_source('feed-broken', budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        broken['discovery']['start_url'] = 'https://feed.example.test/broken'
        registry = local.load_registry(self.root)
        registry['sources'].append(broken)
        local.save_registry(self.root, registry)
        transport = discovery.FixtureTransport({
            FEED: [page([record()])],
            'https://feed.example.test/broken': [{'error': 'dns failure'}]})
        bad = self.run_discovery(transport, 'feed-broken')
        self.assertEqual(bad['status'], 'incomplete')
        good = self.run_discovery(transport, 'feed-test')
        self.assertEqual(good['status'], 'complete')

    def test_record_id_multimap_keeps_collisions(self):
        first = record(id='SRC-1')
        second = record(id='SRC-1', title='Different Game',
                        sources=[artifact(url='https://example.test/other.zip')])
        transport = discovery.FixtureTransport({FEED: [page([first, second])]})
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        registry = local.load_registry(self.root)
        registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
        local.save_registry(self.root, registry)
        self.run_discovery(transport)
        multimap = json.loads((self.root / 'discovery' / 'feed-test' / 'records.json').read_text())
        self.assertEqual(len(multimap['SRC-1']['content_hashes']), 2)
        self.assertEqual(len(multimap['SRC-1']['identities']), 1)

    def test_registry_rejects_discovery_over_hard_caps(self):
        source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, max_requests=10 ** 6))
        with self.assertRaises(TransferError):
            local.save_registry(self.root, {'schema_version': 1, 'sources': [source]})
        bad_origin = feed_source()
        bad_origin['discovery']['origins'] = [{'host': 'not a host!', 'path_prefix': '/'}]
        with self.assertRaises(TransferError):
            local.save_registry(self.root, {'schema_version': 1, 'sources': [bad_origin]})

    def test_loopback_http_integration(self):
        body = json.dumps({'records': [record()], 'next': None}).encode()
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen['if_none_match'] = self.headers.get('If-None-Match')
                if self.headers.get('If-None-Match') == '"loop1"':
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('ETag', '"loop1"')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            source = feed_source(budgets=dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
            source['discovery']['start_url'] = f'http://127.0.0.1:{port}/feed'
            source['discovery']['origins'] = [{'host': '127.0.0.1', 'path_prefix': '/'}]
            source['discovery']['allow_loopback_http'] = True
            registry = local.load_registry(self.root)
            registry['sources'] = [source if s['id'] == 'feed-test' else s for s in registry['sources']]
            local.save_registry(self.root, registry)
            transport = discovery.HttpTransport()
            first = self.run_discovery(transport)
            self.assertEqual(first['status'], 'complete')
            second = self.run_discovery(transport)
            self.assertEqual(second['status'], 'complete')
            self.assertEqual(seen['if_none_match'], '"loop1"')
        finally:
            server.shutdown()


class TestEnrichment(DiscoveryCase):
    def publish_fixture(self):
        path = self.tmp / 'seed.json'
        path.write_text(json.dumps({'schema_version': 1, 'source_id': 'manual',
                                    'records': [record()]}))
        local.import_file(self.root, path)
        self.approve_all()
        local.publish(self.root)

    def test_title_id_evidence_applies_as_candidate_and_override_wins(self):
        self.publish_fixture()
        result = discovery.enrich(self.root, {'schema_version': 1, 'source_id': 'enrich-test',
                                              'records': [{'title_id': 'PPSA00001', 'region': 'EUR',
                                                           'fields': {'developer': 'Enriched Dev'}}]})
        self.assertEqual(result['resolved'], 1)
        applied = discovery.enrich_apply(self.root)
        self.assertEqual(len(applied['candidates']), 1)
        local.set_override(self.root, {'platform': 'ps5', 'title_id': 'PPSA00001',
                                       'region': 'EUR', 'kind': 'base'}, 'developer', 'Manual Dev')
        self.approve_all()
        local.publish(self.root)
        entry = local.load_published(self.root)['entries'][0]
        self.assertEqual(entry['fields']['developer'], 'Manual Dev')
        local.clear_override(self.root, {'platform': 'ps5', 'title_id': 'PPSA00001',
                                         'region': 'EUR', 'kind': 'base'})
        local.publish(self.root)
        entry = local.load_published(self.root)['entries'][0]
        self.assertEqual(entry['fields']['developer'], 'Enriched Dev')

    def test_name_only_match_is_never_equated_with_a_title_id(self):
        self.publish_fixture()
        result = discovery.enrich(self.root, {'schema_version': 1, 'source_id': 'enrich-test',
                                              'records': [{'name': 'Fixture Game',
                                                           'fields': {'developer': 'Name Dev'}}]})
        self.assertEqual(result['name_match'], 1)
        applied = discovery.enrich_apply(self.root)
        self.assertEqual(applied['candidates'], [])
        entry = local.load_published(self.root)['entries'][0]
        self.assertNotIn('developer', entry['fields'])

    def test_ambiguous_title_id_is_not_applied(self):
        path = self.tmp / 'seed.json'
        path.write_text(json.dumps({'schema_version': 1, 'source_id': 'manual', 'records': [
            record(), record(region='USA', sources=[artifact(url='https://example.test/usa.zip')])]}))
        local.import_file(self.root, path)
        self.approve_all()
        local.publish(self.root)
        result = discovery.enrich(self.root, {'schema_version': 1, 'source_id': 'enrich-test',
                                              'records': [{'title_id': 'PPSA00001',
                                                           'fields': {'developer': 'Amb Dev'}}]})
        self.assertEqual(result['ambiguous'], 1)
        self.assertEqual(discovery.enrich_apply(self.root)['candidates'], [])


if __name__ == '__main__':
    unittest.main()


class TestReviewRegressions(DiscoveryCase):
    """Regressions for the PR #8 independent review (7 findings)."""

    def set_feed_budgets(self, **budgets):
        registry = local.load_registry(self.root)
        for source in registry['sources']:
            if source['id'] == 'feed-test':
                source['discovery']['budgets'] = budgets
        local.save_registry(self.root, registry)

    def publish_seed(self, records):
        transport = discovery.FixtureTransport({FEED: [page(records)]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'complete')
        self.approve_all()
        local.publish(self.root)

    def test_quarantined_record_blocks_tombstones_uninterrupted_and_resumed(self):
        good_b = record(title_id='PPSA00002', title='Second',
                        sources=[artifact(url='https://example.test/two.zip')])
        self.publish_seed([record(), good_b])
        bad_b = record(title_id='PPSA00002', title='Second',
                       sources=[artifact(url='https://example.test/two.zip', filename='../bad.zip')])
        # Uninterrupted: B present but quarantined -> no tombstone.
        transport = discovery.FixtureTransport({FEED: [page([record(), bad_b])]})
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'complete')
        self.assertTrue(summary['deletion_uncertain'])
        self.assertEqual(summary['tombstones'], 0)
        self.assertIn('PPSA00002', self.published_titles())
        # Resumed: page 1 quarantines B, page 2 fails, resume completes -
        # the carried quarantine still blocks removal inference.
        transport = discovery.FixtureTransport({
            FEED: [page([record(), bad_b], FEED2)],
            FEED2: [{'error': 'down'}]})
        registry = local.load_registry(self.root)
        for source in registry['sources']:
            if source['id'] == 'feed-test':
                source['discovery']['budgets']['max_retries'] = 0
        local.save_registry(self.root, registry)
        first = self.run_discovery(transport)
        self.assertEqual(first['status'], 'incomplete')
        transport.routes[FEED2] = [page([])]
        second = self.run_discovery(transport, resume=True)
        self.assertEqual(second['status'], 'complete')
        self.assertTrue(second['deletion_uncertain'])
        self.assertEqual(second['tombstones'], 0)
        self.assertIn('PPSA00002', self.published_titles())

    def test_resume_refuses_origins_changed_since_checkpoint(self):
        transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)],
                                                  FEED2: [{'error': 'down'}]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_retries=0))
        self.assertEqual(self.run_discovery(transport)['status'], 'incomplete')
        registry = local.load_registry(self.root)
        for source in registry['sources']:
            if source['id'] == 'feed-test':
                source['discovery']['origins'] = [{'host': 'other.example.test', 'path_prefix': '/'}]
                source['discovery']['start_url'] = 'https://other.example.test/list'
        local.save_registry(self.root, registry)
        calls_before = len(transport.calls)
        with self.assertRaises(TransferError):
            self.run_discovery(transport, resume=True)
        self.assertEqual(len(transport.calls), calls_before)

    def test_dot_segment_and_encoded_paths_are_refused(self):
        policy = local.discovery_policy(feed_source())
        for url in ('https://feed.example.test/allowed/../outside',
                    'https://feed.example.test/%2e%2e/outside',
                    'https://feed.example.test/a/./b'):
            with self.assertRaises(TransferError):
                discovery.validate_target(url, policy)
        self.assertEqual(discovery.validate_target(FEED + '?a=1&b=2', policy), FEED + '?a=1&b=2')

    def test_gzip_expansion_is_bounded_and_truncation_refused(self):
        import zlib as _zlib
        big = page([record(title='z' * 4000)])
        big['gzip'] = True
        transport = discovery.FixtureTransport({FEED: [big]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0,
                                     max_response_bytes=1024))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('per-response byte cap', summary['error'])
        # Truncated gzip (trailer removed) never completes.
        raw = json.dumps({'records': [record()], 'next': None}).encode()
        compressor = _zlib.compressobj(9, _zlib.DEFLATED, 16 + _zlib.MAX_WBITS)
        wire = compressor.compress(raw) + compressor.flush()
        truncated = {'status': 200, 'headers': {'content-type': 'application/json',
                                                'content-encoding': 'gzip'}, 'body': wire[:-8]}
        transport = discovery.FixtureTransport({FEED: [truncated]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('gzip', summary['error'])

    def test_cached_page_is_bounded_by_current_budgets(self):
        transport = discovery.FixtureTransport({
            FEED: [page([record()], None, etag='"big"'), {'status': 304, 'headers': {}, 'body': b''}]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        self.assertEqual(self.run_discovery(transport)['status'], 'complete')
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0,
                                     max_response_bytes=32, max_total_bytes=32))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertEqual(summary['tombstones'], 0)

    def test_deadline_applies_during_streaming(self):
        ticks = {'n': 0}

        def clock():
            return 1000.0 + ticks['n'] * 10

        def slow_chunks():
            ticks['n'] += 1
            yield json.dumps({'records': [record()], 'next': None}).encode()

        class SlowTransport:
            def fetch(self, url, headers):
                return {'status': 200, 'headers': {'content-type': 'application/json'},
                        'chunks': slow_chunks()}

        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_seconds=1))
        summary = discovery.discover(self.root, 'feed-test', transport=SlowTransport(),
                                     clock=clock, sleeper=lambda s: None)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('time budget', summary['error'])
        self.assertEqual(summary['tombstones'], 0)

    def test_enrichment_compares_underlying_truth_not_override(self):
        identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
        path = self.tmp / 'seed.json'
        path.write_text(json.dumps({'schema_version': 1, 'source_id': 'manual',
                                    'records': [record(title='Imported A')]}))
        local.import_file(self.root, path)
        self.approve_all()
        local.publish(self.root)
        local.set_override(self.root, identity, 'title', 'Corrected B')
        local.publish(self.root)
        result = discovery.enrich(self.root, {'schema_version': 1, 'source_id': 'enrich-test',
                                              'records': [{'title_id': 'PPSA00001', 'region': 'EUR',
                                                           'fields': {'title': 'Corrected B'}}]})
        self.assertEqual(result['resolved'], 1)
        applied = discovery.enrich_apply(self.root)
        self.assertEqual(len(applied['candidates']), 1)
        self.approve_all()
        local.publish(self.root)
        entry = local.load_published(self.root)['entries'][0]
        self.assertEqual(entry['fields']['title'], 'Corrected B')
        local.clear_override(self.root, identity)
        local.publish(self.root)
        entry = local.load_published(self.root)['entries'][0]
        self.assertEqual(entry['fields']['title'], 'Corrected B')
        self.assertEqual(entry['field_provenance']['title']['source_id'], 'enrich-test')

    def test_discover_status_redacts_signed_urls_but_state_keeps_exact(self):
        signed = artifact(url='https://example.test/game.zip?token=SYNTHETICSECRET')
        transport = discovery.FixtureTransport({
            FEED: [page([record(sources=[signed])], FEED2)],
            FEED2: [{'error': 'down'}]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_retries=0))
        self.assertEqual(self.run_discovery(transport)['status'], 'incomplete')
        status = discovery.discover_status(self.root, 'feed-test')
        self.assertNotIn('SYNTHETICSECRET', json.dumps(status))
        raw_checkpoint = (self.root / 'discovery' / 'feed-test' / 'checkpoint.json').read_text()
        self.assertIn('SYNTHETICSECRET', raw_checkpoint)


class TestReReviewRegressions(DiscoveryCase):
    """Regressions for the PR #8 re-review (4 remaining boundary cases)."""

    def set_feed_budgets(self, **budgets):
        registry = local.load_registry(self.root)
        for source in registry['sources']:
            if source['id'] == 'feed-test':
                source['discovery']['budgets'] = budgets
        local.save_registry(self.root, registry)

    def test_total_budget_bounds_decompression_before_allocation(self):
        big = page([record(title='z' * 4000)])
        big['gzip'] = True
        transport = discovery.FixtureTransport({FEED: [big]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0,
                                     max_response_bytes=8 * 1024 * 1024, max_total_bytes=1024))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('total byte budget', summary['error'])
        self.assertLessEqual(summary['bytes'], 1024 + 4096)

    def test_redaction_covers_secret_keys_and_urls_embedded_in_prose(self):
        bad = record(title_id='PPSA00009', title='Bad', archive_password='SYNTHETICPW')
        transport = discovery.FixtureTransport({
            FEED: [page([record(), bad], FEED2)],
            FEED2: [{'error': 'failure at https://example.test/list?token=EMBEDDEDTOKEN'}]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_retries=0))
        summary = self.run_discovery(transport)
        self.assertNotIn('EMBEDDEDTOKEN', summary['error'] or '')
        status = discovery.discover_status(self.root, 'feed-test')
        rendered = json.dumps(status)
        self.assertNotIn('SYNTHETICPW', rendered)
        self.assertNotIn('EMBEDDEDTOKEN', rendered)
        raw_checkpoint = (self.root / 'discovery' / 'feed-test' / 'checkpoint.json').read_text()
        self.assertIn('SYNTHETICPW', raw_checkpoint)

    def test_http_transport_timeout_capped_by_remaining_allowance(self):
        transport = discovery.HttpTransport(timeout=15, remaining=lambda: 1.0)
        self.assertEqual(transport._effective_timeout(), 1.0)
        transport = discovery.HttpTransport(timeout=15, remaining=lambda: 90.0)
        self.assertEqual(transport._effective_timeout(), 15)
        transport = discovery.HttpTransport(timeout=15)
        self.assertEqual(transport._effective_timeout(), 15)

    def test_body_read_failures_are_recoverable_run_outcomes(self):
        def resetting_chunks():
            yield json.dumps({'records': [record()], 'next': None}).encode()[:10]
            raise OSError('body connection reset')

        class ResetTransport:
            def fetch(self, url, headers):
                return {'status': 200, 'headers': {'content-type': 'application/json'},
                        'chunks': resetting_chunks()}

        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_retries=0))
        summary = discovery.discover(self.root, 'feed-test', transport=ResetTransport(),
                                     clock=self.clock, sleeper=self.sleeper)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('body read failed', summary['error'])
        runs = json.loads((self.root / 'discovery' / 'feed-test' / 'runs.json').read_text())
        self.assertEqual(runs[-1]['status'], 'incomplete')
        self.assertEqual(summary['tombstones'], 0)

    # ------------------------------------------------ pegasus adapter

    def _pegasus_source(self):
        registry = local.load_registry(self.root)
        registry['sources'].append({
            'id': 'pegasus-test', 'name': 'Pegasus fixture', 'enabled': True,
            'adapter': 'pegasus-json', 'adapter_version': 1, 'schema_version': 1,
            'policy': dict(local.POLICY_DEFAULTS, max_records=5000,
                           max_bytes=16 * 1024 * 1024),
            'discovery': {'version': 1, 'enabled': True,
                          'start_url': 'https://pegasus.example.test/catalogs/dlps.json',
                          'origins': [{'host': 'pegasus.example.test',
                                       'path_prefix': '/catalogs/'}],
                          'media_types': ['application/json'],
                          'budgets': dict(local.DISCOVERY_DEFAULTS,
                                           min_interval_seconds=0, max_retries=0),
                          'deletion': 'tombstone-on-complete'}})
        local.save_registry(self.root, registry)

    def _pegasus_transport(self, document):
        body = json.dumps(document).encode()
        step = {'status': 200, 'headers': {'content-type': 'application/json'}, 'body': body}
        return discovery.FixtureTransport(
            {'https://pegasus.example.test/catalogs/dlps.json': [step]})

    def test_pegasus_fixture_discovery_creates_candidates(self):
        self._pegasus_source()
        document = json.loads((Path(__file__).with_name('fixtures')
                               / 'pegasus-dlps-trimmed.json').read_text())
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['status'], 'complete')
        self.assertGreater(summary['created'], 0)
        # the trimmed fixture contains quarantined content (backports,
        # a DLC-category conflict): deletion inference must stay off.
        self.assertGreater(summary['rejected'], 0)
        self.assertEqual(summary['tombstones'], 0)
        self.assertTrue(summary['deletion_uncertain'])
        candidates = local.load_candidates(self.root)['candidates']
        self.assertTrue(any(c['source_id'] == 'pegasus-test' for c in candidates))

    def test_pegasus_clean_document_can_complete_without_uncertainty(self):
        self._pegasus_source()
        document = {'name': 'DLPSGame', 'version': 1, 'packages': [
            {'titleId': 'PPSA12345', 'title': 'Clean', 'category': 'game',
             'description': 'Region: EUR',
             'downloadLinks': [{'name': 'EUR 12.xx Base - Akirabox',
                                'url': 'https://example.test/f/abc'}]}]}
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['rejected'], 0)
        self.assertFalse(summary['deletion_uncertain'])

    def test_pegasus_malformed_link_is_quarantined_with_receipt(self):
        self._pegasus_source()
        document = {'name': 'DLPSGame', 'version': 1, 'packages': [
            {'titleId': 'PPSA12345', 'title': 'Mixed', 'category': 'game',
             'description': 'Region: EUR',
             'downloadLinks': [
                 {'name': 'EUR 12.xx Base - Akirabox', 'url': 'https://[bad/a'},
                 {'name': 'EUR 12.xx Base - Rootz', 'url': 'https://example.test/f/ok'}]}]}
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['rejected'], 1)
        self.assertTrue(summary['deletion_uncertain'])
        state = self.root / 'discovery' / 'pegasus-test'
        self.assertTrue((state / 'runs.json').exists())
        quarantines = json.loads((state / 'quarantines.json').read_text())
        self.assertEqual(quarantines[-1]['reason'], 'link URL is malformed')
        self.assertIn('link_id', quarantines[-1])
        evidence = json.loads((state / 'pegasus-evidence.json').read_text())
        self.assertIn('pegasus:PPSA12345:EUR:base', evidence)
        multimap = json.loads((state / 'records.json').read_text())
        self.assertIn('pegasus:PPSA12345:EUR:base', multimap)
        # the valid link still produced a reviewable candidate
        self.assertGreater(summary['created'], 0)

    def test_pegasus_descriptive_parenthetical_blocks_deletion_inference(self):
        self._pegasus_source()
        document = {'name': 'DLPSGame', 'version': 1, 'packages': [
            {'titleId': 'PPSA12345', 'title': 'Mystery', 'category': 'game',
             'description': 'Region: USA',
             'downloadLinks': [{'name': 'USA Mystery (Base Game) - Provider',
                                'url': 'https://example.test/f/abc'}]}]}
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['created'], 0)
        self.assertEqual(summary['rejected'], 1)
        self.assertTrue(summary['deletion_uncertain'])

    def test_pegasus_evidence_keeps_changed_label_claims(self):
        self._pegasus_source()
        url = 'https://pegasus.example.test/catalogs/dlps.json'

        def doc(version):
            return {'name': 'DLPSGame', 'version': 1, 'packages': [
                {'titleId': 'PPSA12345', 'title': 'Evolving', 'category': 'game',
                 'description': 'Region: USA',
                 'downloadLinks': [{'name': f'USA 12.xx Update {version} - First',
                                    'url': 'https://example.test/f/abc'}]}]}

        first = self.run_discovery(self._pegasus_transport(doc('01.003')),
                                   source_id='pegasus-test')
        self.assertEqual(first['status'], 'complete')
        second = self.run_discovery(self._pegasus_transport(doc('01.004')),
                                     source_id='pegasus-test')
        self.assertEqual(second['status'], 'complete')
        evidence = json.loads((self.root / 'discovery' / 'pegasus-test'
                               / 'pegasus-evidence.json').read_text())
        claims = evidence['pegasus:PPSA12345:USA:update'][
            pegasus_identity('PPSA12345', 'https://example.test/f/abc')]
        labels = [c['label'] for c in claims]
        self.assertEqual(labels, ['USA 12.xx Update 01.003 - First',
                                  'USA 12.xx Update 01.004 - First'])
        self.assertNotEqual(claims[0]['first_run'], claims[1]['first_run'])
        # an unchanged refresh adds no third claim, only last-seen moves
        third = self.run_discovery(self._pegasus_transport(doc('01.004')),
                                    source_id='pegasus-test')
        self.assertEqual(third['status'], 'complete')
        evidence = json.loads((self.root / 'discovery' / 'pegasus-test'
                               / 'pegasus-evidence.json').read_text())
        claims = evidence['pegasus:PPSA12345:USA:update'][
            pegasus_identity('PPSA12345', 'https://example.test/f/abc')]
        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[1]['last_run'], third['run_id'])

    def test_pegasus_quarantine_carries_link_identity_for_classification(self):
        self._pegasus_source()
        document = {'name': 'DLPSGame', 'version': 1, 'packages': [
            {'titleId': 'PPSA12345', 'title': 'Held', 'category': 'game',
             'description': 'Region: USA',
             'downloadLinks': [{'name': 'USA 10.xx BackPort 4.xx - Mediafire',
                                'url': 'https://example.test/f/bp'}]}]}
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['rejected'], 1)
        quarantines = json.loads((self.root / 'discovery' / 'pegasus-test'
                                  / 'quarantines.json').read_text())
        self.assertEqual(quarantines[-1]['link_id'],
                         pegasus_identity('PPSA12345', 'https://example.test/f/bp'))

    def test_pegasus_evidence_bounds_count_nested_links(self):
        evidence = {'pegasus:PPSA12345:USA:base': [
            {'link_id': f'sha256:{i:064x}', 'label': f'L{i}',
             'url': f'https://example.test/{i}'} for i in range(5001)]}
        discovery._save_evidence(self.root, 'pegasus-test', evidence, 'run-1', 'sha256:aaa')
        stored = json.loads((self.root / 'discovery' / 'pegasus-test'
                             / 'pegasus-evidence.json').read_text())
        total = sum(len(group) for group in stored.values())
        self.assertEqual(total, discovery.MAX_EVIDENCE_LINKS)
        # repeated changed-body refreshes of an unchanged claim stay bounded
        one = {'pegasus:PPSA12345:USA:base': [
            {'link_id': 'sha256:beef', 'label': 'Same', 'url': 'https://example.test/x'}]}
        for n in range(12):
            discovery._save_evidence(self.root, 'pegasus-test', one, f'run-{n}',
                                     f'sha256:{n:064x}')
        stored = json.loads((self.root / 'discovery' / 'pegasus-test'
                             / 'pegasus-evidence.json').read_text())
        claim = stored['pegasus:PPSA12345:USA:base']['sha256:beef'][0]
        self.assertLessEqual(len(claim['retrievals']), discovery.MAX_RETRIEVALS_PER_CLAIM)
        self.assertEqual(claim['last_run'], 'run-11')

    def test_trim_evidence_matches_naive_eviction(self):
        # The single-pass trim must retain exactly what the original
        # rescan-per-eviction algorithm retained, under both caps
        # (distinct freshness, so tie-breaking cannot diverge).
        def naive(stored, max_links, max_bytes):
            def evict_oldest():
                victim = None
                for rid, group in stored.items():
                    for link_id, claims in group.items():
                        fresh = discovery._link_freshness(claims)
                        if victim is None or fresh < victim[0]:
                            victim = (fresh, rid, link_id)
                if victim is None:
                    return False
                _fresh, rid, link_id = victim
                del stored[rid][link_id]
                if not stored[rid]:
                    del stored[rid]
                return True

            total = sum(len(group) for group in stored.values())
            while total > max_links and evict_oldest():
                total -= 1
            # The reference sizes with the writer's real persisted
            # bytes (indented, ensure_ascii=False, UTF-8 + newline),
            # not a compact dumps - the pre-fix algorithm used the
            # compact size and could persist files above the cap, so
            # byte-dominated retained sets legitimately differ from
            # that buggy behavior; link-count behavior is unchanged.
            while discovery._evidence_size(stored) > max_bytes and evict_oldest():
                pass
            return stored

        stored = {}
        for i in range(60):
            rid = f'record-{i % 7}'
            # Deterministic shuffle of distinct freshness values.
            fresh = f'2026-12-14T00:{(i * 37) % 60:02d}:00+00:00'
            stored.setdefault(rid, {})[f'sha256:{i:064x}'] = [
                {'label': f'L{i}', 'url': f'https://example.test/{i}',
                 'last_at': fresh}]
        for max_links, max_bytes in ((25, 10 ** 9), (10 ** 9, 3000), (25, 3000)):
            with self.subTest(max_links=max_links, max_bytes=max_bytes):
                expected = naive(copy.deepcopy(stored), max_links, max_bytes)
                with mock.patch.object(
                        discovery, 'MAX_EVIDENCE_LINKS', max_links), \
                        mock.patch.object(
                            discovery, 'MAX_EVIDENCE_BYTES', max_bytes):
                    actual = discovery._trim_evidence(copy.deepcopy(stored))
                self.assertEqual(actual, expected)

    def test_trim_evidence_ties_keep_encounter_order(self):
        # Equal freshness: the rescan algorithm evicted the FIRST
        # encountered link, so retention must keep the later ones in
        # insertion order - NOT the lexicographically largest IDs.
        stored = {'record-1': {
            link_id: [{'label': 'L', 'url': 'https://example.test/x',
                       'last_at': '2026-12-14T00:00:00+00:00'}]
            for link_id in ('sha256:dddd', 'sha256:bbbb',
                            'sha256:aaaa', 'sha256:cccc')}}
        with mock.patch.object(discovery, 'MAX_EVIDENCE_LINKS', 2):
            trimmed = discovery._trim_evidence(stored)
        self.assertEqual(sorted(trimmed['record-1']),
                         ['sha256:aaaa', 'sha256:cccc'])

    def test_trim_evidence_scales_to_live_document_size(self):
        # Issue #14 regression: 29,125 links (the live DLPS document's
        # evidence set) took ~310 s with the quadratic trim. The
        # single-pass trim keeps the newest 5,000 in well under the
        # run budget; the bound here is generous for slow CI.
        stored = {}
        for i in reversed(range(29125)):
            rid = f'record-{i % 2237}'
            stored.setdefault(rid, {})[f'sha256:{i:064x}'] = [
                {'last_at': f'2026-12-14T00:00:00.{i:06d}+00:00'}]
        start = time.perf_counter()
        with mock.patch.object(discovery, '_link_freshness',
                               wraps=discovery._link_freshness) as freshness:
            trimmed = discovery._trim_evidence(stored)
        elapsed = time.perf_counter() - start
        # The complexity guarantee, asserted directly: freshness is
        # computed exactly once per link (the quadratic algorithm
        # needed ~sum over evictions of the remaining store).
        self.assertEqual(freshness.call_count, 29125)
        retained = {link_id for group in trimmed.values() for link_id in group}
        self.assertEqual(
            retained,
            {f'sha256:{i:064x}' for i in range(29125 - 5000, 29125)})
        self.assertLess(elapsed, 10.0)

    def test_evidence_byte_cap_enforced_on_persisted_bytes(self):
        # Byte-dominated trimming through the real writer: the file on
        # disk must fit the cap, for ASCII and multibyte labels alike.
        def entry(i, label):
            return {'link_id': f'sha256:{i:064x}', 'label': label,
                    'url': f'https://example.test/{i}'}

        for label in ('A' * 550, 'é🎮' * 200):
            with self.subTest(label=label[:2]):
                evidence = {f'record-{g}': [entry(g * 100 + i, label)
                                             for i in range(100)]
                            for g in range(30)}
                with mock.patch.object(discovery, 'MAX_EVIDENCE_BYTES', 200_000), \
                        mock.patch.object(discovery, 'MAX_EVIDENCE_LINKS', 10 ** 9):
                    discovery._save_evidence(self.root, 'pegasus-test', evidence,
                                             'run-bytes', 'sha256:aaa')
                path = (self.root / 'discovery' / 'pegasus-test'
                        / 'pegasus-evidence.json')
                self.assertLessEqual(path.stat().st_size, 200_000)
                reloaded = json.loads(path.read_text(encoding='utf-8'))
                self.assertLessEqual(discovery._evidence_size(reloaded), 200_000)
                self.assertGreater(sum(len(g) for g in reloaded.values()), 0)

    def test_evidence_oversized_newest_claim_still_fits_cap(self):
        evidence = {'record-1': [
            {'link_id': 'sha256:old', 'label': 'small',
             'url': 'https://example.test/old'},
            {'link_id': 'sha256:new', 'label': 'B' * 5000,
             'url': 'https://example.test/new'}]}
        with mock.patch.object(discovery, 'MAX_EVIDENCE_BYTES', 1000):
            discovery._save_evidence(self.root, 'pegasus-test', evidence,
                                     'run-big', 'sha256:bbb')
        path = (self.root / 'discovery' / 'pegasus-test' / 'pegasus-evidence.json')
        self.assertLessEqual(path.stat().st_size, 1000)

    def test_pegasus_schema_drift_is_refused(self):
        self._pegasus_source()
        document = {'name': 'DLPSGame', 'version': 2, 'packages': []}
        summary = self.run_discovery(self._pegasus_transport(document),
                                     source_id='pegasus-test')
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('schema drift', summary['error'])
        self.assertEqual(local.load_candidates(self.root)['candidates'], [])

    def test_malformed_gzip_is_a_controlled_incomplete(self):
        step = {'status': 200, 'headers': {'content-type': 'application/json',
                                           'content-encoding': 'gzip'},
                'body': b'\x1f\x8b not really a gzip stream at all'}
        transport = discovery.FixtureTransport({FEED: [step]})
        self.set_feed_budgets(**dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0))
        summary = self.run_discovery(transport)
        self.assertEqual(summary['status'], 'incomplete')
        self.assertIn('gzip', summary['error'])
