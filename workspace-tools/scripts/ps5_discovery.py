"""Phase 2A discovery and enrichment for the independent local catalog
(issue #7).

Bounded, policy-driven discovery over approved HTTPS origins feeding the
Phase 1 candidate inbox, plus an offline enrichment seam. Nothing here
approves, publishes, downloads artifacts, or follows game-file/provider
links: discovery produces reviewable candidates and run evidence only,
and a traversal that did not demonstrably complete (budget exhaustion,
cancellation, a failed page, a truncated listing) never produces
tombstones.

Per-source state lives under the local catalog root:
  discovery/<source-id>/checkpoint.json  durable resume point, advanced
                   only after a page's candidates/evidence persist
  discovery/<source-id>/cache/           conditional-request cache
                   (ETag/Last-Modified validators + exact body hashes)
  discovery/<source-id>/records.json     stable source-record-ID multimap
  discovery/<source-id>/runs.json        bounded run evidence (last 50)
  discovery/<source-id>/cancel.flag      cooperative cancellation request
  enrichment.json  field-level enrichment evidence awaiting review/apply

Transports are injectable: HttpTransport is the live one (never used by
the test suite against the network), FixtureTransport replays scripted
responses so the full runner - budgets, retries, redirects, caching,
checkpoints - is exercised offline.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import urlsplit, urlunsplit

import ps5_local_catalog as local
import ps5_pegasus as pegasus
from pragmata_transfer import TransferError, _atomic_json

DISCOVERY_ADAPTERS = ('feed-json', 'pegasus-json')

MAX_REDIRECTS = 5
MAX_RUNS_KEPT = 50
MAX_RECORD_IDS = 10000


class Cancelled(TransferError):
    """Cooperative cancellation: the run stops resumable, never complete."""


class Incomplete(TransferError):
    """The traversal stopped early (budget/failure); resumable, and never
    a basis for tombstones."""


# ------------------------------------------------------------------ URLs

def validate_target(url, policy):
    """Validate a discovery URL against the source policy origins.

    HTTPS only (loopback HTTP when the policy explicitly allows it for
    local test servers), no credentials, no fragment, host and path must
    fall inside one approved origin. Path and query are preserved exactly.
    """
    if not isinstance(url, str) or len(url) > local.POLICY_CAPS['max_url_length']:
        raise TransferError('discovery URL must be a bounded string')
    parts = urlsplit(url)
    if parts.username or parts.password:
        raise TransferError('discovery URL must not carry credentials')
    if parts.fragment:
        raise TransferError('discovery URL must not carry a fragment')
    host = (parts.hostname or '').lower()
    scheme = parts.scheme.lower()
    loopback = host in ('localhost', '127.0.0.1', '::1')
    if scheme != 'https' and not (scheme == 'http' and loopback and policy['allow_loopback_http']):
        raise TransferError(f'discovery URL must be HTTPS: {local.redact_url(url)}')
    path = parts.path or '/'
    # Dot segments (raw or %-encoded) could escape the approved path
    # prefix after a server normalizes them; the scope check runs on the
    # exact path, so ambiguous traversal spellings are refused outright
    # rather than rewritten (the query string is never touched).
    segments = path.split('/')
    if any(segment in ('.', '..') for segment in segments) or '%2e' in path.lower():
        raise TransferError(f'discovery URL path is ambiguous: {local.redact_url(url)}')
    for origin in policy['origins']:
        if origin['host'].lower() == host and path.startswith(origin.get('path_prefix', '/')):
            return urlunsplit((scheme, parts.netloc.lower(), path, parts.query, ''))
    raise TransferError(f'discovery URL is outside the approved origins: {local.redact_url(url)}')


# ------------------------------------------------------------- transports

class FixtureTransport:
    """Scripted offline transport. routes maps a URL to a list of steps;
    each step is {'status', 'headers', 'body' (bytes or chunk list),
    'gzip': bool} or {'error': 'message'} to raise a transport failure.
    Steps are consumed in order; the last one repeats."""

    def __init__(self, routes):
        self.routes = {url: list(steps) for url, steps in routes.items()}
        self.calls = []

    def fetch(self, url, headers):
        self.calls.append((url, dict(headers)))
        steps = self.routes.get(url)
        if not steps:
            raise OSError(f'fixture transport has no route for {url}')
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        if 'error' in step:
            raise OSError(step['error'])
        body = step.get('body', b'')
        chunks = body if isinstance(body, list) else [body]
        if step.get('gzip'):
            compressor = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
            wire = b''.join(compressor.compress(c) for c in chunks) + compressor.flush()
            chunks = [wire]
        response_headers = {str(k).lower(): str(v) for k, v in step.get('headers', {}).items()}
        if step.get('gzip'):
            response_headers.setdefault('content-encoding', 'gzip')
        return {'status': step.get('status', 200), 'headers': response_headers, 'chunks': iter(chunks)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpTransport:
    """Live transport: one raw request, no redirect following (the runner
    re-validates every hop), streamed body chunks. When a `remaining`
    callable is supplied (the runner passes its budget's remaining run
    allowance), every blocking operation's timeout is capped at that
    allowance instead of the fixed default."""

    def __init__(self, timeout=15, remaining=None):
        self.timeout = timeout
        self.remaining = remaining
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _effective_timeout(self):
        if self.remaining is None:
            return self.timeout
        return max(0.1, min(self.timeout, self.remaining()))

    def fetch(self, url, headers):
        request = urllib.request.Request(url, headers={'User-Agent': 'ps5-companion-discovery/1', **headers})
        try:
            response = self.opener.open(request, timeout=self._effective_timeout())
            status = response.status
        except urllib.error.HTTPError as exc:
            response, status = exc, exc.code
        response_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}

        def chunks():
            while True:
                if self.remaining is not None:
                    # Tighten the socket timeout to the remaining run
                    # allowance before each blocking read, best effort.
                    try:
                        response.fp.raw._sock.settimeout(self._effective_timeout())
                    except (AttributeError, OSError):
                        pass
                block = response.read(65536)
                if not block:
                    break
                yield block

        return {'status': status, 'headers': response_headers, 'chunks': chunks(),
                'close': response.close}


# ----------------------------------------------------------------- cache

def _state_dir(root, source_id):
    path = local._root(root) / 'discovery' / source_id
    if path.is_symlink():
        raise TransferError('linked discovery state directory refused')
    return path


def _cache_paths(root, source_id, url):
    key = hashlib.sha256(url.encode()).hexdigest()
    cache = _state_dir(root, source_id) / 'cache'
    return cache / f'{key}.json', cache / f'{key}.body'


def _load_cache(root, source_id, url, response_cap):
    """Load a cached page, bounded by the CURRENT policy's response cap:
    a page cached under looser limits is never read or parsed unbounded.
    Returns (meta, body), the string 'oversized', or None."""
    meta_path, body_path = _cache_paths(root, source_id, url)
    if not meta_path.exists() or not body_path.exists():
        return None
    try:
        meta = local._load_json(meta_path, 64 * 1024)
        with body_path.open('rb') as handle:
            body = handle.read(response_cap + 1)
    except (OSError, TransferError, ValueError):
        return None
    if len(body) > response_cap:
        return 'oversized'
    if hashlib.sha256(body).hexdigest() != meta.get('sha256'):
        return None
    return meta, body


def _save_cache(root, source_id, url, headers, body):
    meta_path, body_path = _cache_paths(root, source_id, url)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    stage = body_path.with_suffix('.tmp')
    stage.write_bytes(body)
    os.replace(stage, body_path)
    _atomic_json(meta_path, {'url': url, 'etag': headers.get('etag'),
                             'last_modified': headers.get('last-modified'),
                             'sha256': hashlib.sha256(body).hexdigest(),
                             'stored_at': local.now()})


# --------------------------------------------------------- run bookkeeping

def _load_json_state(path, default):
    if not path.exists():
        return default
    return local._load_json(path, 64 * 1024 * 1024, default)


MAX_QUARANTINES_KEPT = 200


def _append_quarantines(root, source_id, run_id, quarantines):
    """Persist per-item quarantine reasons (bounded, most recent kept)
    with their stable link identities - never raw credential-bearing
    URLs beyond the source's own stored evidence."""
    path = _state_dir(root, source_id) / 'quarantines.json'
    entries = _load_json_state(path, [])
    for item in quarantines:
        entries.append({'run_id': run_id, 'at': local.now(), **item})
    _atomic_json(path, entries[-MAX_QUARANTINES_KEPT:])


