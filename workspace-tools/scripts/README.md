# Search and download wrappers

## Multiple storefront catalogs

`ps5-search` and `ps5-download` now combine the local Overdrive catalog with
cached BlackBox and Orbit snapshots. The original Overdrive checkout is never
modified by this adapter. Search/build are offline; refreshing catalogs is explicit:

```powershell
.\ps5-catalog refresh all
.\ps5-catalog refresh blackbox
.\ps5-catalog refresh orbit
.\ps5-search "outer wild"
.\ps5-download PPSA08102 -List
```

Search groups by exact title ID and preserves PS4/PS5 editions separately. It shows
catalog origins. Source options show their storefront, actual artifact ID, region
and explicitly supplied firmware bounds. Unknown firmware stays unknown; a catalog
label is not a compatibility test. Exact semantic source duplicates merge while
retaining every source origin. Distinct formats/versions/IDs remain separate.
Storefront commits, original release IDs, checksums and timestamps remain in cache
and download receipts. Rust source plans retain imported provenance as well.

Metadata refresh resolves official GitHub main to an immutable commit, fetches
bounded metadata without redirects and publishes each storefront independently.
Immutable snapshots, hashed pointers and previous pointers live under
`cache/storefronts`; failed refreshes retain the last usable snapshot. Rejected
records are recorded in the snapshot. Combined snapshots use content-addressed
directories and recheck Overdrive inputs to refuse a concurrent mixed snapshot.
Concurrent refreshes of the same store are refused. No game links are probed during
refresh or search. The base-game adapter excludes Orbit add-ons. PKGs and known
password-protected archives are excluded from the current pipeline's candidates.

BlackBox uses public schema-1 JSON catalogs. Orbit uses its official v8 authenticated
AES-256-GCM envelope. Its released GPL source documents the distributed catalog key
as scraping resistance, not account authentication. Our reader parses the published
header and authenticates the entire envelope; it never executes upstream tools.
No user account secrets are required or stored. A shared-key catalog checksum/tag
does not independently authenticate the game publisher.

For a fresh workspace, install the Orbit refresh dependency in an isolated environment:

```powershell
python.exe -m venv .tools/catalog-python
.tools/catalog-python/Scripts/python.exe -m pip install -r scripts/requirements-catalog.txt
```

Obtain `backend/catalog_key.h` from the Store source archive inside the official
Orbit release source bundle (v1.5.0 was inspected). Verify the source archive against
that bundle's `SOURCE-SHA256SUMS`; copy only the header to
`cache/storefronts/orbit/catalog_key.h`. The inspected header's SHA-256 is
`1eada22bfa7ee24369d68a4ccda7eaa960ceabe1d42efe48d8dad317e72d4e5a`.
The wrapper prefers the catalog virtual environment. A key/envelope generation
change fails closed and requires inspecting the corresponding new official source.
Catalog data, the public header, source archives and virtual environment are runtime
files, not committed. `--orbit-key-header` is also available on the Python refresh command.

Our download/extraction/PS5Upload stages remain in charge. This integration installs
neither storefront app nor its receiver. Source-specific expected SHA-256 values,
when present, are now enforced by the checked downloader. Existing installer/HTML,
range/entity, title, archive traversal, staged upload and no-overwrite guards remain.
These are metadata/adapter tests, not verified downloads from every host.

## Game editions and regions

Search includes primary and alternate catalog editions, each with its own ID,
platform, region (when provided), and work relationship. The game download wrapper
offers PS5/PPSA results only; searchable PS4 entries do not imply PS4 upload support.

Source lists display the actual artifact ID separately from the listing ID.
Automatic fallback stays within the selected artifact ID. Interactive mode asks
which edition to use when IDs differ; unattended callers must explicitly select an
advertised alternate with `ps5-download.ps1 -TitleId <listing> -ArtifactTitleId <artifact>`.
No source sets are merged across editions. Receipts preserve both IDs, while
extraction and upload validation require the selected artifact ID. Missing source
IDs fall back to the listing; malformed or cross-platform identities stop before
network activity. Catalog presence still does not establish availability or compatibility.

