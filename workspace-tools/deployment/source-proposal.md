# First independent metadata source - proposal (issue #9)

No source is approved or activated by this document. It recommends ONE
first source and states the exact owner decision required. Evidence was
gathered 2026-12-14 by bounded public documentation/metadata inspection
only - no linked game files were fetched or probed.

## Recommendation: the Pegasus DLPS catalog

**Origin (verified):** `https://pegasus-dl.dev/catalogs/dlps.json`

Pegasus DL is a PS5 downloader app whose catalog sources are public and
enumerated in its repository
(`github.com/pegasus-ps5/pegasus-dl`, `catalogs/default-sources.json`,
schemaVersion 1, revision 4). Six default catalogs are hosted or
referenced; DLPS is the largest games catalog among them and the one
inspected in depth.

### Verified facts (bounded retrieval evidence, 2026-12-14)

One metadata-only GET of the catalog document itself (no linked game
files requested), 2026-12-14T13:13:46Z: **6,354,911 bytes**, SHA-256
`4eafb11420ceea4b9240c072d772182d5c9128b767cfa66e1e697635b679bd82`,
`application/json; charset=utf-8`, **2,146 packages**. A HEAD request
returned no `ETag` and no `Last-Modified`, so conditional requests
cannot be relied on - every run refetches the full ~6.1 MiB, which the
budgets below absorb.

- Shape: one JSON document `{name: "DLPSGame", version: 1, packages: [...]}`,
  single URL - **no pagination**.
- Records carry a **real title ID** (`titleId`, e.g. `PPSA30814`), `title`,
  `createdAt` (ISO-8601, newest first), `category` (`"game"` observed;
  DLC packages exist per the source description), `posterUrl`,
  `description` (free text containing `Region: EUR|USA|JPN`, firmware
  notes and contributor credits), `downloadSource` (the provider's page
  on `dlpsgame.com`) and `downloadLinks: [{name, url}]` where the link
  **name encodes region, kind and provider** (e.g. `"EUR Base -
  Akirabox"`, `"EUR 12.xx Game (v01.000.000) (DLC) - Rootz part 1"`).
- Size: 6.1 MiB **fits the Phase 2A default per-response cap (8 MiB)** -
  no budget exception is needed (an earlier line-count estimate of
  15-25 MB was wrong; the measured byte count supersedes it).

### Unknowns / gaps vs the canonical model

- No explicit region, kind, version, size or digest fields: region and
  kind must be parsed from link names + description (heuristic, with
  quarantine on disagreement); sizes/digests are absent, so
  contributions would carry provider + URL evidence only - availability
  stays `unverified`, integrity `unverified`, by design.
- No documented ETag/Last-Modified or delta feed; change detection is a
  full-document conditional request if the server honors it (unverified).
- `createdAt` batches suggest bulk imports; per-record provenance is the
  catalog itself, contributor names are free text.
- The same title ID can appear in several Pegasus catalogs (DLPS, PFS,
  Pippo, ZER0) with different providers - cross-catalog dedup/conflict
  handling already exists in Phase 1 semantics, but enabling more than
  one catalog is a later decision.

### Required adapter work (not in Phase 2A scope as merged)

A new `pegasus-json` discovery adapter variant: parse `packages[]`,
derive (platform ps5, titleId, region, kind) per download-link group,
map `category` + link-name kind onto base/update/dlc, and emit one
canonical record per (titleId, region, kind) with one contribution per
link. Estimated effort: one focused PR, ~1-2 days including fixtures
built from a trimmed real document (metadata only).

### Proposed policy (for the owner decision; config example is disabled)

- Allowlist: host `pegasus-dl.dev`, path prefix `/catalogs/dlps.json` only.
- Media types: `application/json`. Schema: packages/titleId required.
- Budgets: **2 requests** (the initial fetch plus the one permitted
  retry - the runner counts retries against the request budget, so
  max_requests=1 would make the retry unspendable), 1 page, 300 s,
  8 MiB response / 16 MiB total (defaults; the measured 6.1 MiB
  document fits), min interval 2 s, 1 retry.
- Import limits: the import path enforces a per-source policy
  (defaults 1,000 records / 4 MiB; hard caps 10,000 records / 16 MiB).
  The adapter's canonical output is a new document (no poster or
  description bulk), and the source policy would set max_records 5000
  and max_bytes 16 MiB - inside the hard caps - to cover the 2,146
  packages expanding into per-(region, kind) records. If a future
  document ever exceeded even the caps, the adapter must batch the
  run's records into multiple within-cap imports and evaluate
  tombstones only after the complete batch set has landed; a partial
  batch set is an incomplete run and tombstones nothing.
- Deletion: `tombstone-on-complete` - the document is the complete
  listing, so a fully parsed traversal is a complete traversal; any
  parse failure makes the run incomplete and tombstones nothing.
- Cache/checkpoint: standard Phase 2A; the origin serves no ETag or
  Last-Modified (verified), so the body hash is the change signal.
- Secrets: none - the URL is public and carries no credentials; link
  URLs are stored as identity and redacted in reports by the existing
  rules.

## Alternatives assessed

- **SuperPSX** (`superpsx.com`): HTML listing site behind Cloudflare,
  no public API/feed found; identifiers are URL slugs, not title IDs.
  Would need an HTML listing adapter (new scope), fragile parsing, and
  name-based identity that Phase 1 deliberately treats as hints only.
  **Defer.**
- **evoX-CoreOS catalog** (`raw.githubusercontent.com/nexgen999/
  evoX-CoreOS/.../catalog.json`, also a Pegasus default source):
  GitHub-hosted JSON in the same packages format, homebrew/utilities
  only, much smaller. Lower value, lower risk; a reasonable *pilot* if
  the owner wants to validate the pegasus-json adapter on a small
  document before the 20 MB DLPS one.
- Other Pegasus catalogs (PFS, Pippo, ZER0, Padrino): same format and
  host pattern; enable later, one at a time, after DLPS proves out.

## Owner decision needed

1. Approve `pegasus-json` adapter work (one PR, fixtures only), and
2. approve the DLPS policy above for activation after that PR is
   reviewed - or choose the evoX pilot first.

Until then the example configuration in
`pegasus-dlps.example.json` stays `enabled: false` and no code path
fetches any of these origins.
