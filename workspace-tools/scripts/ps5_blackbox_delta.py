"""Pinned BlackBox delta materialization into immutable cache; never edits checkout.

BlackBox (D3ATHLY/blackbox) took over the format-1 catalog delta feed when
Overdrive's froze: its `catalog` branch publishes catalog-update.json against
a base commit of its own `main`, and the base catalog lives in that repo
under native/data/. Unlike Overdrive's feed, a BlackBox update carries NO
app version (documented in BlackBox's tools/catalog-update.py: a catalog
change is game data and applies to whichever build reads it), so there is
no release-tag or version.js anchor. The verification anchor here is
content addressing instead: every local base file's Git blob SHA must equal
the base commit's published tree, exactly as the Overdrive reader checks
its checkout against the release tree.

The snapshot cache lives under <cache>/blackbox-delta/, NOT
<cache>/blackbox/: the storefront adapter in ps5_catalog.py already owns
<cache>/blackbox/current.json and .refresh.lock with a different pointer
format, and the two must never overwrite each other.

One feed normalization: a BlackBox release record may bundle several
files into one record by joining their URLs with CRLF in `url` and
`browserUrl` (observed live: a SuperPSX FileKeeper record carrying a
full-game PKG plus an optional-fix PKG). The release model shared with
Overdrive is strictly single-URL, and splitting such a record would
misrepresent one multi-file source as several alternative sources, so
those records are excluded from the materialized snapshot and counted
in the refresh result as `dropped_records` - never silently rewritten.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from datetime import datetime

import ps5_catalog_delta as delta
from pragmata_transfer import TransferError, _atomic_json

REPO = 'D3ATHLY/blackbox'
DATA_PREFIX = 'native/data/'
MAX_FEED = delta.MAX_FEED
SHA = delta.SHA
GENERATED = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\Z')
STORE = 'blackbox-delta'


def bb_inventory(root):
    """Filtered inventory of a native/data directory.

    Only catalog.js, releases/<ID>.json and pages/<ID>.json are catalog
    data; other root files in native/data (formats.js and friends) are not
    part of the delta inventory and are ignored. Symlinks are refused
    anywhere in the tree, exactly as in the Overdrive inventory.
    """
    from ps5_catalog import bounded_bytes
    result = {}
    total = 0
    root = Path(root)
    if root.is_symlink() or root.is_junction():
        raise TransferError('linked catalog root refused')
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            item = Path(directory) / name
            if item.is_symlink() or item.is_junction():
                raise TransferError('linked catalog path refused')
        for name in files:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not delta.PATH.fullmatch(relative):
                continue
            raw = bounded_bytes(path, (16 if relative == 'catalog.js' else 8) * 1024 * 1024)
            total += len(raw)
            if total > delta.MAX_TOTAL or len(result) >= 20000:
                raise TransferError('catalog snapshot exceeds aggregate limits')
            result[relative] = raw
    if 'catalog.js' not in result:
        raise TransferError('catalog.js missing')
    return result


def _blob_matches(blob, expected_sha):
    oid = hashlib.sha1(b'blob ' + str(len(blob)).encode() + b'\0' + blob).hexdigest()
    if oid == expected_sha:
        return True
    # Git checkouts can convert LF to CRLF. Accept only this exact
    # reversible text conversion when it matches the official blob.
    canonical = blob.replace(b'\r\n', b'\n')
    oid = hashlib.sha1(b'blob ' + str(len(canonical)).encode() + b'\0' + canonical).hexdigest()
    return oid == expected_sha


def verify_search(stage):
    from ps5_catalog import ROOT
    cli = ROOT / 'repos/ps5-companion/target/release/ps5-companion.exe'
    if not cli.is_file():
        raise TransferError('release CLI required to validate staged search')
    for query in ('Resident Evil', 'PRAGMATA'):
        try:
            check = subprocess.run([str(cli), 'search', query, '--catalog-dir', str(stage)], capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransferError('staged catalog search could not be completed') from exc
        if check.returncode:
            raise TransferError('staged catalog search validation failed')


def _validate_feed(feed):
    if not isinstance(feed, dict):
        raise TransferError('delta must be an object')
    if type(feed.get('format')) is not int or feed['format'] != 1:
        raise TransferError('unsupported delta format')
    base = feed.get('base')
    if not isinstance(base, str) or not SHA.fullmatch(base):
        raise TransferError('invalid delta base identity')
    generated = feed.get('generated')
    if not isinstance(generated, str) or len(generated) > 32 or not GENERATED.fullmatch(generated):
        raise TransferError('invalid delta generation timestamp')
    try:
        datetime.fromisoformat(generated.replace('Z', '+00:00'))
    except ValueError as exc:
        raise TransferError('invalid delta generation timestamp') from exc
    # No `version` field is required or expected: BlackBox updates carry
    # none by design. materialize() deep-validates the change maps.
    if not isinstance(feed.get('games'), list) or len(feed['games']) > 10000:
        raise TransferError('invalid game changes')
    if not isinstance(feed.get('removed'), list) or len(feed['removed']) > 10000:
        raise TransferError('invalid title removals')
    for folder in ('releases', 'pages'):
        if not isinstance(feed.get(folder), dict) or len(feed[folder]) > 10000:
            raise TransferError('invalid delta file map')
    return base, generated


def _normalize_feed(feed):
    """Exclude multi-URL bundle records the single-URL model cannot hold.

    Returns the number of excluded records. The feed dict is updated in
    place; everything else is left for materialize() to validate.
    """
    dropped = 0
    for records in feed['releases'].values():
        if not isinstance(records, list):
            continue
        kept = []
        for record in records:
            if isinstance(record, dict) and any(
                    isinstance(record.get(field), str) and ('\r' in record[field] or '\n' in record[field])
                    for field in ('url', 'browserUrl')):
                dropped += 1
                continue
            kept.append(record)
        records[:] = kept
    return dropped


def refresh(blackbox_data, cache, *, verify=verify_search):
    import ps5_catalog as c
    directory = Path(cache) / STORE
    if directory.is_symlink() or directory.is_junction():
        raise TransferError('linked cache directory refused')
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / '.refresh.lock'
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise TransferError('BlackBox refresh lock exists; inspect owner') from exc
    os.close(fd)
    try:
        head = delta.mapping(c.fetch(f'https://api.github.com/repos/{REPO}/commits/catalog', 1024 * 1024)).get('sha')
        if not isinstance(head, str) or not SHA.fullmatch(head):
            raise TransferError('invalid immutable feed commit')
        raw = c.fetch(f'https://raw.githubusercontent.com/{REPO}/{head}/catalog-update.json', MAX_FEED)
        feed = delta.parse(raw)
        base, generated = _validate_feed(feed)
        tree = delta.mapping(c.fetch(f'https://api.github.com/repos/{REPO}/git/trees/{base}?recursive=1'))
        if tree.get('truncated') is not False or not isinstance(tree.get('sha'), str) or not SHA.fullmatch(tree['sha']) or not isinstance(tree.get('tree'), list):
            raise TransferError('incomplete base tree')
        expected = {}
        for item in tree['tree']:
            if not isinstance(item, dict):
                raise TransferError('invalid base tree entry')
            path = item.get('path', '')
            if not isinstance(path, str) or not path.startswith(DATA_PREFIX):
                continue
            relative = path[len(DATA_PREFIX):]
            if not delta.PATH.fullmatch(relative):
                continue
            if item.get('type') != 'blob' or item.get('mode') != '100644' or relative in expected:
                raise TransferError('unsupported base metadata path')
            expected[relative] = item.get('sha')
        if 'catalog.js' not in expected:
            raise TransferError('base tree contains no catalog')
        original = bb_inventory(blackbox_data)
        if set(original) != set(expected):
            raise TransferError('checkout catalog does not match the delta base file set; preserve local edits')
        for path, blob in original.items():
            if not _blob_matches(blob, expected[path]):
                raise TransferError('checkout catalog differs from delta base; preserve local edits')
        base_hashes = delta.hashes(original)
        dropped = _normalize_feed(feed)
        result = delta.materialize(original, feed)
        manifest = delta.hashes(result)
        identity = hashlib.sha256(json.dumps({'feed': head, 'base': base, 'files': manifest}, sort_keys=True).encode()).hexdigest()
        destination = directory / identity
        receipt = {'schema_version': 1, 'feed_commit': head, 'base_commit': base, 'generated': generated, 'base_files': base_hashes, 'files': manifest, 'feed_sha256': hashlib.sha256(raw).hexdigest()}
        if destination.is_symlink() or destination.is_junction():
            raise TransferError('linked snapshot refused')
        if destination.exists():
            if delta.hashes(bb_inventory(destination / 'data')) != manifest or delta.mapping(c.bounded_bytes(destination / 'snapshot.json', 8 * 1024 * 1024)) != receipt:
                raise TransferError('immutable delta snapshot changed')
        else:
            stage = Path(tempfile.mkdtemp(prefix='stage-', dir=directory))
            data = stage / 'data'; data.mkdir()
            for name, blob in result.items():
                target = data / name; target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(blob)
            verify(data)
            _atomic_json(stage / 'snapshot.json', receipt)
            if stage.resolve().parent != directory.resolve() or destination.resolve().parent != directory.resolve():
                raise TransferError('snapshot move escaped cache directory')
            os.rename(stage, destination)
        if delta.hashes(bb_inventory(blackbox_data)) != base_hashes:
            raise TransferError('checkout changed during refresh; snapshot not published')
        snapshot = (destination / 'snapshot.json').read_bytes()
        pointer = {'schema_version': 1, 'snapshot': identity, 'sha256': hashlib.sha256(snapshot).hexdigest()}
        current = directory / 'current.json'
        if current.exists() and delta.mapping(c.bounded_bytes(current, 4096)) != pointer:
            _atomic_json(directory / 'previous.json', delta.mapping(c.bounded_bytes(current, 4096)))
        _atomic_json(current, pointer)
        return {'store': STORE, 'feed_commit': head, 'base_commit': base, 'generated': generated, 'snapshot': str(destination / 'data'), 'changed_entries': len(feed['games']), 'removed_entries': len(feed['removed']), 'dropped_records': dropped}
    finally:
        lock.unlink(missing_ok=True)


def select(blackbox_data, cache):
    import ps5_catalog as c
    directory = Path(cache) / STORE
    if directory.is_symlink() or directory.is_junction():
        raise TransferError('linked cache directory refused')
    pointer = directory / 'current.json'
    if not pointer.exists():
        return Path(blackbox_data)
    info = delta.mapping(c.bounded_bytes(pointer, 4096))
    name = info.get('snapshot')
    if info.get('schema_version') != 1:
        raise TransferError('unsupported delta pointer version')
    if not isinstance(name, str) or not re.fullmatch('[a-f0-9]{64}', name):
        raise TransferError('invalid delta snapshot pointer')
    root = directory / name
    raw = c.bounded_bytes(root / 'snapshot.json', 8 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != info.get('sha256'):
        raise TransferError('delta snapshot receipt changed')
    snapshot = delta.mapping(raw)
    if snapshot.get('schema_version') != 1:
        raise TransferError('unsupported delta snapshot version')
    if delta.hashes(bb_inventory(blackbox_data)) != snapshot.get('base_files'):
        raise TransferError('local catalog changed since delta publication; refresh BlackBox metadata first')
    blobs = bb_inventory(root / 'data')
    if delta.hashes(blobs) != snapshot.get('files'):
        raise TransferError('delta snapshot changed')
    delta.validate(blobs)
    return root / 'data'