## Homebrew catalog CLI

`ps5-homebrew.ps1` is a separate Python-backed entry point using ProsperoStore's
public schema-3 API. It does not mix homebrew identities with the game catalog.

```powershell
.\ps5-homebrew search "player"
.\ps5-homebrew search --category emulators
.\ps5-homebrew info PPSA01153
.\ps5-homebrew download PPSA01153
# Explicitly add validated extraction and staged PS5 upload (never launches):
.\ps5-homebrew download PPSA01153 --through-upload
# Read cached metadata without network requests:
.\ps5-homebrew search --offline
```

Search/info fetch metadata only. Download stops after verifying the artifact by
default. Select the exact catalog app ID: shared-title variants keep their owner
suffix instead of being collapsed into the same entry. Automatic upload of entries
declaring title conflicts is refused, and the existing uploader never overwrites
an installed destination.

The adapter requires available status, matching index/detail identity and version,
a supported ZIP/image format, a positive byte count, an expected SHA-256, and a
pinned GitHub release asset in the declared source repository. Existing downloader
installer/HTML rejection and bounded retries still apply. A checksum supplied by
the catalog establishes integrity against that catalog's assertion; this adapter
does not verify the API's signed manifest or independently authenticate developer
ownership. It never executes downloaded code on the PC.

Cache: `cache/homebrew/`; downloads and receipts:
`downloads/homebrew/<catalog-app-id>/<source-key>/`. Normal operations refresh
metadata and fail on network errors; stale cache use is explicit with `--offline`
and is limited to search/info. Metadata responses are limited to 4 MiB and do not
follow redirects. `--cache`, `--out`, `--addr`, and `--engine` override defaults.
The current upload pipeline supports PPSA title IDs; reserved/coming-soon listings
are searchable but cannot be downloaded. No PKG installation or helper/firmware
update is performed by this command.

## Automatic download recovery and artifact selection

Downloads now retry transient connection failures and temporary HTTP errors up
to three times after the initial attempt. Backoff has jitter and a total wait
budget of five minutes; server Retry-After delays are honored within that budget.
The existing socket read timeout bounds a read with no incoming data. A retry
never changes source URLs, runs browser verification, or retries a PS5 upload.
Attempts and retained byte offsets are recorded beside the download in
`<filename>.retry.json`.

Resume retains exact range/size checks. When available, strong ETag or
Last-Modified validators are saved in `.partial.entity.json` and sent with
If-Range; changed/missing validators stop the transfer. Automatic resume after a
partial failure requires a saved entity validator or an expected SHA-256.
Legacy partials remain usable for explicit manual resume under the original
URL/size sidecar checks, but those checks alone do not authenticate a publisher.
Bad ranges, HTML/installers, digest mismatches and disk failures do not trigger
transport retries. The Python API accepts `max_retries=0` to disable recovery and
a `cancelled` callback for cancellation between reads or during backoff.

The archive pipeline passes `extract --title-id <PPSA-id>` to the Rust CLI.
Extraction and upload planning share a candidate selector: optional sibling
patch/update/backport folders are excluded, title metadata is matched, and
unresolved competing game candidates stop the pipeline. A lone full game inside
a backport-named wrapper remains supported. The manifest pins `selected_artifact`;
all extracted files stay on disk and remain hash-verified, while only the selected
artifact enters the upload plan. Nested game candidates inside a selected game
remain ambiguous and are refused. No files are automatically deleted.

Rebuild both debug and release CLI binaries after source changes: wrappers prefer
the existing release binary. Offline tests use synthetic files and mock PS5
transfers; no new game launch is established by passing them.

The shared downloader rejects Windows executable/installer filenames, redirect
targets, response filenames and executable MIME types. It also inspects the
initial bytes for Windows executable and MSI/OLE signatures before writing file
data, even if the payload is named `.exfat`. This is a targeted installer guard,
not a malware scan or proof that a game download is authentic.

