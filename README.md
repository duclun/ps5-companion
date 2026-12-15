# PS5 Companion

The working Python/PowerShell download and homebrew frontend is now included in
[workspace-tools](workspace-tools/README.md). It contains bounded automatic
download recovery, the full checked transfer pipeline, homebrew discovery, and
their tests. Follow its workspace deployment layout; these frontend commands
run alongside the Rust-native `download` subcommand described below.

PS5 Companion is a Rust CLI for preparing a local extraction and transferring one reviewed game artifact through the paired PS5Upload HTTP engine. The transfer path is explicit: local verification, PS5 staging, remote size verification, and a no-overwrite publish into `/data/homebrew`.

## What works today

The command line interface provides:

```text
ps5-companion inspect <archive> [--seven-zip <path>]
ps5-companion extract <archive> --work-dir <directory> [--seven-zip <path>]
ps5-companion plan-upload <manifest>
ps5-companion upload <manifest> --addr <ps5-ip> [--engine <loopback-url>]
    [--timeout-seconds <1..86400>]
ps5-companion search <query> [--catalog-dir <app/data>]
    [--catalog-repo <owner/repo>] [--catalog-ref <ref>]
ps5-companion sources <title-id> [--catalog-dir <app/data>]
    [--catalog-repo <owner/repo>] [--catalog-ref <ref>]
ps5-companion plan-source <title-id> --release <release-id> --out <plan.json>
    [--catalog-dir <app/data>] [--catalog-repo <owner/repo>] [--catalog-ref <ref>]
ps5-companion help
ps5-companion version
```

`inspect` validates an archive with 7-Zip and reports its size, estimated extracted size, file count, and available local space. `extract` performs the same preflight, extracts into a new owned job directory, validates the extracted tree, identifies one supported game image or game folder, and writes a complete manifest. It does not remove the source archive or scan for saves.

`plan-upload` reads and re-verifies a complete local manifest without contacting the network or changing files. It prints the artifact byte count, file count, PS5 staging namespace, exact final destination, and each planned destination. It rejects changed files, unsafe paths, ambiguous artifacts, and incomplete manifests before an upload can be submitted.

`search` looks up catalog titles, `sources` lists the recorded release sources for a title ID, and `plan-source` writes an immutable JSON source plan for one selected release. These commands source catalog metadata into this repository so an agent can search titles, compare source access labels, and hand a reviewed plan to a later resolver. The default catalog index is fetched from the `MyLuxy/overdrive` repository at its `main` branch; use `--catalog-ref` with a commit or tag when a repeatable snapshot matters. For offline work, pass `--catalog-dir` with a local `app/data` directory. The CLI does not execute catalog JavaScript, and catalog metadata is treated as untrusted input.

Source plans record the selected source and its catalog provenance. A catalog record means that metadata exists; it does not establish that a link currently works, that a source is compatible with a console firmware, or that a user owns the title. Creating a source plan does not download files. Rust-native download resolution and transport are implemented via the `download` command; the working Python frontend is included under `workspace-tools`. See [docs/SOURCING.md](docs/SOURCING.md) for the sourcing workflow and an offline example.

`upload` is the explicit network command. It requires `--addr <ps5-ip>`, uses the paired PS5Upload engine at `http://127.0.0.1:19113` by default, and accepts an optional loopback HTTP engine URL. The upload core refuses non-loopback engines, credentials, proxy redirects, and existing PS5 destinations. Before reading PS5 directories or storage, it requests helper reachability/status with `GET /api/ps5/status?addr=<ps5-ip>` and requires a non-empty `version` and `ps5_kernel` with no error body. If that hello is unavailable or malformed, the command stops with a prompt to start the PS5Upload helper on the console and check the paired engine; the Connection screen also provides `Resend helper`. It does not reserve a job or enqueue a transfer until the status check passes. It then checks the PS5 engine, free space, and destination occupancy before the POST. Files are sent to `/data/downloads/ps5-companion/<job-id>`, verified there by remote kind and size, then published with `overwrite: false` into the exact `/data/homebrew` target. The command prints the engine job ID as soon as the enqueue response is received and polls until the engine succeeds or fails.

