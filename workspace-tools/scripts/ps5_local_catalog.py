"""Independent local catalog for PS5 Companion (issue #5, Phase 1).

Contract and CLI prototype: a configurable source registry, our own
canonical catalog model, fixture-based importers, a candidate inbox with
dry-run diffs, and immutable publication with rollback.

Phase 1 is deliberately offline. The only importers are local JSON files:
`manual-json` (hand submissions) and `listing-json` (the adapter seam later
phases plug live sources into). Nothing here crawls, probes links, or
downloads artifacts; discovery produces reviewable candidates, and only an
explicit publish of approved candidates changes the exported catalog.

State lives under one root (default cache/storefronts/independent):
  registry.json    source registry (stable IDs, enable/disable, policies)
  candidates.json  candidate inbox with approve/reject/defer decisions
  overrides.json   manual corrections; applied last at publish, never
                   overwritten by imports
  observations.json bounded re-observation evidence: one record per
                   identity/contribution/source, applied at publish so
                   first/last-seen stays fresh without duplicate artifacts
  snapshots/<key>/ immutable published snapshots in the exact layout the
                   Rust CLI consumes (catalog.js, releases/<TITLE>.json,
                   provenance.json) plus canonical.json, the full local
                   model those exports were derived from
  current.json / previous.json   hashed pointers, flipped atomically

Catalog metadata is untrusted: imports are JSON only (never executed),
every field is validated, and raw passwords are refused outright - a
listing may carry only a password *fingerprint* (sha256:<hex>) as the
password identity used for deduplication. Reports redact secret-looking
URL query parameters and never print password material.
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
import tempfile
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import ps5_catalog as catalog
from pragmata_transfer import TransferError, validate_url, _atomic_json

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = catalog.CACHE / 'independent'
SCHEMA_VERSION = 1
# Local candidate-inbox size contract (issue #20). candidates.json is a
# LOCAL state file the discovery writer itself grows; it is not a
# downloaded catalog response, so the transfer-oriented catalog.LIMIT
# does not apply to it. Reader and writer share this one bound: the
# writer refuses BEFORE replacing the file when the exact persisted
# bytes would exceed it, so the inbox can never again outgrow its own
# reader (observed failure: a 46,171,395-byte inbox vs the old 32 MiB
# read cap). All other limits (transport, import, snapshot, evidence)
# are unchanged.
CANDIDATES_LIMIT = 64 * 1024 * 1024
ADAPTERS = {'manual-json', 'listing-json', 'feed-json', 'enrichment-json', 'pegasus-json'}
KINDS = {'base', 'update', 'dlc', 'bundle'}
EVIDENCE_DIMENSIONS = ('listed', 'link_checked', 'downloaded', 'inspected', 'transferred', 'user_confirmed')
DATE_SHAPE = re.compile(r'\d{4}-\d{2}-\d{2}\Z')
SOURCE_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
REGION = re.compile(r'[A-Z0-9-]{1,8}\Z')
FINGERPRINT = re.compile(r'sha256:[0-9a-f]{64}\Z')
SHA256 = re.compile(r'[0-9a-fA-F]{64}\Z')
SECRET_KEYS = {'password', 'archivepassword', 'archive_password', 'passwd', 'secret'}
SECRET_PARAMS = re.compile(r'pass|pwd|secret|token|sig|signature|api[-_]?key|auth|session', re.IGNORECASE)
# Policy bounds are data in the registry, but hard caps keep a bad registry
# from widening the import surface beyond the codebase's existing limits.
POLICY_CAPS = {'max_records': 10000, 'max_bytes': catalog.LIMIT, 'max_sources_per_record': 32, 'max_url_length': 8192}
POLICY_DEFAULTS = {'max_records': 1000, 'max_bytes': 4 * 1024 * 1024, 'max_sources_per_record': 32, 'max_url_length': 8192}
METADATA_FIELDS = ('title', 'developer', 'publisher', 'release_date', 'description')
OVERRIDE_FIELDS = METADATA_FIELDS + ('genres',)
MAX_OBSERVATIONS = 10000
# Phase 2A discovery policies (issue #7): per-source, versioned, and
# bounded by hard caps so a registry edit cannot widen a crawl beyond the
# limits the issue sets. Defaults are the issue's defaults; a source may
# only be stricter without a documented cap change.
DISCOVERY_DEFAULTS = {'max_requests': 50, 'max_pages': 10, 'max_seconds': 120,
                      'max_response_bytes': 8 * 1024 * 1024, 'max_total_bytes': 32 * 1024 * 1024,
                      'min_interval_seconds': 1, 'max_retries': 2}
DISCOVERY_CAPS = {'max_requests': 200, 'max_pages': 50, 'max_seconds': 600,
                  'max_response_bytes': 32 * 1024 * 1024, 'max_total_bytes': 128 * 1024 * 1024,
                  'min_interval_seconds': 3600, 'max_retries': 5}
DISCOVERY_MEDIA_TYPES = {'application/json'}
DISCOVERY_DELETION_MODES = {'tombstone-on-complete', 'none'}
HOSTNAME = re.compile(r'(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$')
REQUIRED_SNAPSHOT_FILES = {'canonical.json', 'catalog.js', 'provenance.json'}


def now():
    return datetime.now(timezone.utc).isoformat()


def identity_key(identity):
    return '|'.join([identity['platform'], identity['title_id'], identity.get('region') or '', identity['kind']])


def _root(root):
    root = Path(root)
    if root.is_symlink() or root.is_junction():
        raise TransferError('linked local catalog root refused')
    return root


class LocalLock:
    """Exclusive lock for mutating operations, mirroring catalog refresh."""

    def __init__(self, root):
        self.path = Path(root) / '.local.lock'
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            raise TransferError('local catalog lock exists; inspect the owning operation before retrying') from exc
        return self

    def __exit__(self, *exc):
        os.close(self.fd)
        self.path.unlink(missing_ok=True)
        return False


def _load_json(path, limit, default=None):
    if not path.exists():
        if default is not None:
            return default
        raise TransferError(f'missing local catalog file: {path.name}')
    return catalog.bounded_json(path, limit)


def _text(value, field, limit=4096):
    return catalog.text(value, field, limit)


def _optional_text(value, field, limit=4096):
    if value is None:
        return None
    value = _text(value, field, limit)
    return value if value.strip() else None


# ---------------------------------------------------------------- registry

def default_registry():
    return {'schema_version': SCHEMA_VERSION, 'sources': [
        {'id': 'manual', 'name': 'Manual submissions', 'enabled': True,
         'adapter': 'manual-json', 'adapter_version': 1, 'schema_version': 1,
         'policy': dict(POLICY_DEFAULTS)},
        {'id': 'listing-fixture', 'name': 'Listing fixture import', 'enabled': True,
         'adapter': 'listing-json', 'adapter_version': 1, 'schema_version': 1,
         'policy': dict(POLICY_DEFAULTS)},
    ]}


def validate_registry(document):
    if not isinstance(document, dict) or document.get('schema_version') != SCHEMA_VERSION:
        raise TransferError('unsupported registry schema_version')
    sources = document.get('sources')
    if not isinstance(sources, list) or not sources or len(sources) > 64:
        raise TransferError('registry must list between 1 and 64 sources')
    seen = set()
    for source in sources:
        if not isinstance(source, dict):
            raise TransferError('registry source must be an object')
        sid = source.get('id')
        if not isinstance(sid, str) or not SOURCE_ID.fullmatch(sid):
            raise TransferError(f'invalid source id: {sid!r}')
        if sid in seen:
            raise TransferError(f'duplicate source id: {sid}')
        seen.add(sid)
        _text(source.get('name'), 'source display name', 200)
        if not isinstance(source.get('enabled'), bool):
            raise TransferError(f'source {sid}: enabled must be a boolean')
        if source.get('adapter') not in ADAPTERS:
            raise TransferError(f'source {sid}: unsupported adapter {source.get("adapter")!r}')
        for field in ('adapter_version', 'schema_version'):
            if type(source.get(field)) is not int or source[field] < 1:
                raise TransferError(f'source {sid}: {field} must be a positive integer')
        policy = source.get('policy', {})
        if not isinstance(policy, dict):
            raise TransferError(f'source {sid}: policy must be an object')
        for field, cap in POLICY_CAPS.items():
            value = policy.get(field, POLICY_DEFAULTS[field])
            if type(value) is not int or not 0 < value <= cap:
                raise TransferError(f'source {sid}: policy {field} must be an integer within 1..{cap}')
        if 'discovery' in source:
            validate_discovery(source)
    return document


def discovery_policy(source):
    """The effective Phase 2A discovery policy for a source, or None."""
    discovery = source.get('discovery')
    if not isinstance(discovery, dict):
        return None
    budgets = dict(DISCOVERY_DEFAULTS)
    budgets.update(discovery.get('budgets') or {})
    return {'version': discovery.get('version', 1),
            'enabled': discovery.get('enabled', False),
            'start_url': discovery.get('start_url'),
            'origins': discovery.get('origins') or [],
            'media_types': discovery.get('media_types') or ['application/json'],
            'budgets': budgets,
            'deletion': discovery.get('deletion', 'tombstone-on-complete'),
            'allow_loopback_http': discovery.get('allow_loopback_http', False)}


def validate_discovery(source):
    sid = source.get('id')
    discovery = source.get('discovery')
    if not isinstance(discovery, dict):
        raise TransferError(f'source {sid}: discovery must be an object')
    if discovery.get('version', 1) != 1:
        raise TransferError(f'source {sid}: unsupported discovery policy version')
    if not isinstance(discovery.get('enabled', False), bool):
        raise TransferError(f'source {sid}: discovery enabled must be a boolean')
    start_url = discovery.get('start_url')
    if not isinstance(start_url, str) or len(start_url) > POLICY_CAPS['max_url_length']:
        raise TransferError(f'source {sid}: discovery start_url must be a bounded string')
    origins = discovery.get('origins')
    if not isinstance(origins, list) or not origins or len(origins) > 16:
        raise TransferError(f'source {sid}: discovery origins must list 1..16 origins')
    for origin in origins:
        host = str(origin.get('host', '')) if isinstance(origin, dict) else ''
        if host != 'localhost' and not HOSTNAME.fullmatch(host):
            raise TransferError(f'source {sid}: discovery origin host is invalid')
        prefix = origin.get('path_prefix', '/')
        if not isinstance(prefix, str) or not prefix.startswith('/') or len(prefix) > 512:
            raise TransferError(f'source {sid}: discovery origin path_prefix must start with /')
    media = discovery.get('media_types', ['application/json'])
    if not isinstance(media, list) or not media or not set(media) <= DISCOVERY_MEDIA_TYPES:
        raise TransferError(f'source {sid}: unsupported discovery media types {media!r}')
    budgets = discovery.get('budgets', {})
    if not isinstance(budgets, dict):
        raise TransferError(f'source {sid}: discovery budgets must be an object')
    for field, cap in DISCOVERY_CAPS.items():
        value = budgets.get(field, DISCOVERY_DEFAULTS[field])
        if field in ('min_interval_seconds', 'max_retries'):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= cap:
                raise TransferError(f'source {sid}: discovery budget {field} must be within 0..{cap}')
        elif type(value) is not int or not 0 < value <= cap:
            raise TransferError(f'source {sid}: discovery budget {field} must be an integer within 1..{cap}')
    if discovery.get('deletion', 'tombstone-on-complete') not in DISCOVERY_DELETION_MODES:
        raise TransferError(f'source {sid}: unsupported discovery deletion mode')
    if not isinstance(discovery.get('allow_loopback_http', False), bool):
        raise TransferError(f'source {sid}: discovery allow_loopback_http must be a boolean')
    return discovery


def load_registry(root):
    root = _root(root)
    path = root / 'registry.json'
    if not path.exists():
        return default_registry()
    return validate_registry(_load_json(path, 1024 * 1024))


def save_registry(root, registry):
    validate_registry(registry)
    _atomic_json(_root(root) / 'registry.json', registry)


def set_source_enabled(root, source_id, enabled):
    with LocalLock(root):
        registry = load_registry(root)
        for source in registry['sources']:
            if source['id'] == source_id:
                source['enabled'] = enabled
                save_registry(root, registry)
                return source
        raise TransferError(f'unknown source id: {source_id}')


def _source(registry, source_id):
    for source in registry['sources']:
        if source['id'] == source_id:
            return source
    raise TransferError(f'unknown source id: {source_id}')


def _policy(source):
    policy = dict(POLICY_DEFAULTS)
    policy.update(source.get('policy') or {})
    return policy


# ------------------------------------------------------------- redaction

def redact_url(url):
    """Strip secret-looking query values for reports; the stored record
    keeps the exact URL because query parameters are part of its identity."""
    if not isinstance(url, str):
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = [(key, 'REDACTED' if SECRET_PARAMS.search(key) else value)
             for key, value in parse_qsl(parts.query, keep_blank_values=True)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


def redact(value):
    if isinstance(value, dict):
        return {key: ('REDACTED' if key.lower() in SECRET_KEYS else redact(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str) and value.startswith(('https://', 'http://')):
        return redact_url(value)
    return value


# ------------------------------------------------------- listing records

def _reject_secrets(value, where):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in SECRET_KEYS:
                raise TransferError(f'{where}: raw password/secret field {key!r} refused; supply password_fingerprint only')
            _reject_secrets(item, where)
    elif isinstance(value, list):
        for item in value:
            _reject_secrets(item, where)


def _valid_date(value):
    """Strict YYYY-MM-DD: strptime alone accepts unpadded months/days, so
    the shape is pinned first; importers and overrides share this rule."""
    if not isinstance(value, str) or not DATE_SHAPE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        return False
    return True


def _size(value, field):
    if value is None:
        return None
    if type(value) is not int or not 0 < value < 2**63:
        raise TransferError(f'invalid {field}')
    return value


def _part(value, field):
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise TransferError(f'invalid archive {field}')
    return value


SUPPLEMENTAL_CATEGORIES = {'dlc', 'patch', 'update'}


def _resolve_category(declared, kind):
    """Map the canonical kind onto the consumer-visible category and reject
    contradictions. Downstream selection (ps5_download.supplemental) treats
    categories dlc/patch/update as non-base-game, so a DLC or update record
    must never surface with a base-game category, whatever its filename or
    label says."""
    if kind == 'dlc':
        if declared not in (None, 'dlc'):
            raise TransferError(f'category {declared!r} contradicts a dlc record')
        return 'dlc'
    if kind == 'update':
        if declared not in (None, 'update', 'patch'):
            raise TransferError(f'category {declared!r} contradicts an update record')
        return declared or 'update'
    if declared in SUPPLEMENTAL_CATEGORIES:
        raise TransferError(f'category {declared!r} contradicts a {kind} record')
    return declared or ('bundle' if kind == 'bundle' else 'game')


def normalize_contribution(item, source_id, retrieval, observed_at, policy, kind='base'):
    if not isinstance(item, dict):
        raise TransferError('source entry must be an object')
    url = validate_url(_text(item.get('url'), 'source URL', policy['max_url_length']))
    browser = item.get('browser_url', item.get('browserUrl'))
    browser = validate_url(_text(browser, 'browser URL', policy['max_url_length'])) if browser is not None else None
    filename = _text(item.get('filename'), 'filename', 250)
    if any(c in filename for c in '/\\:') or filename in {'.', '..'}:
        raise TransferError('unsafe filename')
    fingerprint = item.get('password_fingerprint')
    if fingerprint is not None and (not isinstance(fingerprint, str) or not FINGERPRINT.fullmatch(fingerprint)):
        raise TransferError('password_fingerprint must be sha256:<64 hex>; raw passwords are never accepted')
    digest = item.get('sha256')
    if digest is not None:
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise TransferError('invalid SHA-256 digest')
        digest = digest.lower()
    contribution = {
        'provider': _text(item.get('provider'), 'provider', 100),
        'url': url, 'browser_url': browser,
        'format': _text(item.get('format'), 'format', 64),
        'artifact_format': _optional_text(item.get('artifact_format', item.get('artifactFormat')), 'artifact format', 64),
        'content_format': _optional_text(item.get('content_format', item.get('contentFormat')), 'content format', 64),
        'version': _optional_text(item.get('version'), 'version'),
        'filename': filename,
        'part': _part(item.get('part'), 'part'),
        'volume': _part(item.get('volume'), 'volume'),
        'password_fingerprint': fingerprint,
        'sha256': digest,
        'advertised_size': _size(item.get('advertised_size', item.get('advertisedSize')), 'advertised size'),
        'observed_size': _size(item.get('observed_size', item.get('observedSize')), 'observed size'),
        'required_firmware': _optional_text(item.get('required_firmware', item.get('requiredFirmware')), 'required firmware', 16),
        'max_firmware': _optional_text(item.get('max_firmware', item.get('maxFirmware')), 'maximum firmware', 16),
        'category': _resolve_category(_optional_text(item.get('category'), 'category', 32), kind),
        'evidence': {dimension: None for dimension in EVIDENCE_DIMENSIONS},
        'origins': [{'source_id': source_id, 'observed_at': observed_at, 'retrieval': retrieval}],
        'first_seen': observed_at, 'last_seen': observed_at,
    }
    contribution['evidence']['listed'] = {'at': observed_at, 'source_id': source_id, 'retrieval': retrieval}
    contribution['contribution_id'] = contribution_key(contribution)
    return contribution


def contribution_key(contribution):
    """Exact semantic identity: only contributions equal on every one of
    these fields may merge. Title names are never part of identity."""
    semantic = [contribution.get(field) for field in (
        'url', 'browser_url', 'format', 'artifact_format', 'content_format', 'version',
        'part', 'volume', 'password_fingerprint', 'sha256',
        'required_firmware', 'max_firmware', 'category')]
    return hashlib.sha256(json.dumps(semantic, ensure_ascii=True).encode()).hexdigest()


def normalize_record(record, source, retrieval, observed_at):
    """One listing record -> (identity, fields, contributions)."""
    if not isinstance(record, dict):
        raise TransferError('listing record must be an object')
    _reject_secrets(record, 'listing record')
    policy = _policy(source)
    title_id = _text(record.get('title_id', record.get('titleId')), 'title ID', 9)
    if not catalog.TITLE.fullmatch(title_id):
        raise TransferError('unsupported title identity')
    platform = 'ps5' if title_id.startswith('PPSA') else 'ps4'
    if record.get('platform', platform) != platform:
        raise TransferError('title/platform contradiction')
    region = record.get('region')
    if region is not None and (not isinstance(region, str) or not REGION.fullmatch(region)):
        raise TransferError('invalid region')
    kind = record.get('kind', 'base')
    if kind not in KINDS:
        raise TransferError(f'unsupported record kind: {kind!r}')
    identity = {'platform': platform, 'title_id': title_id, 'region': region, 'kind': kind}
    if kind != 'base':
        requires = record.get('requires')
        if not isinstance(requires, dict):
            raise TransferError(f'{kind} record must declare requires (its base title)')
        base_id = _text(requires.get('title_id', requires.get('titleId')), 'required title ID', 9)
        if not catalog.TITLE.fullmatch(base_id):
            raise TransferError('invalid required title identity')
        base_region = requires.get('region', region)
        if base_region is not None and (not isinstance(base_region, str) or not REGION.fullmatch(base_region)):
            raise TransferError('invalid required region')
        identity['requires'] = {'platform': 'ps5' if base_id.startswith('PPSA') else 'ps4',
                                'title_id': base_id, 'region': base_region, 'kind': 'base'}
    fields = {}
    for field in METADATA_FIELDS:
        value = _optional_text(record.get(field), field, 8192 if field == 'description' else 4096)
        if value is not None:
            fields[field] = value
    if 'title' not in fields:
        raise TransferError('listing record requires a title')
    if 'release_date' in fields and not _valid_date(fields['release_date']):
        raise TransferError('release_date must be YYYY-MM-DD')
    genres = record.get('genres')
    if genres is not None:
        if not isinstance(genres, list) or len(genres) > 16:
            raise TransferError('genres must be a list of at most 16 entries')
        fields['genres'] = [_text(genre, 'genre', 64) for genre in genres]
    items = record.get('sources')
    if not isinstance(items, list) or not items or len(items) > policy['max_sources_per_record']:
        raise TransferError('record must carry between 1 and policy-max source entries')
    contributions = [normalize_contribution(item, source['id'], retrieval, observed_at, policy, kind) for item in items]
    return identity, fields, contributions


# ------------------------------------------------------------ dedup rules

# Observation metadata describes a contribution without being part of its
# semantic identity: a corrected size or a renamed file is the same source
# observed again, not a different artifact. Changes to these fields are
# reviewable updates (flagged at import), and the newest observation wins
# when duplicates merge - they are never silently discarded.
OBSERVATION_FIELDS = ('advertised_size', 'observed_size', 'filename', 'provider')


def merge_contributions(contributions):
    """Merge exact semantic duplicates, keeping every contributing origin.
    Returns (merged, conflicts) where conflicts describe same-URL or
    same-digest contributions whose remaining semantics disagree."""
    merged = {}
    order = []
    for contribution in contributions:
        key = contribution['contribution_id']
        if key in merged:
            prior = merged[key]
            known = {(o['source_id'], o['retrieval']): o for o in prior['origins']}
            for origin in contribution['origins']:
                existing_origin = known.get((origin['source_id'], origin['retrieval']))
                if existing_origin is None:
                    prior['origins'].append(origin)
                elif origin['observed_at'] > existing_origin['observed_at']:
                    existing_origin['observed_at'] = origin['observed_at']
            if contribution['last_seen'] >= prior['last_seen']:
                for field in OBSERVATION_FIELDS:
                    prior[field] = contribution[field]
            prior['first_seen'] = min(prior['first_seen'], contribution['first_seen'])
            prior['last_seen'] = max(prior['last_seen'], contribution['last_seen'])
            for dimension in EVIDENCE_DIMENSIONS:
                incoming = contribution['evidence'].get(dimension)
                current = prior['evidence'].get(dimension)
                if current is None:
                    prior['evidence'][dimension] = incoming
                elif dimension == 'listed' and incoming and incoming.get('at', '') > current.get('at', ''):
                    # A later listing is fresher evidence for the same
                    # artifact; other dimensions are never overwritten.
                    prior['evidence'][dimension] = incoming
        else:
            merged[key] = json.loads(json.dumps(contribution))
            order.append(key)
    unique = [merged[key] for key in order]
    return unique, find_conflicts(unique)


def find_conflicts(contributions):
    """Identical URL or digest with differing semantics is a conflict for
    review, never a silent merge or an erased variant."""
    conflicts = []
    for i, left in enumerate(contributions):
        for right in contributions[i + 1:]:
            if left['contribution_id'] == right['contribution_id']:
                continue
            shared = []
            if left['url'] == right['url']:
                shared.append('url')
            if left['sha256'] and left['sha256'] == right['sha256']:
                shared.append('sha256')
            if shared:
                conflicts.append({'shared': shared, 'url': left['url'], 'sha256': left['sha256'] or right['sha256'],
                                  'left': left['contribution_id'], 'right': right['contribution_id'],
                                  'detail': 'identical ' + '/'.join(shared) + ' with differing version, format, size or other semantics'})
    return conflicts


def _underlying_field(entry, field):
    """(present, value) of the imported truth beneath any display
    override. Imports compare against this, never the visible override
    value: a source adopting the corrected value is still a change to the
    imported truth, and clearing the override must restore it."""
    meta = (entry.get('field_provenance') or {}).get(field) or {}
    if meta.get('source_id') == 'override':
        replaced = meta.get('replaced') or {}
        return bool(replaced.get('present')), replaced.get('value')
    return field in entry['fields'], entry['fields'].get(field)


# ----------------------------------------------------- observation store

def load_observations(root):
    document = _load_json(_root(root) / 'observations.json', 32 * 1024 * 1024,
                          default={'schema_version': SCHEMA_VERSION, 'observations': []})
    if not isinstance(document, dict) or document.get('schema_version') != SCHEMA_VERSION \
            or not isinstance(document.get('observations'), list):
        raise TransferError('unsupported observations store')
    for observation in document['observations']:
        if not isinstance(observation, dict) or not isinstance(observation.get('identity'), dict) \
                or not isinstance(observation.get('contribution_id'), str) \
                or not isinstance(observation.get('source_id'), str) \
                or not isinstance(observation.get('last_seen'), str) \
                or not isinstance(observation.get('fields', {}), dict):
            raise TransferError('unsupported observation record')
    return document


def save_observations(root, document):
    _atomic_json(_root(root) / 'observations.json', document)


def _observation_pending(observation):
    applied = observation.get('applied_last_seen')
    return applied is None or applied < observation['last_seen']


def _record_observation(document, identity, fields, contribution, source_id, retrieval, observed_at):
    """Persist one bounded re-observation record. Semantic identity is
    unchanged (no candidate, no duplicate artifact); only the freshness
    evidence moves. One record per identity/contribution/source, updated
    in place, so repeat imports cannot grow the store without bound."""
    key = identity_key(identity)
    for observation in document['observations']:
        if identity_key(observation['identity']) == key \
                and observation['contribution_id'] == contribution['contribution_id'] \
                and observation['source_id'] == source_id:
            if observed_at <= observation['last_seen']:
                return False
            observation['last_seen'] = observed_at
            observation['retrieval'] = retrieval
            observation['fields'] = fields
            observation['count'] = observation.get('count', 1) + 1
            return True
    if len(document['observations']) >= MAX_OBSERVATIONS:
        # Applied evidence already lives in a published snapshot; prune it
        # before refusing. Pending evidence is never dropped silently.
        document['observations'] = [o for o in document['observations'] if _observation_pending(o)]
    if len(document['observations']) >= MAX_OBSERVATIONS:
        raise TransferError('observation store is full of unpublished evidence; publish before importing more')
    document['observations'].append({
        'identity': identity, 'contribution_id': contribution['contribution_id'],
        'source_id': source_id, 'retrieval': retrieval, 'fields': fields,
        'first_reobserved_at': observed_at, 'last_seen': observed_at,
        'count': 1, 'applied_last_seen': None, 'applied_snapshot': None})
    return True


# --------------------------------------------------------- candidate inbox

def _candidates_size(document):
    """Byte length of `document` as _atomic_json will actually persist
    it: indented JSON, ensure_ascii=False, UTF-8, a trailing newline,
    and text-mode newline translation on platforms whose linesep is not
    '\\n'. The inbox bound is enforced against THIS size, never a
    compact dumps() that would undercount."""
    text = json.dumps(document, indent=2, ensure_ascii=False) + '\n'
    size = len(text.encode('utf-8'))
    if os.linesep != '\n':
        size += text.count('\n') * (len(os.linesep.encode('utf-8')) - 1)
    return size


def load_candidates(root):
    document = _load_json(_root(root) / 'candidates.json', CANDIDATES_LIMIT, default={'schema_version': SCHEMA_VERSION, 'candidates': []})
    if not isinstance(document, dict) or document.get('schema_version') != SCHEMA_VERSION or not isinstance(document.get('candidates'), list):
        raise TransferError('unsupported candidates store')
    return document


def _check_candidates_admission(document):
    """Refuse a prospective candidates document whose exact persisted
    bytes would exceed the local inbox limit. save_candidates calls
    this before replacing the file; publish calls it on the prospective
    post-publish store BEFORE flipping any pointer or observation
    state, so the admission failure cannot strand a half-applied
    publication."""
    size = _candidates_size(document)
    if size > CANDIDATES_LIMIT:
        raise TransferError(
            f'candidates store would persist {size} bytes, above the '
            f'{CANDIDATES_LIMIT}-byte local inbox limit; refusing to '
            'replace the existing candidates file')


def save_candidates(root, document):
    _check_candidates_admission(document)
    _atomic_json(_root(root) / 'candidates.json', document)


def _candidate_content_hash(candidate):
    payload = {key: candidate.get(key) for key in ('change', 'identity', 'fields')}
    payload['contributions'] = sorted(
        (c['contribution_id'],) + tuple(c.get(field) for field in OBSERVATION_FIELDS)
        + (tuple(sorted(o['source_id'] for o in c.get('origins', []))),)
        for c in candidate.get('contributions', []))
    payload['source_id'] = candidate.get('source_id')
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def import_file(root, path, source_id=None):
    """Validate a fixture/manual JSON file into pending candidates.

    Invalid records are quarantined into the batch's rejected list; a file
    with no valid records fails. Re-importing identical content is a no-op.
    Nothing here touches the published catalog."""
    root = _root(root)
    path = Path(path)
    raw = catalog.bounded_bytes(path)
    try:
        document = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransferError('import file is not valid JSON; catalog expressions and scripts are never accepted') from exc
    with LocalLock(root):
        return import_document(root, document, raw, source_id=source_id)


def import_document(root, document, raw, source_id=None):
    """Validate an already-parsed import document into pending candidates.

    The caller holds LocalLock. `raw` is the exact byte payload the
    document was parsed from (a file body or a fetched feed page); its
    sha256 is the retrieval provenance, so feed pages and files share one
    validation path."""
    root = _root(root)
    registry = load_registry(root)
    if not isinstance(document, dict) or document.get('schema_version') != SCHEMA_VERSION:
        raise TransferError('unsupported import schema_version')
    sid = source_id or document.get('source_id')
    if not isinstance(sid, str):
        raise TransferError('import must name a source_id')
    source = _source(registry, sid)
    if not source['enabled']:
        raise TransferError(f'source {sid} is disabled in the registry')
    if source['adapter'] not in ADAPTERS:
        raise TransferError(f'source {sid}: adapter {source["adapter"]} is not a Phase 1 local importer')
    policy = _policy(source)
    if len(raw) > policy['max_bytes']:
        raise TransferError('import file exceeds the source policy byte limit')
    records = document.get('records')
    if not isinstance(records, list) or not records or len(records) > policy['max_records']:
        raise TransferError('import records must be a non-empty list within the source policy limit')
    retrieval = 'sha256:' + hashlib.sha256(raw).hexdigest()
    observed_at = now()
    batch_id = 'batch-' + hashlib.sha256((retrieval + observed_at).encode()).hexdigest()[:16]
    store = load_candidates(root)
    published = load_published(root)
    published_entries = {identity_key(e['identity']): e for e in published['entries']} if published else {}
    pending_hashes = {_candidate_content_hash(c) for c in store['candidates'] if c['status'] in ('pending', 'approved', 'deferred')}
    created, unchanged, rejected = [], 0, []
    observations = load_observations(root)
    observation_updates = 0
    seen_identities = set()
    normalized = []
    for index, record in enumerate(records):
        try:
            normalized.append(normalize_record(record, source, retrieval, observed_at))
        except (TransferError, ValueError, TypeError) as exc:
            rejected.append({'index': index, 'reason': str(exc)})
    if not normalized:
        reasons = '; '.join(r['reason'] for r in rejected)
        raise TransferError(f'import contains no valid records; candidates unchanged ({reasons})')
    # Records in one file may split one identity across entries; merge
    # them before candidacy so an identity yields at most one candidate.
    grouped = {}
    for identity, fields, contributions in normalized:
        slot = grouped.setdefault(identity_key(identity), (identity, {}, []))
        slot[1].update(fields)
        slot[2].extend(contributions)
    normalized = list(grouped.values())
    for identity, fields, contributions in normalized:
        key = identity_key(identity)
        seen_identities.add(key)
        contributions, conflicts = merge_contributions(contributions)
        existing = published_entries.get(key)
        if existing is not None:
            known = {c['contribution_id']: c for c in existing['contributions']}
            # Compare against the imported truth beneath any override,
            # not the visible value: a source adopting the override's
            # corrected value changes the underlying truth even though
            # the display does not move.
            field_changes = {f: v for f, v in fields.items()
                             if _underlying_field(existing, f) != (True, v)}
            changed_contributions = []
            for contribution in contributions:
                prior = known.get(contribution['contribution_id'])
                if prior is None:
                    changed_contributions.append(contribution)
                    continue
                # An identical artifact listed by a source that is not
                # yet an origin is new provenance, not "unchanged": a
                # later tombstone from the first source must not be able
                # to erase a listing another source still carries.
                if sid not in {o['source_id'] for o in prior['origins']}:
                    changed_contributions.append(contribution)
                    continue
                differing = {field: (prior.get(field), contribution.get(field)) for field in OBSERVATION_FIELDS
                             if prior.get(field) != contribution.get(field)}
                if differing:
                    changed_contributions.append(contribution)
                    conflicts = conflicts + [{
                        'shared': ['url'], 'url': contribution['url'], 'sha256': contribution['sha256'],
                        'left': contribution['contribution_id'], 'right': contribution['contribution_id'],
                        'detail': 'observation changed for an identical source: ' + ', '.join(
                            f'{field} {old!r} -> {new!r}' for field, (old, new) in sorted(differing.items()))}]
            # Identical contributions from a known origin are not a
            # semantic change, but the observation itself is evidence:
            # persist its freshness (bounded, reviewable) instead of
            # dropping it, so an actively listed artifact never looks
            # stale. The published snapshot stays immutable until the
            # next publish applies the observation.
            for contribution in contributions:
                prior = known.get(contribution['contribution_id'])
                if prior is None or sid not in {o['source_id'] for o in prior['origins']}:
                    continue
                if any(prior.get(field) != contribution.get(field) for field in OBSERVATION_FIELDS):
                    continue
                if observed_at <= prior['last_seen']:
                    continue
                observed_fields = {f: v for f, v in fields.items()
                                   if _underlying_field(existing, f) == (True, v)}
                if _record_observation(observations, identity, observed_fields,
                                       contribution, sid, retrieval, observed_at):
                    observation_updates += 1
            if not changed_contributions and not field_changes:
                unchanged += 1
                continue
            conflicts = conflicts + find_conflicts(list(existing['contributions']) + contributions)
        candidate = {'candidate_id': '', 'batch_id': batch_id, 'source_id': sid,
                     'change': 'update' if existing is not None else 'addition',
                     'identity': identity, 'fields': fields, 'contributions': contributions,
                     'conflicts': conflicts, 'status': 'pending',
                     'imported_at': observed_at, 'retrieval': retrieval, 'decision': None}
        digest = _candidate_content_hash(candidate)
        if digest in pending_hashes:
            unchanged += 1
            continue
        candidate['candidate_id'] = 'cand-' + digest[:20]
        pending_hashes.add(digest)
        store['candidates'].append(candidate)
        created.append(candidate['candidate_id'])
    tombstones = []
    if document.get('complete') is True:
        pending_tombstones = {identity_key(c['identity']) for c in store['candidates']
                              if c['change'] == 'tombstone' and c['status'] in ('pending', 'approved', 'deferred')}
        for key, entry in published_entries.items():
            if key in seen_identities or key in pending_tombstones or entry.get('tombstoned'):
                continue
            if any(o['source_id'] == sid for c in entry['contributions'] for o in c['origins']):
                candidate = {'candidate_id': '', 'batch_id': batch_id, 'source_id': sid,
                             'change': 'tombstone', 'identity': entry['identity'], 'fields': {},
                             'contributions': [], 'conflicts': [], 'status': 'pending',
                             'imported_at': observed_at, 'retrieval': retrieval, 'decision': None}
                candidate['candidate_id'] = 'cand-' + _candidate_content_hash(candidate)[:20]
                store['candidates'].append(candidate)
                tombstones.append(candidate['candidate_id'])
    save_candidates(root, store)
    if observation_updates:
        save_observations(root, observations)
    return {'batch_id': batch_id, 'source_id': sid, 'created': created,
            'tombstones': tombstones, 'unchanged': unchanged, 'rejected': rejected,
            'observations': observation_updates}


def decide(root, candidate_id, decision, note=None):
    if decision not in ('approved', 'rejected', 'deferred'):
        raise TransferError(f'unsupported decision: {decision}')
    with LocalLock(root):
        store = load_candidates(root)
        changed = []
        for candidate in store['candidates']:
            if candidate_id != 'all' and candidate['candidate_id'] != candidate_id:
                continue
            if candidate['status'] in ('published', 'rejected'):
                continue  # published is history; rejection is terminal (a changed re-import creates a fresh candidate)
            candidate['status'] = decision
            candidate['decision'] = {'at': now(), 'note': note}
            changed.append(candidate['candidate_id'])
        if not changed:
            raise TransferError(f'no decidable candidate matched: {candidate_id}')
        save_candidates(root, store)
        return changed


# ------------------------------------------------------------------- diff

def compute_diff(root):
    """Dry-run comparison of decidable candidates against the published
    catalog. Purely a report: it changes nothing."""
    root = _root(root)
    store = load_candidates(root)
    published = load_published(root)
    entries = {identity_key(e['identity']): e for e in published['entries']} if published else {}
    pending_observations = [{'identity': o['identity'], 'source_id': o['source_id'],
                             'contribution_id': o['contribution_id'], 'last_seen': o['last_seen'],
                             'count': o.get('count', 1)}
                            for o in load_observations(root)['observations'] if _observation_pending(o)]
    diff = {'published_snapshot': published['snapshot'] if published else None,
            'additions': [], 'updates': [], 'tombstones': [], 'conflicts': [], 'decided': [], 'pending': 0,
            'observations': pending_observations}
    for candidate in store['candidates']:
        key = identity_key(candidate['identity'])
        if candidate['status'] == 'pending':
            diff['pending'] += 1
        if candidate['status'] not in ('pending', 'approved'):
            diff['decided'].append({'candidate_id': candidate['candidate_id'], 'status': candidate['status']})
            continue
        mark = {'candidate_id': candidate['candidate_id'], 'status': candidate['status'],
                'identity': candidate['identity']}
        if candidate['conflicts']:
            diff['conflicts'].append({**mark, 'conflicts': candidate['conflicts']})
        if candidate['change'] == 'tombstone':
            diff['tombstones'].append({**mark, 'published': key in entries})
        elif candidate['change'] == 'addition':
            diff['additions'].append({**mark, 'title': candidate['fields'].get('title'),
                                      'sources': len(candidate['contributions']), 'source_id': candidate['source_id']})
        else:
            current = entries.get(key)
            changes = {}
            if current is not None:
                changes = {f: {'from': current['fields'].get(f), 'to': v}
                           for f, v in candidate['fields'].items() if current['fields'].get(f) != v}
            known = {c['contribution_id'] for c in current['contributions']} if current else set()
            diff['updates'].append({**mark, 'field_changes': changes,
                                    'new_sources': [redact_url(c['url']) for c in candidate['contributions']
                                                    if c['contribution_id'] not in known],
                                    'source_id': candidate['source_id']})
    return redact(diff)


def render_diff(diff):
    lines = [f"Published snapshot: {diff['published_snapshot'] or 'none'}",
             f"Pending candidates: {diff['pending']}",
             f"Pending observations: {len(diff.get('observations', []))}"]
    for item in diff.get('observations', []):
        lines.append('  ' + json.dumps(item, ensure_ascii=True, sort_keys=True))
    for section in ('additions', 'updates', 'tombstones', 'conflicts'):
        lines.append(f'{section.capitalize()}: {len(diff[section])}')
        for item in diff[section]:
            lines.append('  ' + json.dumps(item, ensure_ascii=True, sort_keys=True))
    return '\n'.join(lines)


# --------------------------------------------------------------- overrides

def load_overrides(root):
    document = _load_json(_root(root) / 'overrides.json', 4 * 1024 * 1024, default={'schema_version': SCHEMA_VERSION, 'overrides': {}})
    if not isinstance(document, dict) or document.get('schema_version') != SCHEMA_VERSION or not isinstance(document.get('overrides'), dict):
        raise TransferError('unsupported overrides store')
    return document


def _validate_metadata_value(field, value):
    """The per-field rules normalize_record applies to imported metadata.
    Overrides are held to exactly the same standard - a manual correction
    is not a way around the record validator, at set time or at publish."""
    if field == 'genres':
        if not isinstance(value, list) or len(value) > 16:
            raise TransferError('genres must be a list of at most 16 entries')
        for genre in value:
            _text(genre, 'genre', 64)
        return value
    # Text fields re-run the same bounded text rules the importer and
    # set_override enforce, so a hand-edited overrides store cannot smuggle
    # control characters or oversized values past publish either.
    value = _text(value, field, 8192 if field == 'description' else 4096)
    if field == 'release_date' and not _valid_date(value):
        raise TransferError('release_date must be YYYY-MM-DD')
    return value


def set_override(root, identity, field, value):
    if field not in OVERRIDE_FIELDS:
        raise TransferError(f'field {field!r} cannot be overridden; allowed: {", ".join(OVERRIDE_FIELDS)}')
    if field == 'genres':
        if not isinstance(value, list):
            raise TransferError('genres override must be a list')
        value = [_text(genre, 'genre', 64) for genre in value]
    else:
        value = _text(value, field, 8192 if field == 'description' else 4096)
    _validate_metadata_value(field, value)
    with LocalLock(root):
        document = load_overrides(root)
        entry = document['overrides'].setdefault(identity_key(identity), {'identity': identity, 'fields': {}})
        entry['fields'][field] = value
        entry['updated_at'] = now()
        _atomic_json(_root(root) / 'overrides.json', document)
        return entry


def clear_override(root, identity):
    with LocalLock(root):
        document = load_overrides(root)
        removed = document['overrides'].pop(identity_key(identity), None)
        if removed is None:
            raise TransferError('no override stored for that identity')
        _atomic_json(_root(root) / 'overrides.json', document)
        return removed


# ------------------------------------------------------------- publication

def _pointer(root, name):
    path = _root(root) / name
    if not path.exists():
        return None
    pointer = catalog.bounded_json(path, 4096)
    key = pointer.get('snapshot')
    if pointer.get('schema_version') != SCHEMA_VERSION or not isinstance(key, str) or not re.fullmatch('[a-f0-9]{64}', key):
        raise TransferError(f'invalid local catalog pointer: {name}')
    return pointer


def _snapshot_directory(root, key):
    """Resolve a snapshot directory, refusing a linked component at every
    level: a symlinked snapshots/ parent would let a snapshot live outside
    the state root even when the leaf directory itself is real."""
    snapshots = root / 'snapshots'
    if snapshots.is_symlink() or snapshots.is_junction():
        raise TransferError('linked local snapshots directory refused')
    directory = snapshots / key
    if directory.is_symlink() or directory.is_junction():
        raise TransferError('linked local snapshot refused')
    return directory


def load_published(root, which='current.json'):
    """Load the canonical document behind a pointer. The receipt hash alone
    is not enough: every file in the receipt's manifest is re-hashed before
    any of it is trusted, the same standard the delta readers and build()
    apply to their snapshots. The manifest must cover the required export
    files - canonical.json, catalog.js, provenance.json and one
    releases/<TITLE_ID>.json per exported title - so no exported artifact
    sits outside the integrity contract. None when unpublished."""
    root = _root(root)
    pointer = _pointer(root, which)
    if pointer is None:
        return None
    directory = _snapshot_directory(root, pointer['snapshot'])
    raw = catalog.bounded_bytes(directory / 'snapshot.json', 8 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != pointer.get('sha256'):
        raise TransferError('local snapshot receipt changed')
    receipt = json.loads(raw)
    manifest = receipt.get('files')
    if not isinstance(manifest, dict) or not manifest:
        raise TransferError('local snapshot receipt lacks a file manifest')
    missing = REQUIRED_SNAPSHOT_FILES - set(manifest)
    if missing:
        raise TransferError('local snapshot manifest lacks required export files: '
                            + ', '.join(sorted(missing)))
    if 'snapshot.json' in manifest:
        raise TransferError('local snapshot manifest must not list the receipt itself')
    blobs = {}
    for name, digest in manifest.items():
        parts = Path(name).parts
        if Path(name).is_absolute() or not parts or any(part in ('', '.', '..') for part in parts):
            raise TransferError(f'unsafe path in local snapshot manifest: {name!r}')
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise TransferError(f'invalid digest in local snapshot manifest: {name!r}')
        current = directory
        for part in parts[:-1]:
            current = current / part
            if current.is_symlink() or current.is_junction():
                raise TransferError('linked directory inside local snapshot refused')
        leaf = directory / name
        if leaf.is_symlink() or leaf.is_junction():
            raise TransferError('linked file inside local snapshot refused')
        try:
            blobs[name] = catalog.bounded_bytes(leaf, 32 * 1024 * 1024)
        except FileNotFoundError as exc:
            raise TransferError(f'local snapshot file missing: {name}') from exc
        if hashlib.sha256(blobs[name]).hexdigest() != digest.lower():
            raise TransferError(f'local snapshot file changed: {name}')
    try:
        provenance = json.loads(blobs['provenance.json'].decode('utf-8-sig'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransferError('local snapshot provenance is not valid JSON') from exc
    if not isinstance(provenance, dict) or not isinstance(provenance.get('stores'), list) \
            or provenance.get('files') != {name: digest.lower() for name, digest in manifest.items()
                                           if name != 'provenance.json'}:
        raise TransferError('local snapshot provenance does not match the receipt manifest')
    try:
        games = catalog.js_array(blobs['catalog.js'].decode('utf-8'), 'games')
    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise TransferError('local snapshot catalog.js is not parseable') from exc
    expected_releases = {'releases/' + game['id'] + '.json' for game in games}
    if {name for name in manifest if name.startswith('releases/')} != expected_releases:
        raise TransferError('local snapshot release files do not match exported titles')
    try:
        canonical = json.loads(blobs['canonical.json'].decode('utf-8-sig'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransferError('local snapshot canonical document is not valid JSON') from exc
    if not isinstance(canonical, dict) or canonical.get('schema_version') != SCHEMA_VERSION or not isinstance(canonical.get('entries'), list):
        raise TransferError('unsupported canonical catalog document')
    return {'snapshot': pointer['snapshot'], 'directory': directory, 'entries': canonical['entries'],
            'receipt': receipt}


def _export_blobs(canonical, origins):
    """Render the canonical document into the layout the Rust CLI consumes,
    following ps5_catalog.build()'s export shape: one games entry and one
    releases/<TITLE_ID>.json per title ID, with kind kept on each row.
    Passwords are never exported; a password *fingerprint* (a SHA-256, not
    the password) is, so sources differing only by password stay distinct
    exactly as build()'s identity keeps them distinct."""
    grouped = {}
    for entry in canonical['entries']:
        if entry.get('tombstoned'):
            continue
        grouped.setdefault(entry['identity']['title_id'], []).append(entry)
    games, blobs = [], {}
    for title_id, group in grouped.items():
        rows = []
        for entry in group:
            identity = entry['identity']
            for contribution in entry['contributions']:
                origin_list = [{'store': 'local', 'source': o['source_id'], 'observed_at': o['observed_at'], 'retrieval': o['retrieval']}
                               for o in contribution['origins']]
                # Release IDs must be unique across the whole releases file,
                # which groups every regional/kind identity of a title ID:
                # the same contribution listed for EUR and USA is one
                # contribution_id but two exported rows, so the enclosing
                # canonical identity is part of the generated ID.
                row = {'id': 'local-' + hashlib.sha256(
                           (identity_key(identity) + '|' + contribution['contribution_id']).encode()).hexdigest()[:24],
                       'titleId': title_id, 'platform': identity['platform'],
                       'title': entry['fields'].get('title'), 'format': contribution['format'],
                       'artifactFormat': contribution['artifact_format'] or contribution['format'],
                       'filename': contribution['filename'], 'url': contribution['url'],
                       'provider': contribution['provider'],
                       'requiresBrowser': bool(contribution['browser_url'] and contribution['browser_url'] != contribution['url']),
                       'sizeBytes': contribution['advertised_size'], 'version': contribution['version'],
                       'label': contribution['artifact_format'] or contribution['format'],
                       'category': contribution['category'], 'source': 'local',
                       'record': contribution['contribution_id'], 'region': identity['region'],
                       'requiredFirmware': contribution['required_firmware'], 'maxFirmware': contribution['max_firmware'],
                       'kind': identity['kind'],
                       'catalogProvenance': origin_list[0], 'catalogOrigins': origin_list}
                if contribution['browser_url']:
                    row['browserUrl'] = contribution['browser_url']
                if contribution['content_format']:
                    row['contentFormat'] = contribution['content_format']
                if contribution['sha256']:
                    row['sha256'] = contribution['sha256']
                if contribution['password_fingerprint']:
                    row['passwordFingerprint'] = contribution['password_fingerprint']
                if contribution['observed_size'] is not None:
                    row['observedSizeBytes'] = contribution['observed_size']
                if contribution['part'] is not None:
                    row['part'] = contribution['part']
                if contribution['volume'] is not None:
                    # The Rust reader types volume as a string; exporting the
                    # integer verbatim makes the whole title unloadable.
                    row['volume'] = str(contribution['volume'])
                if identity.get('requires'):
                    row['requires'] = identity['requires']['title_id']
                rows.append(row)
        payload = json.dumps(rows, ensure_ascii=True).encode()
        if len(payload) > 8 * 1024 * 1024:
            raise TransferError('combined release list oversized')
        blobs['releases/' + title_id + '.json'] = payload
        base = next((e for e in group if e['identity']['kind'] == 'base'), group[0])
        game = {'id': title_id, 'title': base['fields'].get('title'), 'platform': base['identity']['platform'],
                'providers': sorted({c['provider'] for e in group for c in e['contributions']}),
                'region': base['identity']['region'], 'catalogs': ['local'],
                'kind': base['identity']['kind'], 'kinds': sorted({e['identity']['kind'] for e in group})}
        games.append(game)
    encoded = ('var games = ' + json.dumps(games, ensure_ascii=True) + ';\nvar twins = [];\n').encode()
    if len(encoded) > catalog.LIMIT:
        raise TransferError('local catalog exceeds Rust reader limit')
    blobs['catalog.js'] = encoded
    return blobs, len(games)