From the workspace root, run `./ps5-search "outer wild"`. Select a match if
needed and answer `y` to download. Search uses the existing catalog CLI;
downloads use `ps5-download.ps1` and `scripts/ps5_download.py`, independently
of the unfinished Rust download command.

The PowerShell wrappers now default to stages 1â€“5: download, inspect, extract,
validate the title ID and hashed manifest, then perform the existing staged
PS5Upload transfer and remote size verification. PS5Upload must be running on
the PC and console. Defaults: PS5 `192.168.1.214`, local engine
`http://127.0.0.1:19113`; override with `ps5-download <TITLE-ID> -Addr ... -Engine ...`.
Use `-DownloadOnly` to stop after the file transfer. Nothing launches the game.

The pipeline prefers an existing release build of `ps5-companion` for large-file
hashing, falling back to the debug build only when no release binary exists.

Archive handling delegates to the existing CLI and 7-Zip, including its path,
free-space, and extraction checks. Unsupported/encrypted archives stop. Standalone
images skip archive extraction and must pass the CLI's image-header validation;
unrecognized headers stop. Title matching for images uses the image filename and
does not authenticate the contents. Known standalone backports, patches, updates,
and DLC are excluded; detection of a game-shaped artifact does not prove that it
is a complete or playable commercial game. Launch testing remains manual.

Pipeline state and manifests are retained under `downloads/<TITLE-ID>/.pipeline/`.
An upload attempt is never automatically submitted twice when it may already
have reached PS5Upload. Inspect the transfer receipt before resolving a failed
or ambiguous attempt. Existing PS5 destinations are never overwritten.

`./ps5-download PPSA08102` downloads by title ID with all paths defaulted.
`./ps5-download PPSA08102 -List` lists candidate sources without downloading.
Files are saved under `downloads/<TITLE-ID>/<source-set-key>/`, with resumable
partials and SHA-256 receipts. Each fallback source gets its own directory.

Source selection incorporates the relevant Overdrive v1.0.7 changes: unavailable
catalog entries are excluded, direct sources precede browser pages, and flaky
sources rank below peers with the same access method. This is selection policy,
not a claim that any host is currently working. MediaFire catalog sources are
disabled by default after widespread removals. To deliberately retry them, pass
`./ps5-download PPSA08102 -IncludeMediaFire` (or `--include-mediafire` to Python).
MediaFire resolution remains supported for that explicit opt-in.

Every volume in a source set is now resolved and probed before the first volume
downloads. A dead later part or duplicate destination filename stops that set.
The complete set's remaining server-reported download bytes must fit, with a
64 MiB reserve. Only matching partial sidecars count toward retained bytes.
This does not predict decompressed size: the CLI inspects archives and enforces
extraction space separately after download. Existing files are kept on failure;
no automatic cleanup was added.
Existing completed files are reused only after checking their receipt and hash.

Direct HTTPS sources and ordinary MediaFire/VikingFile download-link pages are
supported. A browser challenge or unsupported host is reported; another eligible
source is tried. Catalog entries marked unavailable, DLC-only entries, and
incomplete numbered archive sets are excluded. Sequential multipart downloading
requires a contiguous set starting at part 1; the catalog must include all parts.
The Python entrypoint alone remains download-only unless `--through-upload` is
passed; the PowerShell wrappers enable that pipeline by default.

When automatic sources fail, the PowerShell wrappers offer browser handoff:
choose a source, optionally open its page, complete verification yourself, and
paste the final file URL copied from the browser download. Empty URL skips the
source; `q` at the source menu cancels. The URL is probed before transfer, and
the receipt retains the original catalog source. Cookie-bound downloads may
still need to finish in the browser. HTTP 404 sources are not offered for handoff.
Use `ps5-download <TITLE-ID> -NoBrowserPrompt` for unattended attempts. The Python
entrypoint enables prompts only when explicitly passed `--interactive`.

Offline checks: `python -m unittest discover -s scripts -p "test_*transfer.py"`
and `python -m unittest discover -s scripts -p "test_ps5_download.py"`.

# Bounded Overdrive transfer utility