MAX_EVIDENCE_LINKS = 5000
MAX_CLAIMS_PER_LINK = 10
MAX_RETRIEVALS_PER_CLAIM = 8
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024


def _link_freshness(claims):
    return max((c.get('last_at', '') for c in claims), default='')


def _evidence_size(payload):
    """Byte length of `payload` as _atomic_json will actually persist
    it: indented JSON, ensure_ascii=False, UTF-8, a trailing newline,
    and text-mode newline translation on platforms whose linesep is
    not '\\n'. The byte cap is enforced against THIS size - a compact
    dumps() would undercount by the indentation and escaping delta
    and could persist a file above the cap."""
    text = json.dumps(payload, indent=2, ensure_ascii=False) + '\n'
    size = len(text.encode('utf-8'))
    if os.linesep != '\n':
        size += text.count('\n') * (len(os.linesep.encode('utf-8')) - 1)
    return size


def _trim_evidence(stored):
    """Enforce the evidence bounds across ALL dimensions: total link
    identities (counted nested, not per record group), claims per
    link, retrievals per claim, and total serialized bytes. Retention
    is explicit and recency-based: the least-recently-observed links
    are evicted first (whole record groups only when every link in
    them is stale); eviction is the documented trade-off of a bounded
    review store, never a silent per-claim edit.

    Single pass: each link's freshness is computed once and the links
    are ranked by it, instead of rescanning every remaining link per
    eviction - that rescan was quadratic and cost ~310 s on a 29k-link
    document. Tie semantics are preserved EXACTLY from the rescan
    algorithm: among links of equal freshness, the one encountered
    first (record-group insertion order, then link insertion order)
    is evicted first, so the ranking key is (freshness, encounter
    index). The evicted set is a prefix of that ordering: the shortest
    prefix satisfying the link cap, then extended only as far as the
    byte cap requires (binary search, so the byte bound also evicts
    the minimum number of oldest links). Caps and the persisted shape
    are unchanged."""
    ordered = []
    for rid, group in stored.items():
        for link_id, claims in group.items():
            ordered.append((_link_freshness(claims), len(ordered), rid, link_id))
    ordered.sort()
    total_links = len(ordered)
    evict = max(0, total_links - MAX_EVIDENCE_LINKS)

    def retained_size(count):
        """Persisted byte size after evicting the `count` oldest links."""
        gone = {(rid, link_id) for _fresh, _idx, rid, link_id in ordered[:count]}
        retained = {
            rid: {link_id: claims for link_id, claims in group.items()
                  if (rid, link_id) not in gone}
            for rid, group in stored.items()}
        retained = {rid: group for rid, group in retained.items() if group}
        return _evidence_size(retained)

    if evict < total_links and retained_size(evict) > MAX_EVIDENCE_BYTES:
        # retained_size is non-increasing in the eviction count, and
        # evicting everything leaves '{}'; find the smallest count
        # that also satisfies the byte cap.
        lo, hi = evict, total_links
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if retained_size(mid) > MAX_EVIDENCE_BYTES:
                lo = mid
            else:
                hi = mid
        evict = hi

    for _fresh, _idx, rid, link_id in ordered[:evict]:
        del stored[rid][link_id]
        if not stored[rid]:
            del stored[rid]
    return stored