def audit_export(canonical, blobs):
    """Pre-publish audit. Any failure aborts publication with the last-good
    snapshot untouched: duplicate identities, missing provenance, export
    that the existing parser cannot read, or leaked password material."""
    for name, blob in blobs.items():
        if b'archivePassword' in blob or b'"password"' in blob or b'archive_password' in blob:
            raise TransferError(f'password material present in export blob {name}; publish aborted')
    games = catalog.js_array(blobs['catalog.js'].decode('utf-8'), 'games')
    catalog.js_array(blobs['catalog.js'].decode('utf-8'), 'twins')
    seen = set()
    for game in games:
        if game['id'] in seen:
            raise TransferError(f'duplicate title identity in export: {game["id"]}')
        seen.add(game['id'])
    release_blobs = {name for name in blobs if name.startswith('releases/')}
    if len(release_blobs) != len(games):
        raise TransferError('export release files do not match exported titles')
    for name in release_blobs:
        rows = json.loads(blobs[name])
        identities = set()
        release_ids = set()
        for row in rows:
            if row.get('id') in release_ids:
                raise TransferError(f'duplicate release ID in {name}; publish aborted')
            release_ids.add(row.get('id'))
            semantic = (row.get('titleId'), row.get('url'), row.get('browserUrl'), row.get('format'),
                        row.get('artifactFormat'), row.get('contentFormat'), row.get('version'),
                        row.get('part'), row.get('volume'), row.get('passwordFingerprint'),
                        row.get('sha256'), row.get('region'), row.get('requiredFirmware'),
                        row.get('maxFirmware'), row.get('category'), row.get('kind'))
            if semantic in identities:
                raise TransferError(f'duplicate source identity in {name}; publish aborted')
            identities.add(semantic)
            if not row.get('catalogProvenance') or not row.get('catalogOrigins'):
                raise TransferError(f'source without provenance in {name}; publish aborted')
    for entry in canonical['entries']:
        if entry.get('tombstoned'):
            continue
        if not entry['contributions']:
            raise TransferError('published entry without sources; publish aborted')
        for contribution in entry['contributions']:
            if not contribution['origins']:
                raise TransferError('contribution without provenance; publish aborted')
            for dimension in EVIDENCE_DIMENSIONS:
                if dimension not in contribution['evidence']:
                    raise TransferError('evidence dimensions collapsed or missing; publish aborted')


