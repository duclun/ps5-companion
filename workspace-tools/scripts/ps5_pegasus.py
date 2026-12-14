"""Pegasus DLPS catalog adapter (issue #12): converts the inert
Pegasus `packages[]` JSON document into Phase 1 listing records for the
existing candidate/review/publication workflow.

The conversion is deliberately conservative - it parses only the
bounded, observed label/description grammar of the December 2026 DLPS
document (schema evidence in deployment/pegasus-adapter.md):

- identity comes only from the declared title ID (PPSA/CUSA + 5
  digits); titles and array positions are never identity;
- a link's region/kind come from its own label tokens, with the
  package description's `Region:` line as a region fallback only;
- kinds map to the canonical base/update/dlc/bundle; BackPort variants
  and unclassifiable labels are quarantined, never defaulted;
- non-base records declare `requires` only when the base title is the
  package itself (in-package update/DLC/bundle links of a game
  package); DLC-category packages cannot declare their base game, so
  their groups are quarantined rather than guessed;
- URLs are preserved exactly; nothing is followed, fetched or
  executed - downloadSource is never used as a provider or a target.

Quarantined packages/links are counted and reported; the discovery
runner treats any quarantine as deletion-uncertainty, so a partly
invalid document can never produce tombstones.
"""

import hashlib
import re
from urllib.parse import unquote, urlparse

REGIONS = ('USA', 'EUR', 'JPN', 'ASIA', 'HK', 'KOR')
TITLE_ID = re.compile(r'(?:PPSA|CUSA)\d{5}\Z')
CHUNK = 32  # the canonical hard cap on sources per record
_FORMATS = {'zip', 'rar', '7z', 'pkg', 'exfat', 'iso'}

_PART = re.compile(r'\s+part\s*(\d+)\s*$', re.IGNORECASE)
_VERSION_PAREN = re.compile(r'\(v(\d+\.\d+\.\d+)\)')
_UPDATE_VERSION = re.compile(r'\bUpdate\s+(\d+\.\d+(?:\.\d+)?)')
_FIRMWARE = re.compile(r'(\d{1,2})\.xx')
_DESC_REGION = re.compile(r'Region:\s*(USA|EUR|JPN|ASIA|HK|KOR)\b')


class SchemaError(ValueError):
    """The document does not match the supported Pegasus schema."""