`pragmata_transfer.py` inspects the public Overdrive v1.0.5 release catalog for
Pragmata (`PPSA02530`) and Ace Combat 8 (`PPSA24913`). Listing is the default
operation. It writes only the small catalog JSON to `downloads/<title>/` when a
catalog is refreshed; it does not extract archives, connect to a PS5, or call a
PS5 upload API.

The source classification mirrors the audited Overdrive resolver in
`audit/overdrive-source-v1.0.4-2211b28c/.../app/state/download-sources.js`.
MediaFire `/file` pages, VikingFile `/f` pages, DataNodes, and other browser
sources are reported as browser-required. CAPTCHAs and provider controls are
never automated. A download is allowed only for an Overdrive record classified
as `direct`, or after the user supplies a final file URL with `--direct-url`.
HTTPS is required for catalog and file URLs, and redirects to HTTP are refused.

From the repository root, refresh and list Pragmata metadata:

```powershell
python scripts/pragmata_transfer.py --title pragmata --refresh
```

Select the known `ffpfsc` record without downloading it:

```powershell
python scripts/pragmata_transfer.py --title pragmata --id rf0249707bcbd
```

Probe a selected provider page. The probe performs a bounded GET of at most 64
KiB, reports HTML pages, and never follows links found in that page:

```powershell
python scripts/pragmata_transfer.py --title pragmata --id rf0249707bcbd --probe
```

If a browser session has already produced a final file URL, pass that temporary
URL explicitly. Keep it out of source control and do not use a provider landing
page in this argument. The size below is the catalog size for the selected
Pragmata record; replace it when selecting a different record.

```powershell
python scripts/pragmata_transfer.py `
  --title pragmata --id rf0249707bcbd `
  --direct-url "https://<final-file-url-from-your-browser>" `
  --expected-size 38503055360 --probe
```

Add `--download` only when the selected final URL has been reviewed:

```powershell
python scripts/pragmata_transfer.py `
  --title pragmata --id rf0249707bcbd `
  --direct-url "https://<final-file-url-from-your-browser>" `
  --expected-size 38503055360 --download `
  --output downloads/pragmata/PPSA02530.ffpfsc