def _apply_candidate(entries, candidate):
    key = identity_key(candidate['identity'])
    if candidate['change'] == 'tombstone':
        for entry in entries:
            if identity_key(entry['identity']) != key:
                continue
            kept = []
            for contribution in entry['contributions']:
                contribution['origins'] = [o for o in contribution['origins'] if o['source_id'] != candidate['source_id']]
                if contribution['origins']:
                    kept.append(contribution)
            entry['contributions'] = kept
            if not kept:
                entry['tombstoned'] = True
            entry['last_seen'] = candidate['imported_at']
        return
    target = next((e for e in entries if identity_key(e['identity']) == key), None)
    if target is None:
        target = {'identity': candidate['identity'], 'fields': {}, 'field_provenance': {},
                  'contributions': [], 'first_seen': candidate['imported_at'],
                  'last_seen': candidate['imported_at'], 'tombstoned': False}
        entries.append(target)
    target['tombstoned'] = False
    provenance = target.setdefault('field_provenance', {})
    for field, value in candidate['fields'].items():
        imported = {'source_id': candidate['source_id'],
                    'observed_at': candidate['imported_at'],
                    'retrieval': candidate['retrieval']}
        meta = provenance.get(field) or {}
        if meta.get('source_id') == 'override':
            # Imported truth lives under the display override. Update the
            # displaced value/provenance even when the imported value
            # equals the visible override, so clearing the override later
            # restores the latest approved import, not a stale stash.
            meta['replaced'] = {'value': value, 'present': True, 'provenance': imported}
            provenance[field] = meta
        else:
            target['fields'][field] = value
            provenance[field] = imported
    merged, _ = merge_contributions(list(target['contributions']) + candidate['contributions'])
    target['contributions'] = merged
    target['last_seen'] = max(target['last_seen'], candidate['imported_at'])