def parse_label(name):
    """Parse one download-link label into bounded claims. Returns a
    dict with region/kind/provider/version/max_firmware/volume keys
    (any may be None) plus 'unsupported' for recognized-but-unmappable
    variants such as BackPort releases."""
    out = {'region': None, 'kind': None, 'provider': None, 'version': None,
           'max_firmware': None, 'volume': None, 'unsupported': None,
           'format_hint': None}
    if not isinstance(name, str) or not name.strip():
        return out
    head = name.strip()
    part = _PART.search(head)
    if part:
        out['volume'] = int(part.group(1))
        head = head[:part.start()].rstrip()
    if ' - ' in head:
        head, provider = head.rsplit(' - ', 1)
        provider = provider.strip()
        if provider and len(provider) <= 100:
            out['provider'] = provider
    tokens = head.split()
    if '(exfat)' in head.lower() or any(token.lower() == 'exfat' for token in tokens):
        out['format_hint'] = 'exfat'
    tokens = [token for token in tokens if token.lower() != 'exfat']
    if len(tokens) >= 2 and tokens[0] == 'Release' and tokens[1].isdigit():
        tokens = tokens[2:]
    if tokens and tokens[0] in REGIONS:
        out['region'] = tokens.pop(0)
    for token in list(tokens):
        firmware = _FIRMWARE.fullmatch(token)
        if firmware:
            out['max_firmware'] = f'{firmware.group(1)}.xx'
            tokens.remove(token)
            break
    if any(token.lower().startswith('backport') for token in tokens):
        out['unsupported'] = 'backport variant has no canonical kind'
        return out
    # One bounded grammar for every kind claim: tokens count only
    # OUTSIDE descriptive parentheticals, plus the two explicit marker
    # exceptions `(DLC)` and `(Bundle DLCs)`. More than one distinct
    # claim is a conflict, never a silent choice.
    bare = re.sub(r'\([^)]*\)', ' ', head)
    version = _VERSION_PAREN.search(head)
    if version:
        out['version'] = version.group(1)
    update = _UPDATE_VERSION.search(bare)
    if update:
        out['version'] = update.group(1)
    for token in bare.split():
        if re.fullmatch(r'\d+\.\d+(?:\.\d+)?', token) and out['version'] is None:
            out['version'] = token
    claims = set()
    if re.search(r'\bBase\b', bare) or re.search(r'\bGame\b', bare):
        claims.add('base')
    if re.search(r'\bUpdate\b', bare):
        claims.add('update')
    if re.search(r'\bDLCs?\b', bare):
        claims.add('dlc')
    if re.search(r'\bBundle\b', bare):
        claims.add('bundle')
    # The two explicit markers refine a bare base claim (a game offered
    # as its DLC/bundle variant); they conflict with anything else.
    markers = set()
    if '(DLC)' in head:
        markers.add('dlc')
    if '(Bundle DLCs)' in head:
        markers.add('bundle')
    if markers:
        if len(markers) == 1 and claims <= markers | {'base'}:
            out['kind'] = markers.pop()
            return out
        out['unsupported'] = 'conflicting kind claims in link label'
        return out
    if len(claims) > 1:
        out['unsupported'] = 'conflicting kind claims in link label'
        return out
    if claims:
        out['kind'] = claims.pop()
    if out['provider'] is None and len(tokens) == 1 and out['kind'] is None \
            and out['region'] is None:
        # A bare provider name ('Vikingfile') is the whole label.
        out['provider'] = tokens[0]
    return out


def link_identity(title_id, url):
    """Deterministic link identity from declared values only (package
    title ID + the exact URL) - never from array position."""
    return 'sha256:' + hashlib.sha256(f'{title_id}\n{url}'.encode()).hexdigest()


def _contribution(link, label, package):
    url = link.get('url')
    if not isinstance(url, str):
        return None, 'link URL missing'
    try:
        parsed = urlparse(url)
    except ValueError:
        return None, 'link URL is malformed'
    if parsed.scheme != 'https' or not parsed.hostname:
        return None, 'link URL is not an absolute HTTPS URL'
    segments = [segment for segment in parsed.path.split('/') if segment]
    filename = unquote(segments[-1]) if segments else ''
    if not filename and parsed.query and re.fullmatch(r'[A-Za-z0-9_-]+', parsed.query):
        # Some hosts (1fichier) carry the file token in the query alone.
        filename = parsed.query
    if not filename or any(c in filename for c in '/\\:') or len(filename) > 250:
        return None, 'link URL has no safe filename'
    extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    fmt = extension if extension in _FORMATS else (label['format_hint'] or 'unknown')
    contribution = {'provider': label['provider'] or parsed.hostname,
                    'url': url, 'filename': filename, 'format': fmt}
    if label['format_hint']:
        # The exFAT claim describes the content layout, not the outer
        # archive format; it rides the separate canonical field so an
        # exFAT variant can never dedup-collapse into a plain one.
        contribution['content_format'] = label['format_hint']
    if label['version']:
        contribution['version'] = label['version']
    if label['max_firmware']:
        contribution['max_firmware'] = label['max_firmware']
    if label['volume'] is not None:
        contribution['volume'] = label['volume']
    return contribution, None


def record_id(title_id, region, kind):
    """Stable record identity from declared values only: the package
    title ID plus its classified group. Metadata edits and link
    reordering do not move it; duplicate packages share it and are
    preserved as multimap history by the discovery layer."""
    return f'pegasus:{title_id}:{region}:{kind}'


