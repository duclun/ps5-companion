# Pegasus DLPS adapter (`pegasus-json`, issue #12)

Converts the Pegasus DLPS catalog document into Phase 1 listing
records inside the existing Phase 2A discovery framework (bounded
transport, cache, checkpoints, candidate inbox, overrides, immutable
publication). No parallel store, no downloader: the adapter never
follows `downloadSource`, provider pages or artifact URLs, and never
executes document content.

## Supported schema (observed)

Evidence: bounded metadata-only retrievals of
`https://pegasus-dl.dev/catalogs/dlps.json` on 2026-12-14 (proposal
check 13:13Z and adapter check 14:49Z) returned a byte-identical
document: 6,354,911 bytes, SHA-256
`4eafb11420ceea4b9240c072d772182d5c9128b767cfa66e1e697635b679bd82`,
2,146 packages, content type `application/json; charset=utf-8`, no
ETag/Last-Modified (full refetch each run; body hash is the change
signal).

Document: `{name: "DLPSGame", version: 1, packages: [...]}` - any
other name/version is schema drift and refuses the run. Package keys:
`titleId`, `title`, `createdAt`, `category` (`game`|`dlc`),
`posterUrl`, `originalPosterUrl`, `description`, `downloadSource`,
`downloadLinks: [{name, url}]`, sometimes `version`. All observed
title IDs are PPSA (PS5); CUSA (PS4) is accepted by the same rule.

## Conversion rules (bounded and conservative)

- Identity is the declared title ID only (`PPSA`/`CUSA` + 5 digits).
  Anything else quarantines the package.
- Per link, the label grammar observed in the document is parsed for:
  region token (`USA|EUR|JPN|ASIA|HK|KOR`, leading), firmware family
  (`12.xx` -> `max_firmware` claim), kind, game version
  (`(v01.000.000)`, `Update 01.003`, or a bare `01.005` token),
  provider (the trailing ` - X` segment, else the URL host) and
  multipart volume (trailing `part N`). One bounded grammar governs
  kind: tokens count only OUTSIDE descriptive parentheticals, plus
  the two explicit markers `(DLC)` and `(Bundle DLCs)`, which refine a
  bare base claim (a game offered as its DLC/bundle variant) and
  conflict with anything else. Two distinct kind claims quarantine
  the link; descriptive text such as "(Base Game)" or "(Deluxe
  Edition and Preorder DLC)" is never a kind token. The description's
  `Region: X` line is a fallback for links with no region token.
- An `exFAT` claim (label token or `(exFAT)` marker) describes the
  content layout, so it lands in the canonical `content_format`
  field, separate from the outer archive `format`; the two variants
  of one artifact therefore never dedup-collapse.
- Every emitted record carries a stable ID
  (`pegasus:<titleId>:<region>:<kind>`) from declared values only;
  the discovery layer persists per-record link evidence under the
  source's state directory as a bounded claim history: each stable
  link identity (hash of title ID + exact URL) keeps every distinct
  label/URL claim with first/last run and retrieval references, so a
  changed label at the same URL never erases the earlier claim, and
  an unchanged refresh only advances last-seen. The store is bounded
  on every dimension - 5,000 link identities counted across all
  record groups, 10 claims per link, 8 retrieval references per
  claim, 4 MiB serialized - with explicit recency-based retention:
  the least-recently-observed links are evicted first. Per-item
  quarantine reasons persist alongside, carrying the same link
  identity for every classification branch.
- Records group by (region, kind) and chunk at the canonical
  32-sources-per-record cap (same-identity records in one import merge
  into one candidate, as Phase 1 already defines). Non-base records
  declare `requires` = the package's own title ID for in-package
  update/DLC/bundle links of a game package.
- Contribution format comes from the URL filename extension
  (zip/rar/7z/pkg/exfat/iso), an `exFAT` label marker, or the explicit
  value `unknown`. Filename is the URL's last path segment, or the
  bare query token for hosts that carry it there (1fichier).
- The package-level `version` field is **not** mapped: observed values
  mix game-version and firmware shapes, so claiming either would be a
  guess. `downloadSource` is never used (it is a page to visit, not a
  provider claim).

## Quarantine (reviewable, deletion-blocking)

Quarantined content yields no records and counts as rejected, which
blocks tombstone inference for the whole run:

- BackPort-labeled links (4,629 in the observed document): a real
  variant with no canonical kind - not silently folded into base.
- DLC-category packages: base-kind links are ambiguous there, and
  dlc/bundle groups cannot declare their base game (the package does
  not name it), so all their links quarantine (93 observed).
- Links with no classifiable kind, no declared region (label or
  description), a non-HTTPS URL, or no safe filename (affiliate
  multi-parameter queries, malformed URLs; 93 observed).
- Packages with an unsupported title identity or category.

Observed conversion of the live document: **2,710 records, 5,134
quarantined links** (90% BackPort). Because a quarantine exists in
every realistic run today, `tombstone-on-complete` will not infer
deletions until the BackPort question is decided - that is the
intended conservative behavior, not a defect.

## Limits

The example policy (disabled) is in `pegasus-dlps.example.json`:
2 requests including retries, 1 page, 300 s, 8 MiB/response,
16 MiB total, 2 s origin interval; canonical import <=5,000 records /
<=16 MiB within the existing hard caps. The observed document
(2,710 canonical records) fits without batching; if a future document
outgrows the import cap the import refuses whole rather than
publishing a partial traversal.