def _apply_overrides(entries, overrides):
    """Apply manual corrections on top of imported truth, last, and undo
    the ones that were cleared since the previous publish. The value an
    override displaces is stashed in its provenance ('replaced'), so
    clearing an override and publishing again restores the imported value
    instead of leaving the correction baked in. Override values are
    re-validated here, so a hand-edited overrides store cannot smuggle an
    invalid value past the record rules. Returns True on any change."""
    changed = False
    for entry in entries:
        override = overrides.get(identity_key(entry['identity']))
        fields = entry['fields']
        provenance = entry.setdefault('field_provenance', {})
        for field in list(provenance):
            meta = provenance[field]
            if meta.get('source_id') != 'override':
                continue
            if override is not None and field in override['fields']:
                continue
            replaced = meta.get('replaced') or {}
            if replaced.get('present'):
                fields[field] = replaced['value']
                if replaced.get('provenance') is not None:
                    provenance[field] = replaced['provenance']
                else:
                    provenance.pop(field)
            else:
                fields.pop(field, None)
                provenance.pop(field)
            changed = True
        if not override:
            continue
        for field, value in override['fields'].items():
            if field not in OVERRIDE_FIELDS:
                raise TransferError(f'override field {field!r} is not overridable; publish aborted')
            _validate_metadata_value(field, value)
            meta = provenance.get(field) or {}
            if fields.get(field) == value and meta.get('source_id') == 'override':
                continue
            replaced = meta.get('replaced') if meta.get('source_id') == 'override' else {
                'value': fields.get(field), 'present': field in fields, 'provenance': meta or None}
            fields[field] = value
            provenance[field] = {'source_id': 'override', 'observed_at': override.get('updated_at'),
                                 'retrieval': None, 'replaced': replaced}
            changed = True
    return changed