def _save_evidence(root, source_id, evidence, run_id, retrieval):
    """Persist the adapter's per-record link evidence as a bounded
    claim history: each stable link ID keeps every DISTINCT claim
    (label + URL) ever observed for it, with first/last run and
    retrieval references. An unchanged refresh only advances the
    existing claim's last-seen markers - it is not a new claim - while
    a changed label at the same URL is preserved alongside the old
    one, so contradictory or evolving origins stay reviewable."""
    path = _state_dir(root, source_id) / 'pegasus-evidence.json'
    stored = _load_json_state(path, {})
    for rid, entries in evidence.items():
        slot = stored.setdefault(rid, {})
        for entry in entries:
            claims = slot.setdefault(entry['link_id'], [])
            match = next((c for c in claims
                          if c['label'] == entry['label'] and c['url'] == entry['url']), None)
            if match is None:
                claims.append({'label': entry['label'], 'url': entry['url'],
                               'first_run': run_id, 'last_run': run_id,
                               'first_at': local.now(), 'last_at': local.now(),
                               'retrievals': [retrieval]})
                if len(claims) > MAX_CLAIMS_PER_LINK:
                    del claims[:-MAX_CLAIMS_PER_LINK]
            else:
                match['last_run'] = run_id
                match['last_at'] = local.now()
                if retrieval not in match['retrievals']:
                    match['retrievals'].append(retrieval)
                    del match['retrievals'][:-MAX_RETRIEVALS_PER_CLAIM]
    _atomic_json(path, _trim_evidence(stored))


def _append_run(root, source_id, record):
    path = _state_dir(root, source_id) / 'runs.json'
    runs = _load_json_state(path, [])
    runs.append(record)
    _atomic_json(path, runs[-MAX_RUNS_KEPT:])


def _update_multimap(root, source_id, records, source, run_id):
    path = _state_dir(root, source_id) / 'records.json'
    multimap = _load_json_state(path, {})
    for record in records:
        raw_id = record.get('id')
        if isinstance(raw_id, str) and raw_id and len(raw_id) <= 200:
            key = raw_id
        else:
            canonical = json.dumps(record, ensure_ascii=True, sort_keys=True)
            key = 'sha256:' + hashlib.sha256(canonical.encode()).hexdigest()
        slot = multimap.setdefault(key, {'identities': [], 'content_hashes': [], 'last_run': run_id})
        canonical = json.dumps(record, ensure_ascii=True, sort_keys=True)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        if digest not in slot['content_hashes']:
            slot['content_hashes'].append(digest)
        try:
            identity, _fields, _contributions = local.normalize_record(
                record, source, 'sha256:' + digest, local.now())
            ikey = local.identity_key(identity)
            if ikey not in slot['identities']:
                slot['identities'].append(ikey)
        except (TransferError, ValueError, TypeError):
            pass
        slot['last_run'] = run_id
    while len(multimap) > MAX_RECORD_IDS:
        multimap.pop(next(iter(multimap)))
    _atomic_json(path, multimap)


