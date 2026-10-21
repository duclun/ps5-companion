//! Safe, local-only archive inspection, extraction, and download primitives
//! for PS5 Companion.
//!
//! The library deliberately delegates decompression to a locally installed 7-Zip
//! executable. It never transfers archives to a console or executes anything
//! from an extracted tree. Downloads run through the `download` engine, which
//! resolves catalog sources (via the `sources` planning module and the
//! `select` ranking/grouping layer) to direct file URLs before fetching.

pub mod archive;
pub mod download;
pub mod error;
pub mod extract;
mod image;
pub mod manifest;
pub mod select;
pub mod sources;
pub mod upload;
pub mod validate;

pub use archive::{
    inspect_archive, inspect_archive_with_tool, parse_7z_listing, ArchiveEntry, ArchiveListing,
    EntryKind, SevenZipConfig, MAX_ARCHIVE_ENTRIES, MAX_LISTING_BYTES,
};
pub use download::{
    absolutize, download_entry, download_to_file, probe_url, resolve_release, scrape_anchor,
    BrowserHandoff, DownloadConfig, DownloadedPart, ResolvedSource, UrlProbe, MAX_SCRAPE_BYTES,
};
pub use error::{CompanionError, Result};
pub use extract::{extract_archive, ExtractionRequest, ExtractionResult, PreflightReport};
pub use manifest::{write_manifest_atomic, JobFile, JobManifest, JobState, MANIFEST_FILE_NAME};
pub use select::{
    access_group, entry_intent, entry_rank_key, group_archive_sets, intent_satisfies_base_game,
    is_backport, is_dlc, is_patch_only, is_ps5_package, parse_source_url, preferred_entry,
    preferred_release, primary_url, rank_key, release_intent, resolver_kind, source_label,
    source_unavailable_reason, AccessGroup, DownloadEntry, DownloadPart, DownloadSet,
    ReleaseIntent, ResolverKind,
};
pub use sources::{
    access, classify_access, list_sources, plan_source, search_games, write_source_plan,
    CatalogGame, ReleaseSource, SourceAccess, SourceConfig, SourcePlan, SourceProvenance,
    DEFAULT_REFERENCE, DEFAULT_REPOSITORY, MAX_CATALOG_BYTES, MAX_RELEASE_BYTES,
};
pub use upload::{
    load_upload_manifest, plan_upload, TransferReceipt, TransferReceiptFile, UploadArtifact,
    UploadArtifactKind, UploadClient, UploadPlan, UploadPlanFile, UploadPollResult,
    UploadPollStatus, UploadPreflight, UploadSubmission, PS5_DEST_ROOT, PS5_STAGE_ROOT,
    TRANSFER_RECEIPT_FILE_NAME,
};
pub use validate::{
    identify_game_artifact, validate_extracted_tree, verify_manifest_tree, GameArtifact,
    GameArtifactKind, VerifiedFile,
};