def _apply_observations(entries, observations):
    """Apply pending re-observation evidence to canonical entries in
    memory. Marks each observation applied (the caller persists the store
    only after a successful publish, or when clearing already-reflected
    records). Returns True when any entry actually changed."""
    changed = False
    by_key = {identity_key(e['identity']): e for e in entries}
    for observation in observations:
        if not _observation_pending(observation):
            continue
        observation['applied_last_seen'] = observation['last_seen']
        entry = by_key.get(identity_key(observation['identity']))
        if entry is None or entry.get('tombstoned'):
            continue
        contribution = next((c for c in entry['contributions']
                             if c['contribution_id'] == observation['contribution_id']), None)
        if contribution is None:
            continue
        origins = [o for o in contribution['origins'] if o['source_id'] == observation['source_id']]
        if not origins:
            continue  # origin was tombstoned away; never resurrect it
        seen = observation['last_seen']
        if seen > contribution['last_seen']:
            contribution['last_seen'] = seen
            changed = True
        if observation.get('first_reobserved_at', seen) < contribution['first_seen']:
            contribution['first_seen'] = observation['first_reobserved_at']
            changed = True
        if seen > entry['last_seen']:
            entry['last_seen'] = seen
            changed = True
        origin = next((o for o in origins if o['retrieval'] == observation['retrieval']), None)
        if origin is None:
            contribution['origins'].append({'source_id': observation['source_id'],
                                            'observed_at': seen,
                                            'retrieval': observation['retrieval']})
            changed = True
        elif seen > origin['observed_at']:
            origin['observed_at'] = seen
            changed = True
        listed = contribution['evidence'].get('listed')
        if listed is None or seen > listed.get('at', ''):
            contribution['evidence']['listed'] = {'at': seen, 'source_id': observation['source_id'],
                                                  'retrieval': observation['retrieval']}
            changed = True
        provenance = entry.setdefault('field_provenance', {})
        for field, value in observation.get('fields', {}).items():
            if _underlying_field(entry, field) != (True, value):
                continue
            fresh = {'source_id': observation['source_id'], 'observed_at': seen,
                     'retrieval': observation['retrieval']}
            meta = provenance.get(field) or {}
            if meta.get('source_id') == 'override':
                replaced = meta.get('replaced') or {}
                if (replaced.get('provenance') or {}).get('observed_at', '') < seen:
                    replaced['provenance'] = fresh
                    meta['replaced'] = replaced
                    provenance[field] = meta
                    changed = True
            elif meta.get('observed_at', '') < seen:
                provenance[field] = fresh
                changed = True
    return changed