# ----------------------------------------------------------------- runner

class _Budget:
    def __init__(self, budgets, clock, sleeper):
        self.limits = budgets
        self.clock = clock
        self.sleeper = sleeper
        self.started = clock()
        self.requests = 0
        self.total_bytes = 0
        self.last_request_at = {}

    def check_deadline(self):
        if self.clock() - self.started > self.limits['max_seconds']:
            raise Incomplete(f"time budget exhausted ({self.limits['max_seconds']}s)")

    def before_request(self, host, sleeper):
        if self.requests >= self.limits['max_requests']:
            raise Incomplete(f"request budget exhausted ({self.limits['max_requests']})")
        self.check_deadline()
        interval = self.limits['min_interval_seconds']
        last = self.last_request_at.get(host)
        if last is not None:
            wait = interval - (self.clock() - last)
            if wait > 0:
                self.sleeper(wait)
        self.check_deadline()
        self.last_request_at[host] = self.clock()
        self.requests += 1

    def add_bytes(self, count):
        self.total_bytes += count
        if self.total_bytes > self.limits['max_total_bytes']:
            raise Incomplete(f"total byte budget exhausted ({self.limits['max_total_bytes']})")


def _read_body(response, budget, response_cap, cancel):
    """Read a response body with bounded decompression: output is
    produced in slices no larger than the remaining response cap (plus a
    one-byte sentinel that proves overflow), accounted incrementally
    against the run total, and the run deadline and cancellation are
    checked per chunk. A gzip stream that does not terminate cleanly
    (truncated trailer) is refused, never treated as a complete page."""
    encoding = response['headers'].get('content-encoding', '').lower().strip()
    if encoding in ('', 'identity'):
        decompressor = None
    elif encoding == 'gzip':
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    else:
        raise Incomplete(f'unsupported content-encoding {encoding!r}')
    out = bytearray()

    def room():
        # Bounded by BOTH the per-response room and the run's remaining
        # total allowance, plus a one-byte sentinel that proves overflow
        # instead of allocating past either budget.
        return max(0, min(response_cap - len(out),
                          budget.limits['max_total_bytes'] - budget.total_bytes)) + 1

    def accept(data):
        if not data:
            return
        out.extend(data)
        if len(out) > response_cap:
            raise Incomplete(f'response exceeds the per-response byte cap ({response_cap})')
        budget.add_bytes(len(data))

    try:
        for chunk in response['chunks']:
            cancel()
            budget.check_deadline()
            if decompressor is None:
                offset = 0
                while offset < len(chunk):
                    piece = chunk[offset:offset + room()]
                    offset += len(piece)
                    accept(piece)
            else:
                pending = chunk
                while pending:
                    produced = decompressor.decompress(pending, room())
                    accept(produced)
                    pending = decompressor.unconsumed_tail
                    if not produced and not pending:
                        break
        if decompressor is not None:
            accept(decompressor.flush(room()))
            if not decompressor.eof:
                raise Incomplete('truncated gzip stream')
    except zlib.error as exc:
        raise Incomplete(f'malformed gzip stream: {exc}') from exc
    budget.check_deadline()
    return bytes(out)