The timeout is bounded to 1 through 86,400 seconds and defaults to one hour. If polling expires, the known engine job ID is reported and the running job is left alone. A submission timeout can leave the job ID unknown: inspect PS5Upload before taking further action. An immutable `upload-attempt.json` reserves each local job before submission and blocks a second submission, including after an ambiguous response. An accepted engine job ID is saved to `upload-submission.json`. Automatic retry and resume are not implemented; the CLI does not cancel the engine job. Completion means the files are ready for ShadowMount after remote size verification. It does not claim that the game launched or was playable.

On successful completion, the job directory receives an immutable `transfer-receipt.json` containing the engine job ID, PS5 address, final destinations, sizes, SHA-256 values from the local manifest, and completion state. The receipt is an owned allowlist for a future cleanup feature; cleanup is not implemented yet.

Live validation includes one PS5Upload 7.0.26 folder transfer: 236 files and 11,733,445,390 bytes reached the reviewed final target, remote sizes were verified, and the no-overwrite publish completed. The user subsequently confirmed Outer Wilds was working on the PS5; gameplay was not independently exercised by the CLI. Large-image paths remain untested on live hardware.

The 7-Zip executable is resolved from `PATH`, then from the standard Windows Program Files locations. Use `--seven-zip` when 7-Zip is installed somewhere else or when a specific executable should be used.

Examples (use paths and addresses appropriate for your machine):

```text
ps5-companion inspect path/to/archive.7z
ps5-companion inspect path/to/archive.7z --seven-zip path/to/7z.exe
ps5-companion extract path/to/archive.7z --work-dir staging/ps5-job
ps5-companion plan-upload staging/ps5-job/.ps5-companion/jobs/<job-id>/manifest.json
ps5-companion upload staging/ps5-job/.ps5-companion/jobs/<job-id>/manifest.json --addr 192.0.2.10
ps5-companion upload path/to/manifest.json --addr 192.0.2.10 --timeout-seconds 7200
```

The staging directory is owned by the job. The manifest records the archive, extraction destination, and SHA-256 checked extracted files, plus the detected artifact title when one is identified, so the result can be reviewed before a future transfer step. Extraction does not remove the source archive or any other files automatically. Keep enough free disk space for the estimate plus normal filesystem overhead; a failed preflight stops before extraction starts.

Encrypted archives are rejected, parsed 7-Zip listing metadata is bounded to 32 MiB by default, and extraction failures preserve the owned staging directory and failed manifest for review. The transfer core does not hash files on the PS5; it verifies remote file kinds and sizes and relies on the locally verified manifest for SHA-256 values. Development and tests use synthetic fixtures and mock loopback engines. As of the reconciled branch (December 2026), local verification passes: `cargo fmt --check` clean, strict Clippy (`-D warnings`) clean, and 118 Rust tests passing (63 library, 19 CLI, 3 extraction, 6 sources, 27 upload). CI has not yet run on that branch, so no CI status is claimed here.

## Planned work

The source catalog search, source listing, and immutable source-plan workflow are implemented, as is Rust-native download resolution and transport via the `download` command. Desktop UI, cleanup using transfer receipts, ShadowMount registration, and launch verification remain planned. The current milestone accepts an existing local archive and a paired PS5Upload runtime; it does not perform cleanup automatically.

## Build and test

Install Rust 1.75 or newer, then run:

```text
cargo fmt --all -- --check
cargo clippy --all-targets --all-features -- -D warnings
cargo test
```

The extraction backend delegates archive operations to an external 7-Zip executable; it must be installed separately for `inspect` and `extract`.


### Folder access verification

Before publishing a loose game folder, the uploader checks the root, every nested directory and every file using PS5Upload's read-only `POST /api/ps5/fs/stat` API. It repeats the checks after publication. Completed files skipped by an engine resume are included. Numeric POSIX modes must provide read/execute access to all permission classes, following AVA1's console contract; special bits are rejected. Fixed exFAT 0777 modes are accepted. Write access is not required.

Missing/unsupported stat capability, malformed modes, changed kinds/sizes or insufficient access stop publication and retain staging. The CLI does not chmod, delete, repair or resubmit anything. Inspect the helper and retained engine job before recovery. If the post-publication check fails, the destination may already be published; inspect it rather than retrying the upload. Separate stat/list RPCs cannot eliminate concurrent filesystem races and do not evaluate ACLs or prove launch compatibility.

Successful folder receipts add `access_verification: "posix_access_verified"` separately from `complete_size_verified`. Images record `not_applicable_image`; older receipts omit the field. Images retain their existing size-verification behavior; PKG installation is outside this uploader. This check adds one metadata RPC per file/directory on each verification pass.