def publish(root, *, audit=None):
    audit = audit or audit_export
    """Apply approved candidates, audit, and publish an immutable snapshot.
    The current/previous pointers flip only after the snapshot is complete
    and audited; any failure leaves last-good untouched. A publishable
    change is approved candidates, override changes, or pending
    re-observation evidence - a manual correction or a freshness update
    never needs an unrelated import to ride along."""
    root = _root(root)
    with LocalLock(root):
        store = load_candidates(root)
        approved = [c for c in store['candidates'] if c['status'] == 'approved']
        published = load_published(root)
        entries = json.loads(json.dumps(published['entries'])) if published else []
        for candidate in approved:
            _apply_candidate(entries, candidate)
        overrides_changed = _apply_overrides(entries, load_overrides(root)['overrides'])
        observation_store = load_observations(root)
        pending_observations = [o for o in observation_store['observations'] if _observation_pending(o)]
        observations_changed = _apply_observations(entries, observation_store['observations'])
        if not approved and not overrides_changed and not observations_changed:
            if pending_observations:
                # Already reflected (or moot): clear the pending marks so
                # the store cannot wedge every later publish.
                save_observations(root, observation_store)
            raise TransferError('nothing to publish: no approved candidates, override changes, or pending observations')
        canonical = {'schema_version': SCHEMA_VERSION, 'entries': entries, 'published_at': now()}
        origins = [{'store': 'local', 'sources': sorted(
            {c['source_id'] for c in approved} | {o['source_id'] for o in pending_observations})}]
        blobs, titles = _export_blobs(canonical, origins)
        canonical_payload = json.dumps(canonical, ensure_ascii=True).encode()
        if len(canonical_payload) > 32 * 1024 * 1024:
            raise TransferError('canonical catalog oversized')
        blobs['canonical.json'] = canonical_payload
        # provenance.json is part of the receipt manifest like every other
        # exported file. It lists the hashes of the files it describes -
        # everything except itself - so coverage is complete without
        # circular hashing; the receipt then hashes provenance.json too.
        described = {name: hashlib.sha256(value).hexdigest() for name, value in sorted(blobs.items())}
        blobs['provenance.json'] = json.dumps(
            {'stores': origins, 'files': described, 'titles': titles},
            ensure_ascii=True, sort_keys=True).encode()
        audit(canonical, blobs)
        manifest = {name: hashlib.sha256(value).hexdigest() for name, value in sorted(blobs.items())}
        key = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        # Admission preflight (issue #20 review): the post-publish
        # candidate store grows by the status/published_snapshot fields,
        # so verify the PROSPECTIVE store fits the local inbox limit
        # before any durable write - snapshot staging, pointer flips and
        # observation saves all happen after this point, and a refusal
        # here leaves the last-good publication and inbox untouched.
        prospective = json.loads(json.dumps(store))
        prospective_by_id = {c['candidate_id']: c for c in prospective['candidates']}
        for candidate in approved:
            target = prospective_by_id[candidate['candidate_id']]
            target['status'] = 'published'
            target['published_snapshot'] = key
        _check_candidates_admission(prospective)
        snapshots = root / 'snapshots'
        if snapshots.is_symlink() or snapshots.is_junction():
            raise TransferError('linked local snapshots directory refused')
        snapshots.mkdir(parents=True, exist_ok=True)
        destination = snapshots / key
        if destination.is_symlink() or destination.is_junction():
            raise TransferError('linked local snapshot refused')
        receipt = {'schema_version': SCHEMA_VERSION, 'snapshot': key, 'files': manifest,
                   'titles': titles, 'entries': len(entries), 'published_at': canonical['published_at']}
        if destination.exists():
            existing = catalog.bounded_json(destination / 'snapshot.json', 8 * 1024 * 1024)
            if existing.get('files') != manifest:
                raise TransferError('immutable local snapshot changed; refusing overwrite')
            for name, digest in manifest.items():
                leaf = destination / name
                if leaf.is_symlink() or leaf.is_junction() or not leaf.is_file() \
                        or hashlib.sha256(catalog.bounded_bytes(leaf, 32 * 1024 * 1024)).hexdigest() != digest:
                    raise TransferError(f'immutable local snapshot changed: {name}; refusing reuse')
        else:
            stage = Path(tempfile.mkdtemp(prefix='stage-', dir=snapshots))
            try:
                for name, value in blobs.items():
                    target = stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(value)
                _atomic_json(stage / 'snapshot.json', receipt)
                os.rename(stage, destination)
            except Exception:
                shutil.rmtree(stage, ignore_errors=True)
                raise
        pointer = {'schema_version': SCHEMA_VERSION, 'snapshot': key,
                   'sha256': hashlib.sha256((destination / 'snapshot.json').read_bytes()).hexdigest()}
        current = _pointer(root, 'current.json')
        if current is not None and current != pointer:
            _atomic_json(root / 'previous.json', current)
        _atomic_json(root / 'current.json', pointer)
        for candidate in approved:
            candidate['status'] = 'published'
            candidate['published_snapshot'] = key
        save_candidates(root, store)
        if pending_observations:
            for observation in pending_observations:
                observation['applied_snapshot'] = key
            save_observations(root, observation_store)
        return {'snapshot': key, 'titles': titles, 'entries': len(entries),
                'applied': [c['candidate_id'] for c in approved],
                'overrides_changed': overrides_changed,
                'observations_applied': len(pending_observations),
                'directory': str(destination)}