def _fetch_page(url, policy, budget, transport, cache, cancel, sleeper):
    """Fetch one listing page with rate limits, retries, redirect
    re-validation and conditional-request support. Returns
    (status, headers, body_bytes); on a 304 the cached body is returned.
    Streamed body reads live inside the same retry/recovery boundary as
    the request itself: a reset or truncated read is a resumable
    Incomplete, never an exception escaping the run."""
    budgets = policy['budgets']
    # The initial URL is validated like every hop: a resumed checkpoint
    # URL is not trusted just because an earlier policy allowed it.
    current = validate_target(url, policy)
    for _hop in range(MAX_REDIRECTS + 1):
        cancel()
        host = (urlsplit(current).hostname or '').lower()
        headers = {}
        cached = cache.get(current)
        if cached:
            meta, _body = cached
            if meta.get('etag'):
                headers['If-None-Match'] = meta['etag']
            if meta.get('last_modified'):
                headers['If-Modified-Since'] = meta['last_modified']
        attempt = 0
        while True:
            budget.before_request(host, sleeper)
            try:
                response = transport.fetch(current, headers)
            except (OSError, http.client.HTTPException) as exc:
                if attempt < budgets['max_retries']:
                    attempt += 1
                    sleeper(min(2 ** attempt, 8))
                    continue
                raise Incomplete(f'fetch failed for {local.redact_url(current)}: {exc}') from exc
            status = response['status']
            if status >= 500 and attempt < budgets['max_retries']:
                attempt += 1
                sleeper(min(2 ** attempt, 8))
                continue
            if status in (301, 302, 303, 307, 308):
                location = response['headers'].get('location')
                if not location:
                    raise Incomplete(f'redirect without a Location from {local.redact_url(current)}')
                from urllib.parse import urljoin
                current = validate_target(urljoin(current, location), policy)
                break
            if status == 304:
                if not cached:
                    raise Incomplete(f'304 for {local.redact_url(current)} without a cached body')
                return 304, cached[0], cached[1]
            if status != 200:
                raise Incomplete(f'HTTP {status} for {local.redact_url(current)}')
            try:
                body = _read_body(response, budget, budgets['max_response_bytes'], cancel)
            except (OSError, http.client.HTTPException) as exc:
                if attempt < budgets['max_retries']:
                    attempt += 1
                    sleeper(min(2 ** attempt, 8))
                    continue
                raise Incomplete(f'body read failed for {local.redact_url(current)}: {exc}') from exc
            finally:
                close = response.get('close')
                if close:
                    close()
            return 200, response['headers'], body
    raise Incomplete('redirect limit exceeded')