```

Downloads stream to `<output>.partial` and retain a sidecar binding the partial
to its URL, expected size, and optional SHA-256. Resume requires HTTP `206` and
an exact `Content-Range` start; a server that ignores the range is refused.
Existing destination files are never overwritten. A supplied SHA-256 detects
corruption against that supplied value; it does not prove the source is
authentic.

Inspect Ace Combat 8 and refresh its catalog separately:

```powershell
python scripts/pragmata_transfer.py --title ace-combat-8 --refresh
```

The current Ace records are labeled `12.xx` base parts, so the default firmware
gate for the recorded PS5 firmware (`11.20`) refuses a download. An `11.xx`
label is marked `uncertain` because its minor floor is not stated; a label
without any firmware floor is reported as `unknown`. Only an `allowed` or
`unknown` record can proceed to an explicitly reviewed direct URL.

Run the offline guard tests with:

```powershell
python -m unittest scripts/test_pragmata_transfer.py
```


## PKG download and inspection (steps 1â€“3)

Package support is an explicit **download/local-inspection-only** branch. It never
submits a console transfer or installation. Image/folder defaults are unchanged.

```powershell
.\ps5-search -PackageOnly "title name"
# Or list then explicitly select one source from that immutable catalog snapshot:
.\ps5-download PPSA00001 -PackageOnly -List
.\ps5-download PPSA00001 -PackageOnly -SourceNumber 1
# PS4 CUSA identifiers are accepted only in package mode.
python.exe scripts/ps5_pkg.py downloads/path/game.pkg --title-id PPSA00001
```

Python equivalents: `ps5_download.py TITLE --package-only --list`, then
`--package-only --source-number N` (or `--interactive`). `--package-only` and
`--through-upload` conflict before any network or output creation. PowerShell's
`-PackageOnly` suppresses its normal automatic upload handoff.

Only one uncompressed base PKG/FPKG is eligible. Archived, multipart/split,
password-protected, update and DLC packages remain excluded. Choose the exact
source/version explicitly; no automatic switch between PKG sources occurs.
The list shows platform through the artifact ID, format, version, edition,
region, storefront provenance and known firmware bounds. Missing firmware means
unknown, not compatible. Listing a source does not probe its availability.

Downloads reuse the checked resolver/transport: executable/HTML rejection,
local space checks, bounded retries, entity-safe resume, server byte count,
SHA-256 recording, and expected catalog digest enforcement when supplied.
After completion a bounded read-only parser checks CNT/FIH signatures, supported
FIH version/embedded offset, content-ID/title/platform agreement, base content
type/flags, entry counts/table bounds and entry file ranges. Generic `.ffpkg`
mountable images are not treated as installable packages by extension.

`package-receipt.json` records `package_locally_validated`, the source and digest,
inspection limits and `installation_submitted: false`. Invalid packages remain
on disk and stop the workflow; validation failure does not try another source.
These checks do **not** validate Sony signatures, decrypt/verify all payload
contents, establish a complete game, or prove firmware compatibility/playability.
The advertised server length is enforced; no unverified package-wide size field
is inferred. A locally recorded digest establishes integrity, not authenticity.

Installation API findings and remaining steps: [PKG-INSTALL.md](../../docs/PKG-INSTALL.md)
in the repository snapshot. Console preflight, install submission, durable job
tracking and installed-title verification are still unimplemented.

## Overdrive delta updates and stalled-download recovery

Commands: `ps5-catalog refresh overdrive` refreshes the feed; `refresh all`
independently attempts all three stores. `ps5-catalog build` stays offline.

Overdrive feeds materialize under `cache/storefronts/overdrive`, without changing
the dirty checkout. The immutable feed must match its official release tag/base
and static version declaration. Local full metadata must match that release's
Git blobs; only exact LF/CRLF checkout conversion is tolerated. Game/source/page
schemas, related source-list completeness, bounds, duplicate IDs, safe paths,
removals and staging search are checked before publication. Failed checks retain
the current usable snapshot and prior pointer. Failed staging remains for diagnosis.
Applied feed/base commits appear in source provenance. No JavaScript is evaluated.

Publication requires the existing release CLI. If the feed base changes, a separate
guarded whole-base refresh is required; this operation does not pull the repository.
Offline build verifies both cached output and original base hashes. Changed files
cause a visible stop rather than silently hiding imported metadata. Catalog refresh
does not probe links, download games, install dependencies or contact the PS5.

The shared downloader now uses available-byte reads (`read1` where supported).
A network-only watchdog detects a read without observable progress for 90 seconds,
or a 300-second network window with at least 75% idle waits of 20 seconds or more.
Socket timeout is capped at the smaller configured/socket watchdog limit. Disk,
hash, callbacks and HTTP Retry-After sleep are excluded from the network window.
Thresholds are keyword arguments on `download_direct(stall_timeout=90,
idle_window=300)`, not additional PowerShell flags.

Watchdog interruptions use the existing three-retry budget, same URL, sidecar and
entity/digest guards. Existing written offsets resume only when those checks permit.
No automatic URL refresh, source switch, partial deletion, overwrite or upload
resubmission is added. Previous store pointers survive unchanged refresh runs.

## BlackBox delta updates

Command: `ps5-catalog refresh blackbox-delta` (the PowerShell wrapper accepts
the same store name). It is deliberately not part of `refresh all`: it needs a
local BlackBox checkout the other stores do not. Point `--blackbox-data` at the
checkout's `native/data` directory (default `repos/blackbox/native/data` under
the workspace root); the Python command accepts the same flag. The checkout is
never modified.

BlackBox is the live delta source: Overdrive's feed is frozen at v1.0.10
(Oct 26, 2026) and Orbit is archived/frozen (catalogue revision 107,
Nov 23, 2026), while BlackBox syncs from Overdrive and republishes format-1
deltas on its `catalog` branch against a base commit of its own `main`.

Unlike Overdrive's feed, a BlackBox update carries no app version, so there is
no release-tag or version-declaration anchor. Refresh instead resolves the
feed head to an immutable commit, fetches the delta base commit's Git tree,
and requires every local base file's blob SHA to equal the tree's entry for
`native/data/` (only the exact LF/CRLF checkout conversion is tolerated, as
with Overdrive). The filtered inventory covers `catalog.js`,
`releases/<ID>.json` and `pages/<ID>.json`; other `native/data` root files
(`formats.js` and friends) are not delta data and are ignored. The delta is
materialized with the same code as the Overdrive reader, staged CLI search
checks pass (`Resident Evil`, `PRAGMATA`), and the result is published as an
immutable snapshot under `cache/storefronts/blackbox-delta/` with a hashed
pointer - a separate directory from the storefront adapter's
`cache/storefronts/blackbox/`, whose pointer format it must never overwrite.
`ps5_blackbox_delta.select()` returns the snapshot data directory and fails
visibly if the checkout or the snapshot changed since publication. Failed
refreshes retain the last usable snapshot.

One normalization: a BlackBox record may bundle several files into one record
by joining their URLs with CRLF (a full game plus an optional fix). The shared
release model is single-URL and splitting would misrepresent one multi-file
source as alternative sources, so such records are excluded from the snapshot
and counted as `dropped_records` in the refresh result.

`ps5-catalog build` adopts BlackBox as its base catalog source: when a
BlackBox delta snapshot is published, build uses it (provenance stamped
`BlackBox` / `D3ATHLY/blackbox` with the feed and base commits) instead of
the Overdrive checkout or its frozen delta. With no published snapshot,
build falls back to the previous Overdrive behavior unchanged; a published
snapshot that fails validation stops the build rather than silently
substituting the stale Overdrive catalog.


## Owner-aware download locks

Use `ps5-lock.ps1 diagnose TITLE_ID` to inspect ownership locally, then `ps5-lock.ps1 recover TITLE_ID` only when eligible. `-Out` selects the exact custom title output. Recovery archives the stale marker, preserves partials/receipts, and starts no job. Live/unknown/legacy owners or any pipeline evidence stop recovery; never clear by age. See the repository docs/DOWNLOAD-LOCKS.md for boundaries.


## Independent local catalog (issue #5, Phase 1)

`ps5-catalog local ...` is our own catalog pipeline, independent of the
storefront adapters above: a source registry, a canonical catalog model,
fixture-based importers, a candidate inbox with dry-run diffs, and immutable
publication with rollback. Phase 1 is offline and metadata-only - it never
crawls, probes links, or downloads artifacts, and it does not change the
Overdrive/BlackBox/Orbit paths. State lives under
`cache/storefronts/independent` (override with `--root`):

- `registry.json` - the source registry (created from a built-in default on
  first use)
- `candidates.json` - the candidate inbox and its decisions
- `overrides.json` - manual corrections, applied last at publish and never
  overwritten by imports
- `observations.json` - bounded re-observation evidence (one record per
  identity/contribution/source), applied at the next publish
- `snapshots/<sha256>/` - immutable published snapshots in the exact layout
  the Rust CLI consumes (`catalog.js`, `releases/<TITLE_ID>.json`,
  `provenance.json`) plus `canonical.json`, the full local model
- `current.json` / `previous.json` - hashed pointers, flipped atomically

Loading a published snapshot re-hashes every file in its receipt manifest
before trusting it (the delta readers' standard), and rollback verifies its
target the same way before moving a pointer. The manifest covers every
exported file, `provenance.json` included - it lists the hashes of the
files it describes (everything except itself), so coverage is complete
without circular hashing, and a corrupt or missing provenance file refuses
both load and rollback. An identical record re-observed from a known source
is not a semantic change and creates no candidate or duplicate artifact,
but the observation is persisted in `observations.json` (bounded,
reviewable via `local observations`, `diff`, and `status`) and applied at
the next publish, so first/last-seen, origin, and listed-evidence times
stay fresh while published snapshots remain immutable. Record `kind` is mapped onto
the exported `category` (`dlc`/`update` stay supplemental downstream;
contradictory kind/category pairs are rejected at import), and exported
release IDs are scoped to the canonical identity so regional variants of
one title never collide. Sizes, filenames and providers are observations,
not identity: a corrected observation from a known source is a reviewable
update, and the newest observation wins at publish. An identical record
arriving from a second source adds that source to the contribution's
origins, so a tombstone from one source cannot erase another's listing.
Overrides publish on their own (no import candidate required); imported
truth is tracked beneath the display override, so when a source adopts the
corrected value the displaced value and its provenance update underneath,
and clearing the override and publishing restores the latest approved
imported value with its source provenance. The Python suites run in CI
(the `python-tests` job), including the Rust CLI integration tests.

### Registry format

```json
{"schema_version": 1, "sources": [
  {"id": "manual", "name": "Manual submissions", "enabled": true,
   "adapter": "manual-json", "adapter_version": 1, "schema_version": 1,
   "policy": {"max_records": 1000, "max_bytes": 4194304,
              "max_sources_per_record": 32, "max_url_length": 8192}}]}