def rollback(root):
    with LocalLock(root):
        root = _root(root)
        current = _pointer(root, 'current.json')
        previous = _pointer(root, 'previous.json')
        if previous is None:
            raise TransferError('no previous snapshot to roll back to')
        # Verify the target snapshot still verifies before pointing at it.
        load_published(root, 'previous.json')
        if current is not None:
            _atomic_json(root / 'previous.json', current)
        _atomic_json(root / 'current.json', previous)
        return {'snapshot': previous['snapshot'], 'restored_from': current['snapshot'] if current else None}


def status(root):
    root = _root(root)
    registry = load_registry(root)
    store = load_candidates(root)
    counts = {}
    for candidate in store['candidates']:
        counts[candidate['status']] = counts.get(candidate['status'], 0) + 1
    observations = load_observations(root)['observations']
    result = {'root': str(root),
              'sources': [{'id': s['id'], 'name': s['name'], 'enabled': s['enabled'], 'adapter': s['adapter']} for s in registry['sources']],
              'candidates': counts, 'current': None, 'previous': None,
              'observations': {'recorded': len(observations),
                               'pending': sum(1 for o in observations if _observation_pending(o))}}
    for label, name in (('current', 'current.json'), ('previous', 'previous.json')):
        pointer = _pointer(root, name)
        if pointer is not None:
            result[label] = pointer['snapshot']
    published = load_published(root) if result['current'] else None
    if published:
        result['titles'] = len({e['identity']['title_id'] for e in published['entries'] if not e.get('tombstoned')})
        result['entries'] = sum(1 for e in published['entries'] if not e.get('tombstoned'))
        result['tombstoned'] = sum(1 for e in published['entries'] if e.get('tombstoned'))
        result['sources_exported'] = sum(len(e['contributions']) for e in published['entries'])
    return result