def discover(root, source_id, *, transport=None, dry_run=False, resume=False,
             clock=time.monotonic, sleeper=time.sleep, cancel_check=None):
    """Run one bounded discovery traversal for a source.

    Returns a per-source summary. Precondition failures (unknown/disabled
    source, discovery not enabled) raise; traversal failures are reported
    in the summary with a resumable checkpoint and never touch published
    data or produce tombstones."""
    root = local._root(root)
    registry = local.load_registry(root)
    source = local._source(registry, source_id)
    if not source['enabled']:
        raise TransferError(f'source {source_id} is disabled in the registry')
    if source['adapter'] not in DISCOVERY_ADAPTERS:
        raise TransferError(f'source {source_id}: adapter {source["adapter"]!r} is not a discovery adapter')
    policy = local.discovery_policy(source)
    if policy is None or not policy['enabled']:
        raise TransferError(f'source {source_id}: discovery is not enabled in its policy')
    state = _state_dir(root, source_id)
    state.mkdir(parents=True, exist_ok=True)
    cancel_flag = state / 'cancel.flag'
    cancel_flag.unlink(missing_ok=True)  # a fresh run supersedes an old request

    def cancel():
        if (cancel_check and cancel_check()) or cancel_flag.exists():
            raise Cancelled('discovery cancelled')

    checkpoint_path = state / 'checkpoint.json'
    checkpoint = _load_json_state(checkpoint_path, None) if resume else None
    run_id = 'run-' + hashlib.sha256(f'{source_id}:{local.now()}:{os.getpid()}'.encode()).hexdigest()[:16]
    policy_hash = hashlib.sha256(json.dumps(policy, sort_keys=True, default=str).encode()).hexdigest()
    carried_rejected = 0
    if checkpoint and checkpoint.get('next_url'):
        # A checkpoint is only as trustworthy as the CURRENT policy: the
        # resumed URL must still fall inside the approved origins, or the
        # resume is refused before any transport call happens.
        url = validate_target(checkpoint['next_url'], policy)
        accumulated = checkpoint.get('records', [])
        pages_done = checkpoint.get('pages_done', 0)
        resumed_from = checkpoint.get('run_id')
        carried_rejected = checkpoint.get('rejected', 0)
    else:
        url = validate_target(policy['start_url'], policy)
        accumulated, pages_done, resumed_from = [], 0, None
    budget = _Budget(policy['budgets'], clock, sleeper)
    if transport is None:
        # The live transport's blocking timeouts are capped by the run's
        # remaining time allowance, not a fixed constant.
        transport = HttpTransport(
            remaining=lambda: policy['budgets']['max_seconds'] - (clock() - budget.started))
    totals = {'created': 0, 'unchanged': 0, 'rejected': carried_rejected, 'observations': 0, 'tombstones': 0}
    cache = {}
    status, error = 'complete', None
    try:
        while url is not None:
            cancel()
            if pages_done >= policy['budgets']['max_pages']:
                raise Incomplete(f"page budget exhausted ({policy['budgets']['max_pages']})")
            cached = _load_cache(root, source_id, url, policy['budgets']['max_response_bytes'])
            if cached == 'oversized':
                raise Incomplete('cached page exceeds the current response budget; refusing to parse it')
            if cached:
                cache[url] = cached
            code, headers, body = _fetch_page(url, policy, budget, transport, cache, cancel, sleeper)
            if code == 304:
                # Reused bytes are processed bytes: they count against the
                # run total even though no network bytes were spent, so a
                # chain of cached pages cannot bypass the budget.
                budget.add_bytes(len(body))
            if code == 200 and not dry_run:
                _save_cache(root, source_id, url, headers, body)
            media = headers.get('content-type', '').split(';')[0].strip().lower() if code == 200 else 'application/json'
            if code == 200 and media not in policy['media_types']:
                raise Incomplete(f'unsupported media type {media!r} at {local.redact_url(url)}')
            try:
                document = json.loads(body.decode('utf-8-sig'))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise Incomplete(f'listing page is not valid JSON at {local.redact_url(url)}') from exc
            page_quarantined = 0
            if source['adapter'] == 'pegasus-json':
                # The Pegasus document is a single bounded page; the
                # adapter converts packages to listing records and
                # reports what it had to quarantine (which the caller
                # treats as deletion-uncertainty, like any rejection).
                # Quarantine reasons and per-link evidence persist to
                # the source state so review can explain every item.
                try:
                    records, quarantines, evidence = pegasus.parse_document(document)
                except pegasus.SchemaError as exc:
                    raise Incomplete(f'pegasus document refused: {exc}') from exc
                except (ValueError, TypeError) as exc:
                    raise Incomplete(f'pegasus document could not be parsed: {exc}') from exc
                page_quarantined = len(quarantines)
                if quarantines and not dry_run:
                    _append_quarantines(root, source_id, run_id, quarantines)
                if evidence and not dry_run:
                    _save_evidence(root, source_id, evidence, run_id,
                                   'sha256:' + hashlib.sha256(body).hexdigest())
                next_url = None
            else:
                if not isinstance(document, dict) or not isinstance(document.get('records'), list):
                    raise Incomplete(f'listing page has no records list at {local.redact_url(url)}')
                records = document['records']
                next_url = document.get('next')
            if next_url is not None:
                next_url = validate_target(next_url, policy)
            totals['rejected'] += page_quarantined
            if dry_run:
                for record in records:
                    try:
                        local.normalize_record(record, source, 'sha256:dry-run', local.now())
                        totals['unchanged'] += 1
                    except (TransferError, ValueError, TypeError):
                        totals['rejected'] += 1
            else:
                if records:
                    with local.LocalLock(root):
                        result = local.import_document(
                            root, {'schema_version': local.SCHEMA_VERSION, 'source_id': source_id,
                                   'records': records}, body, source_id=source_id)
                    totals['created'] += len(result['created'])
                    totals['unchanged'] += result['unchanged']
                    totals['rejected'] += len(result['rejected'])
                    totals['observations'] += result['observations']
                    _update_multimap(root, source_id, records, source, run_id)
                accumulated.extend(records)
                pages_done += 1
                # The checkpoint advances only now: this page's candidates
                # and evidence are persisted, so a crash resumes after it.
                # The quarantine count and policy hash travel with it, so
                # deletion uncertainty and policy drift survive a resume.
                _atomic_json(checkpoint_path, {'run_id': run_id, 'next_url': next_url,
                                               'pages_done': pages_done, 'records': accumulated,
                                               'rejected': totals['rejected'],
                                               'policy_hash': policy_hash,
                                               'status': 'running', 'updated_at': local.now()})
            if dry_run:
                pages_done += 1
            url = next_url
        if not dry_run and url is None:
            budget.check_deadline()
            if totals['rejected']:
                # A quarantined record was PRESENT but invalid: its
                # absence from the valid set proves nothing about
                # deletion, so removal inference is off for this run.
                error = (f"deletion completeness uncertain: {totals['rejected']} record(s) "
                         'were quarantined during this traversal; tombstones skipped')
            elif policy['deletion'] == 'tombstone-on-complete' and accumulated:
                with local.LocalLock(root):
                    final_raw = json.dumps({'records': accumulated}, ensure_ascii=True,
                                           sort_keys=True).encode()
                    final = local.import_document(
                        root, {'schema_version': local.SCHEMA_VERSION, 'source_id': source_id,
                               'records': accumulated, 'complete': True}, final_raw,
                        source_id=source_id)
                totals['tombstones'] += len(final['tombstones'])
            elif policy['deletion'] == 'tombstone-on-complete':
                error = 'traversal completed with no records; tombstones skipped'
            checkpoint_path.unlink(missing_ok=True)
    except Cancelled as exc:
        status, error = 'cancelled', str(exc)
    except Incomplete as exc:
        status, error = 'incomplete', str(exc)
    except TransferError as exc:
        status, error = 'failed', str(exc)
    summary = {'source_id': source_id, 'run_id': run_id, 'status': status, 'dry_run': dry_run,
               'resumed_from': resumed_from, 'pages': pages_done, 'requests': budget.requests,
               'bytes': budget.total_bytes, **totals,
               'deletion_uncertain': bool(totals['rejected']) and status == 'complete',
               'error': error, 'finished_at': local.now()}
    if not dry_run:
        _append_run(root, source_id, summary)
        if status != 'complete' and checkpoint_path.exists():
            saved = _load_json_state(checkpoint_path, {})
            saved['status'] = status
            _atomic_json(checkpoint_path, saved)
    # Stored evidence keeps exact values; the returned (printed) summary
    # goes through the shared redaction like every other public report.
    return _redact_deep(summary)


