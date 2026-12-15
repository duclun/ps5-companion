"""Phase 2A validation harness (issue #9).

Exercises the deployed Phase 2A code end to end in ISOLATED temporary
state - never the live catalog: fixture discovery (two pages), resume
after a failed page, candidate review, enrichment, a manual override,
an explicit temporary publication, snapshot integrity (a tampered file
must be refused), rollback, and the Rust CLI's search/sources against
the published snapshot.

Usage:
  python validate_phase2a.py --tools <workspace-tools dir> [--cli <ps5-companion[.exe]>]

--cli may name the release executable explicitly (ps5-companion.exe on
Windows); without it, target/release next to --tools and PATH are tried.
Every step reports PASS/FAIL/SKIP with its evidence; the exit code is 0
only when nothing FAILed. Environment-dependent skips are reported as
SKIP, never silently counted as passes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

RESULTS = []


def report(step, outcome, evidence=''):
    RESULTS.append((step, outcome))
    print(f'{outcome:4}  {step}' + (f' - {evidence}' if evidence else ''))


def artifact(**overrides):
    row = {'provider': 'Archive.org', 'url': 'https://example.test/game.zip', 'format': 'zip',
           'artifact_format': 'Game folder', 'filename': 'game.zip', 'version': '1.0',
           'advertised_size': 100, 'sha256': 'a' * 64}
    row.update(overrides)
    return row


def record(**overrides):
    row = {'title_id': 'PPSA00001', 'title': 'Validation Game', 'region': 'EUR',
           'sources': [artifact()]}
    row.update(overrides)
    return row


def page(records, next_url=None):
    return {'status': 200, 'headers': {'content-type': 'application/json'},
            'body': json.dumps({'records': records, 'next': next_url}).encode()}


FEED = 'https://feed.example.test/list'
FEED2 = 'https://feed.example.test/list?page=2'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tools', type=Path, required=True)
    parser.add_argument('--cli', type=Path)
    parser.add_argument('--tmp-root', type=Path,
                        help='parent directory for the isolated validation state; '
                             'use a SHORT path on Windows (long temp paths can break '
                             'socket/CLI invocations in sandboxed environments)')
    args = parser.parse_args()
    tools = args.tools.resolve()
    sys.path.insert(0, str(tools / 'scripts'))
    import ps5_local_catalog as local
    import ps5_discovery as discovery
    from pragmata_transfer import TransferError

    if args.tmp_root:
        args.tmp_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix='phase2a-validation-', dir=args.tmp_root))
    root = tmp / 'local-catalog'
    fast = dict(local.DISCOVERY_DEFAULTS, min_interval_seconds=0, max_retries=0)
    feed = {'id': 'feed-test', 'name': 'feed', 'enabled': True, 'adapter': 'feed-json',
            'adapter_version': 1, 'schema_version': 1, 'policy': dict(local.POLICY_DEFAULTS),
            'discovery': {'version': 1, 'enabled': True, 'start_url': FEED,
                          'origins': [{'host': 'feed.example.test', 'path_prefix': '/'}],
                          'media_types': ['application/json'], 'budgets': fast,
                          'deletion': 'tombstone-on-complete'}}
    enrich = {'id': 'enrich-test', 'name': 'enrich', 'enabled': True, 'adapter': 'enrichment-json',
              'adapter_version': 1, 'schema_version': 1, 'policy': dict(local.POLICY_DEFAULTS)}
    local.save_registry(root, {'schema_version': 1,
                               'sources': local.default_registry()['sources'] + [feed, enrich]})

    def run(transport, **kwargs):
        return discovery.discover(root, 'feed-test', transport=transport,
                                  clock=lambda: 1000.0, sleeper=lambda s: None, **kwargs)

    # 1. Discovery with a failed second page, then resume.
    transport = discovery.FixtureTransport({FEED: [page([record()], FEED2)],
                                            FEED2: [{'error': 'simulated outage'}]})
    first = run(transport)
    report('discovery stops incomplete on a failed page', 'PASS' if first['status'] == 'incomplete' else 'FAIL',
           f"status={first['status']}")
    transport.routes[FEED2] = [page([record(title_id='PPSA00002', title='Second Game',
                                            sources=[artifact(url='https://example.test/two.zip')])])]
    second = run(transport, resume=True)
    report('resume completes without duplicating page 1', 'PASS' if second['status'] == 'complete'
           and len([c for c in local.load_candidates(root)['candidates'] if c['status'] == 'pending']) == 2 else 'FAIL',
           f"status={second['status']}")

    # 2. Review + temporary publication in the isolated root.
    for candidate in local.load_candidates(root)['candidates']:
        if candidate['status'] == 'pending':
            local.decide(root, candidate['candidate_id'], 'approved')
    published = local.publish(root)
    report('temporary publication in isolated state', 'PASS' if published['entries'] == 2 else 'FAIL',
           f"entries={published['entries']}")
    snapshot = Path(published['directory'])

    # 3. Enrichment + manual override precedence.
    discovery.enrich(root, {'schema_version': 1, 'source_id': 'enrich-test',
                            'records': [{'title_id': 'PPSA00001', 'region': 'EUR',
                                         'fields': {'developer': 'Validation Dev'}}]})
    applied = discovery.enrich_apply(root)
    identity = {'platform': 'ps5', 'title_id': 'PPSA00001', 'region': 'EUR', 'kind': 'base'}
    local.set_override(root, identity, 'developer', 'Override Dev')
    for candidate in local.load_candidates(root)['candidates']:
        if candidate['status'] == 'pending':
            local.decide(root, candidate['candidate_id'], 'approved')
    published2 = local.publish(root)
    snapshot = Path(published2['directory'])
    entry = next(e for e in local.load_published(root)['entries'] if e['identity']['title_id'] == 'PPSA00001')
    report('enrichment candidate created and override wins at publish',
           'PASS' if len(applied['candidates']) == 1 and entry['fields'].get('developer') == 'Override Dev' else 'FAIL',
           f"developer={entry['fields'].get('developer')}")

    # 4. Integrity: tamper with the current snapshot, load must refuse.
    target = snapshot / 'catalog.js'
    original = target.read_bytes()
    target.write_bytes(original + b'\n// tampered')
    try:
        local.load_published(root)
        report('tampered snapshot refused at load', 'FAIL', 'load succeeded on tampered bytes')
    except TransferError:
        report('tampered snapshot refused at load', 'PASS')
    target.write_bytes(original)

    # 5. Rollback restores the pre-enrichment snapshot.
    local.rollback(root)
    rolled = local.load_published(root)
    entry = next(e for e in rolled['entries'] if e['identity']['title_id'] == 'PPSA00001')
    report('rollback restores previous snapshot', 'PASS' if 'developer' not in entry['fields'] else 'FAIL')

    # 6. Rust CLI search + sources against the published snapshot.
    cli = args.cli
    if cli is None:
        for candidate in (tools / 'target' / 'release' / 'ps5-companion.exe',
                          tools / 'target' / 'release' / 'ps5-companion',
                          shutil.which('ps5-companion')):
            if candidate and Path(candidate).exists():
                cli = Path(candidate)
                break
    if cli is None:
        report('rust CLI search/sources', 'SKIP', 'no ps5-companion executable found (pass --cli)')
    else:
        search = subprocess.run([str(cli), 'search', 'Validation', '--catalog-dir', str(snapshot)],
                                capture_output=True, text=True, timeout=60)
        sources = subprocess.run([str(cli), 'sources', 'PPSA00001', '--catalog-dir', str(snapshot)],
                                 capture_output=True, text=True, timeout=60)
        ok = search.returncode == 0 and 'Validation Game' in search.stdout and sources.returncode == 0
        report('rust CLI search/sources', 'PASS' if ok else 'FAIL',
               f'cli={cli.name} search_rc={search.returncode} sources_rc={sources.returncode}')

    failed = [step for step, outcome in RESULTS if outcome == 'FAIL']
    print(f"\nvalidation root kept for inspection: {tmp}")
    print(f'result: {len(RESULTS) - len(failed)} ok, {len(failed)} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
