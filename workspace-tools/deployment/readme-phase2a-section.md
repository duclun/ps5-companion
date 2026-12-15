
### Discovery and enrichment (issue #7, Phase 2A)

Phase 2A adds bounded discovery infrastructure on top of the Phase 1
inbox - no new catalog store, downloader, review queue, or publisher. A
registry source with adapter `feed-json` may carry a versioned
`discovery` policy: approved HTTPS origins (host + path prefix), allowed
metadata media types (JSON only), deletion semantics
(`tombstone-on-complete` or `none`), and budgets. Defaults are the
issue's: at most 50 requests, 10 listing pages, 120 seconds, 8 MiB per
response, 32 MiB per run, 1 request/second per origin, 2 retries per
request. Registry validation enforces hard caps (200 requests, 50 pages,
600 seconds, 32 MiB per response, 128 MiB total, 5 retries) so a registry
edit cannot silently widen a crawl; sources may only be stricter without
a documented cap change. Discovery is disabled per source by default,
and **no live source is approved or activated by Phase 2A** - everything
is exercised against fixtures and a loopback test server.

```powershell
python scripts/ps5_catalog.py local discover <source-id> [--dry-run] [--resume]
python scripts/ps5_catalog.py local discover-status [source-id]
python scripts/ps5_catalog.py local discover-cancel <source-id>
python scripts/ps5_catalog.py local enrich .\enrichment.json [--source <id>]
python scripts/ps5_catalog.py local enrich-apply
```

The runner (`ps5_discovery.py`) re-validates every URL against the
policy origins - including every redirect hop - refuses credentialed or
fragmented URLs, rate-limits per origin, retries transient failures
inside the same run budget, and accounts response sizes *after*
decompression. Conditional requests use the per-source cache
(`discovery/<source-id>/cache/`, ETag/Last-Modified validators plus exact
body hashes); a 304 reuses the cached body but never counts as new
evidence by itself. Each page's records go through the exact Phase 1
import path (page body hash = retrieval provenance) into the candidate
inbox, the source-record-ID multimap
(`discovery/<source-id>/records.json`) keeps stable-ID collisions as
multiple content hashes/identities instead of merging them, and only
then does the durable checkpoint advance - an interrupted run resumes
without skipping or duplicating records. A run that ends incomplete,
cancelled, or failed (budget exhaustion, a bad page, an unsupported
media type) preserves last-good and produces **no** tombstones;
tombstones arise only after a demonstrably complete traversal, stay
scoped to the discovering source, and remain approval-gated candidates.
A traversal in which any record was quarantined (present but invalid)
also produces no tombstones: the summary reports
`deletion_uncertain: true`, and that uncertainty is carried in the
checkpoint across resumes.
Dry-run validates pages and reports counts without persisting
candidates, cache, checkpoints, or run evidence. Discovery never
follows game-file or provider links - listing `next` URLs are the only
traversal. Run summaries land in `discovery/<source-id>/runs.json`.

The enrichment seam is offline: an `enrichment-json` source submits
field-level evidence (`enrich`), stored in `enrichment.json`. An entry
with a title ID resolves only when it matches exactly one published
identity (region/kind narrow when present); ambiguous or unmatched
entries stay unresolved. A name-only entry is recorded as a name-match
hint and is **never** equated with a title ID, even when exactly one
published title bears that name. `enrich-apply` turns resolved,
still-differing evidence into ordinary fields-only candidates with the
enrichment source as provenance; manual overrides are untouched and
still win at publish.

Deployment note: Phase 2A ships as `scripts/ps5_discovery.py` plus the
registry/import changes in `ps5_local_catalog.py`. Deploy by copying the
module files and refreshing `snapshot-sha256.json`; never overwrite a
newer locally deployed adapter with an older merged copy - reconcile
local adapter changes explicitly first.

#### Source proposals (for a later policy decision - NOT approved)

- **Pegasus** - the Pegasus DL ecosystem (github.com/pegasus-ps5/
  pegasus-dl) consumes user-added catalog sources; community catalogs
  circulate as JSON documents (a "Pegasus-DL" catalog format) and
  Overdrive's catalog imported on the order of 960 games from Pegasus
  and SuperPSX combined. Proposal: a `feed-json` adapter over one
  *pinned* catalog JSON URL once a canonical publisher/origin is
  chosen. Open questions: which catalog origin is authoritative,
  whether its records carry stable title IDs (vs names), update
  cadence, and size - the budget defaults may need a page/size review
  against the real document. Not activated.
- **SuperPSX** - superpsx.com is an HTML listing site (per-game pages
  with format/size/region text and mirror links), Cloudflare-fronted,
  with no known public API or feed; Overdrive maintains a scraper for
  its frontend. Proposal: defer until an HTML listing adapter is in
  scope for a phase - Phase 2A's JSON-only media policy cannot read it,
  and bot protection makes naive fetching unreliable. Stable IDs appear
  to be URL slugs, not title IDs, so identity mapping would lean on the
  enrichment seam's conservative rules. Not activated.