_EMBEDDED_URL = re.compile(r'https?://[^\s\'"<>\)\]]+')


def _redact_deep(value):
    """Full output redaction for discovery status/summaries: the shared
    Phase 1 rules (secret-valued keys anywhere in the structure, signed
    query parameters on URL strings) plus signed URLs embedded inside
    prose such as transport error text. Internal state files keep exact
    values (they are identity); only public output is redacted."""
    value = local.redact(value)
    if isinstance(value, str):
        return _EMBEDDED_URL.sub(lambda match: local.redact_url(match.group(0)), value)
    if isinstance(value, list):
        return [_redact_deep(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_deep(item) for key, item in value.items()}
    return value


def discover_status(root, source_id=None):
    root = local._root(root)
    registry = local.load_registry(root)
    ids = [source_id] if source_id else [s['id'] for s in registry['sources'] if s.get('discovery')]
    report = {}
    for sid in ids:
        state = _state_dir(root, sid)
        report[sid] = {'checkpoint': _load_json_state(state / 'checkpoint.json', None),
                       'runs': _load_json_state(state / 'runs.json', [])[-5:],
                       'quarantines': _load_json_state(state / 'quarantines.json', [])[-10:],
                       'cancel_requested': (state / 'cancel.flag').exists()}
    return _redact_deep(report)


def request_cancel(root, source_id):
    state = _state_dir(root, source_id)
    state.mkdir(parents=True, exist_ok=True)
    (state / 'cancel.flag').write_text(local.now())
    return {'source_id': source_id, 'cancel_requested': True}


def clear_cancel(root, source_id):
    (_state_dir(root, source_id) / 'cancel.flag').unlink(missing_ok=True)


# -------------------------------------------------------------- enrichment

def load_enrichment(root):
    path = local._root(root) / 'enrichment.json'
    if not path.exists():
        return {'schema_version': local.SCHEMA_VERSION, 'evidence': []}
    return local._load_json(path, 16 * 1024 * 1024)


def save_enrichment(root, document):
    _atomic_json(local._root(root) / 'enrichment.json', document)


def _normalized_name(value):
    return ' '.join(str(value).casefold().split())


def enrich(root, document, source_id=None):
    """Record field-level enrichment evidence from an offline document.

    Resolution rules are deliberately conservative: an entry carrying a
    title ID resolves to a published identity only when it matches
    exactly one (region/kind narrow it when present). A name-only entry
    is recorded as a name-match hint and is NEVER equated with a title
    ID, even when exactly one published title bears that name - a human
    or a later ID-bearing record must make that link. Nothing here
    changes the catalog; enrich_apply turns resolved, differing evidence
    into ordinary review candidates."""
    root = local._root(root)
    if not isinstance(document, dict) or document.get('schema_version') != local.SCHEMA_VERSION:
        raise TransferError('unsupported enrichment schema_version')
    sid = source_id or document.get('source_id')
    registry = local.load_registry(root)
    source = local._source(registry, sid)
    if not source['enabled']:
        raise TransferError(f'source {sid} is disabled in the registry')
    if source['adapter'] != 'enrichment-json':
        raise TransferError(f'source {sid}: adapter {source["adapter"]!r} is not an enrichment adapter')
    records = document.get('records')
    if not isinstance(records, list) or not records or len(records) > 1000:
        raise TransferError('enrichment records must be a non-empty list of at most 1000')
    published = local.load_published(root)
    entries = published['entries'] if published else []
    store = load_enrichment(root)
    created, counts = [], {'resolved': 0, 'name_match': 0, 'ambiguous': 0, 'unmatched': 0}
    for record in records:
        if not isinstance(record, dict):
            raise TransferError('enrichment record must be an object')
        local._reject_secrets(record, 'enrichment record')
        fields = record.get('fields')
        if not isinstance(fields, dict) or not fields:
            raise TransferError('enrichment record must carry a non-empty fields object')
        for field, value in fields.items():
            if field not in local.OVERRIDE_FIELDS:
                raise TransferError(f'enrichment field {field!r} is not enrichable')
            local._validate_metadata_value(field, value)
        title_id = record.get('title_id')
        name = record.get('name')
        identity, status = None, None
        if isinstance(title_id, str) and title_id:
            matches = [e for e in entries if e['identity']['title_id'] == title_id
                       and (not record.get('region') or e['identity']['region'] == record['region'])
                       and (not record.get('kind') or e['identity']['kind'] == record['kind'])]
            if len(matches) == 1:
                identity, status = matches[0]['identity'], 'resolved'
            elif len(matches) > 1:
                status = 'ambiguous'
            else:
                status = 'unmatched'
        elif isinstance(name, str) and name:
            status = 'name_match'
            matches = [e for e in entries if _normalized_name(e['fields'].get('title', '')) == _normalized_name(name)]
        else:
            raise TransferError('enrichment record must carry a title_id or a name')
        counts[{'resolved': 'resolved', 'name_match': 'name_match'}.get(status, status)] += 1
        entry = next((e for e in entries if identity and local.identity_key(e['identity']) == local.identity_key(identity)), None)
        for field, value in fields.items():
            # Compare against the underlying imported truth, never the
            # visible (possibly overridden) value: equality with a
            # display override is still a real underlying change.
            present, underlying = local._underlying_field(entry, field) if entry else (False, None)
            evidence = {'evidence_id': '', 'source_id': sid, 'identity': identity,
                        'name': name if isinstance(name, str) else None,
                        'title_id': title_id if isinstance(title_id, str) else None,
                        'field': field, 'value': value,
                        'current': underlying if present else None,
                        'status': 'pending' if status == 'resolved' else status,
                        'created_at': local.now(), 'applied_batch': None}
            evidence['evidence_id'] = 'ev-' + hashlib.sha256(json.dumps(
                {k: evidence[k] for k in ('source_id', 'identity', 'name', 'field', 'value')},
                ensure_ascii=True, sort_keys=True, default=str).encode()).hexdigest()[:20]
            if evidence['evidence_id'] not in {e['evidence_id'] for e in store['evidence']}:
                store['evidence'].append(evidence)
                created.append(evidence['evidence_id'])
    save_enrichment(root, store)
    return {'source_id': sid, 'created': created, **counts}


def enrich_apply(root):
    """Turn resolved, still-differing enrichment evidence into ordinary
    candidates in the Phase 1 inbox. Enrichment carries no artifact
    sources, so its candidates are fields-only updates (contributions
    untouched) with the enrichment source as provenance. Name-match,
    ambiguous and unmatched evidence never applies. Manual overrides are
    untouched: publish still applies them last."""
    root = local._root(root)
    published = local.load_published(root)
    if not published:
        return {'applied': [], 'candidates': []}
    current = {local.identity_key(e['identity']): e for e in published['entries']}
    store = load_enrichment(root)
    by_identity = {}
    for evidence in store['evidence']:
        if evidence['status'] != 'pending' or not evidence['identity']:
            continue
        entry = current.get(local.identity_key(evidence['identity']))
        if entry is None:
            evidence['status'] = 'unmatched'
            continue
        present, underlying = local._underlying_field(entry, evidence['field'])
        if present and underlying == evidence['value']:
            evidence['status'] = 'agree'
            continue
        by_identity.setdefault((evidence['source_id'], local.identity_key(evidence['identity'])), []).append(evidence)
    applied, created = [], []
    with local.LocalLock(root):
        candidates = local.load_candidates(root)
        pending_hashes = {local._candidate_content_hash(c) for c in candidates['candidates']
                          if c['status'] in ('pending', 'approved', 'deferred')}
        for (sid, _key), items in by_identity.items():
            identity = items[0]['identity']
            fields = {evidence['field']: evidence['value'] for evidence in items}
            batch_id = 'batch-' + hashlib.sha256(
                ('enrichment:' + ','.join(sorted(e['evidence_id'] for e in items))).encode()).hexdigest()[:16]
            candidate = {'candidate_id': '', 'batch_id': batch_id, 'source_id': sid,
                         'change': 'update', 'identity': identity, 'fields': fields,
                         'contributions': [], 'conflicts': [], 'status': 'pending',
                         'imported_at': local.now(),
                         'retrieval': 'enrichment:' + ','.join(sorted(e['evidence_id'] for e in items)),
                         'decision': None}
            digest = local._candidate_content_hash(candidate)
            if digest in pending_hashes:
                continue
            candidate['candidate_id'] = 'cand-' + digest[:20]
            pending_hashes.add(digest)
            candidates['candidates'].append(candidate)
            created.append(candidate['candidate_id'])
            for evidence in items:
                evidence['status'] = 'applied'
                evidence['applied_batch'] = batch_id
                applied.append(evidence['evidence_id'])
        local.save_candidates(root, candidates)
    save_enrichment(root, store)
    return {'applied': applied, 'candidates': created}