# --------------------------------------------------------------------- CLI

def _identity_args(args):
    title_id = args.title_id
    if not catalog.TITLE.fullmatch(title_id or ''):
        raise TransferError('invalid title ID')
    # identity_key() covers platform/title/region/kind; an override needs
    # nothing else to land on the matching canonical entry at publish.
    return {'platform': 'ps5' if title_id.startswith('PPSA') else 'ps4',
            'title_id': title_id, 'region': args.region, 'kind': args.kind}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    commands = parser.add_subparsers(dest='command', required=True)
    sources = commands.add_parser('sources')
    sources.add_argument('action', choices=['list', 'enable', 'disable'])
    sources.add_argument('source_id', nargs='?')
    importer = commands.add_parser('import')
    importer.add_argument('file', type=Path)
    importer.add_argument('--source')
    listing = commands.add_parser('candidates')
    listing.add_argument('--status')
    commands.add_parser('diff')
    commands.add_parser('observations')
    for name in ('approve', 'reject', 'defer'):
        decision = commands.add_parser(name)
        decision.add_argument('candidate_id', nargs='?')
        decision.add_argument('--all', action='store_true')
        decision.add_argument('--note')
    override = commands.add_parser('override')
    override.add_argument('action', choices=['set', 'clear', 'list'])
    override.add_argument('title_id', nargs='?')
    override.add_argument('field', nargs='?')
    override.add_argument('value', nargs='?')
    override.add_argument('--region')
    override.add_argument('--kind', default='base', choices=sorted(KINDS))
    commands.add_parser('publish')
    commands.add_parser('rollback')
    commands.add_parser('status')
    discover = commands.add_parser('discover')
    discover.add_argument('source_id')
    discover.add_argument('--dry-run', action='store_true')
    discover.add_argument('--resume', action='store_true')
    discover_status = commands.add_parser('discover-status')
    discover_status.add_argument('source_id', nargs='?')
    discover_cancel = commands.add_parser('discover-cancel')
    discover_cancel.add_argument('source_id')
    enrich = commands.add_parser('enrich')
    enrich.add_argument('file', type=Path)
    enrich.add_argument('--source')
    commands.add_parser('enrich-apply')
    args = parser.parse_args(argv)
    root = args.root
    try:
        if args.command == 'sources':
            if args.action == 'list':
                print(json.dumps(load_registry(root), indent=2))
            else:
                if not args.source_id:
                    raise TransferError('sources enable/disable require a source id')
                print(json.dumps(set_source_enabled(root, args.source_id, args.action == 'enable')))
        elif args.command == 'import':
            print(json.dumps(import_file(root, args.file, args.source), indent=2))
        elif args.command == 'candidates':
            store = load_candidates(root)
            rows = [c for c in store['candidates'] if not args.status or c['status'] == args.status]
            print(json.dumps(redact(rows), indent=2))
        elif args.command == 'diff':
            print(render_diff(compute_diff(root)))
        elif args.command == 'observations':
            print(json.dumps(redact(load_observations(root)), indent=2))
        elif args.command in ('approve', 'reject', 'defer'):
            target = 'all' if args.all else args.candidate_id
            if not target:
                raise TransferError(f'{args.command} requires a candidate id or --all')
            decision = {'approve': 'approved', 'reject': 'rejected', 'defer': 'deferred'}[args.command]
            print(json.dumps(decide(root, target, decision, args.note)))
        elif args.command == 'override':
            if args.action == 'list':
                print(json.dumps(load_overrides(root), indent=2))
            elif args.action == 'set':
                if not args.title_id or not args.field or args.value is None:
                    raise TransferError('override set requires TITLE_ID FIELD VALUE')
                print(json.dumps(set_override(root, _identity_args(args), args.field, args.value)))
            else:
                if not args.title_id:
                    raise TransferError('override clear requires a title ID')
                print(json.dumps(clear_override(root, _identity_args(args))))
        elif args.command == 'publish':
            print(json.dumps(publish(root), indent=2))
        elif args.command == 'rollback':
            print(json.dumps(rollback(root), indent=2))
        elif args.command == 'status':
            print(json.dumps(status(root), indent=2))
        elif args.command in ('discover', 'discover-status', 'discover-cancel', 'enrich', 'enrich-apply'):
            import ps5_discovery as discovery
            if args.command == 'discover':
                print(json.dumps(discovery.discover(root, args.source_id,
                                                    dry_run=args.dry_run, resume=args.resume), indent=2))
            elif args.command == 'discover-status':
                print(json.dumps(discovery.discover_status(root, args.source_id), indent=2))
            elif args.command == 'discover-cancel':
                print(json.dumps(discovery.request_cancel(root, args.source_id), indent=2))
            elif args.command == 'enrich':
                raw = catalog.bounded_bytes(args.file)
                document = json.loads(raw.decode('utf-8-sig'))
                print(json.dumps(discovery.enrich(root, document, args.source), indent=2))
            else:
                print(json.dumps(discovery.enrich_apply(root), indent=2))
        return 0
    except (TransferError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f'Local catalog operation stopped: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