def parse_package(package):
    """One package -> (records, quarantines, evidence). A quarantine is
    a dict with the declared title_id (when readable), the scope
    ('package' or 'link'), a plain reason and, for links, the stable
    link identity; quarantined content yields no records. Evidence
    maps each emitted record ID to its originating links (identity,
    exact label and URL) so review can explain every conversion."""
    quarantines = []
    evidence = {}
    if not isinstance(package, dict):
        return [], [{'title_id': None, 'scope': 'package', 'reason': 'package is not an object'}], {}
    title_id = package.get('titleId')
    if not isinstance(title_id, str) or not TITLE_ID.fullmatch(title_id):
        return [], [{'title_id': title_id if isinstance(title_id, str) else None,
                     'scope': 'package', 'reason': 'unsupported title identity'}], {}
    category = package.get('category')
    if category not in ('game', 'dlc'):
        return [], [{'title_id': title_id, 'scope': 'package',
                     'reason': f'unsupported category {category!r}'}], {}
    title = package.get('title')
    if not isinstance(title, str) or not title.strip():
        return [], [{'title_id': title_id, 'scope': 'package', 'reason': 'package title missing'}], {}
    links = package.get('downloadLinks')
    if not isinstance(links, list) or not links:
        return [], [{'title_id': title_id, 'scope': 'package', 'reason': 'package has no links'}], {}
    description = package.get('description')
    desc_region = None
    if isinstance(description, str):
        match = _DESC_REGION.search(description)
        if match:
            desc_region = match.group(1)
    groups = {}
    for link in links:
        if not isinstance(link, dict):
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': 'link is not an object'})
            continue
        label = parse_label(link.get('name'))
        if label['unsupported']:
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': label['unsupported']})
            continue
        if label['kind'] is None:
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': 'link label has no classifiable kind'})
            continue
        region = label['region'] or desc_region
        if region is None:
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': 'link region is not declared'})
            continue
        if category == 'dlc' and label['kind'] == 'base':
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': 'DLC-category package with base-game links is ambiguous'})
            continue
        if category == 'dlc':
            quarantines.append({'title_id': title_id, 'scope': 'link',
                                'reason': 'DLC base title is not declared by the package'})
            continue
        contribution, problem = _contribution(link, label, package)
        if problem:
            held = {'title_id': title_id, 'scope': 'link', 'reason': problem}
            if isinstance(link.get('url'), str):
                held['link_id'] = link_identity(title_id, link['url'])
            quarantines.append(held)
            continue
        groups.setdefault((region, label['kind']), []).append(contribution)
        rid = record_id(title_id, region, label['kind'])
        evidence.setdefault(rid, []).append(
            {'link_id': link_identity(title_id, link['url']),
             'label': link.get('name'), 'url': link['url']})
    records = []
    for (region, kind), contributions in sorted(groups.items()):
        for start in range(0, len(contributions), CHUNK):
            record = {'id': record_id(title_id, region, kind),
                      'title_id': title_id, 'title': title, 'region': region,
                      'kind': kind, 'sources': contributions[start:start + CHUNK]}
            if kind != 'base':
                record['requires'] = {'title_id': title_id, 'region': region}
            records.append(record)
    return records, quarantines, evidence


def parse_document(document):
    """A whole DLPS document -> (records, quarantines, evidence). Schema drift
    raises SchemaError; the caller refuses the run rather than guessing."""
    if not isinstance(document, dict):
        raise SchemaError('document is not an object')
    if document.get('name') != 'DLPSGame' or document.get('version') != 1:
        raise SchemaError('unsupported catalog name/version (schema drift)')
    packages = document.get('packages')
    if not isinstance(packages, list):
        raise SchemaError('packages is not a list')
    records, quarantines, evidence = [], [], {}
    for package in packages:
        parsed, held, links = parse_package(package)
        records.extend(parsed)
        quarantines.extend(held)
        for rid, entries in links.items():
            evidence.setdefault(rid, []).extend(entries)
    return records, quarantines, evidence