```

Source IDs are stable (`[a-z0-9-]`), adapters are versioned, and policy
bounds are data - validated against hard caps from the existing codebase, so
a bad registry cannot widen the import surface. Phase 1 adapters are
`manual-json` (hand submissions) and `listing-json` (the seam later phases
plug live sources into); both read the same local JSON shape.

### Import format and workflow

An import file is `{"schema_version": 1, "source_id": "manual",
"complete": false, "records": [...]}`. Each record names a title ID,
platform is derived from it, `region`, `kind` (`base`/`update`/`dlc`/
`bundle`; non-base kinds must declare `requires` - their base title), title
metadata, and a `sources` list (provider, URL/browser URL, format/artifact/
content formats, version, filename, archive `part`/`volume`, advertised and
observed sizes kept distinct, firmware bounds, SHA-256, and
`password_fingerprint` as `sha256:<hex>`). Raw passwords are refused
outright - only the fingerprint may be carried, and it is the only password
material in exports (`passwordFingerprint`), keeping password-distinct
sources distinct exactly as the merged builder's identity does.

Workflow: `import` validates records into pending candidates (invalid
records are quarantined with reasons; an all-invalid file fails) ->
`diff` shows additions, updates, tombstones, and conflicts against the
published snapshot -> `approve`/`reject`/`defer` decide -> `publish` applies
approved candidates plus overrides, audits the export (duplicate title/
source identities, provenance on every record, parseable by the existing
`js_array` parser, no password material), and flips the pointers only after
the audit passes. A failed publish leaves last-good untouched. `rollback`
restores the previous snapshot. With `"complete": true`, an import also
raises tombstone candidates for published entries that source no longer
lists - removals are reviewable, never automatic deletions.

Deduplication is conservative: contributions merge only on exact semantic
identity (title ID, exact URL/browser URL, formats, version, part/volume,
password fingerprint, digest, region, firmware bounds, category, kind),
keeping every contributing origin. Same-name different platform/region,
base vs DLC, and different versions or parts stay distinct. Identical
URL/digest with differing semantics is flagged as a conflict for review,
never silently merged or erased. Evidence stays in separate dimensions
(`listed`, `link_checked`, `downloaded`, `inspected`, `transferred`,
`user_confirmed`) - there is no single "verified" flag. Reports redact
secret-looking URL query parameters.

```powershell
python scripts/ps5_catalog.py local sources list
python scripts/ps5_catalog.py local import .\listings.json
python scripts/ps5_catalog.py local diff
python scripts/ps5_catalog.py local observations
python scripts/ps5_catalog.py local approve --all
python scripts/ps5_catalog.py local publish
python scripts/ps5_catalog.py local rollback
python scripts/ps5_catalog.py local status
```

(`ps5_local_catalog.py` also runs standalone with the same commands. The
`ps5-catalog.ps1` wrapper still covers only refresh/build.) The exported
snapshot is a normal catalog directory:
`ps5-companion search <title> --catalog-dir <snapshot>` works against it.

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
