# 0011. Video archiving and BYO video publishing

**Status:** Accepted

**Provenance:** owner-approved, 2026-12-28, Xan / Georg Media Architect video archive and publishing decisions, implementing the Media-local portions of cross-product decision DEC-005 in `Georg-Project/georg-architecture` (owner-approved, Xan, 2026-12-26, amended 2026-12-28).

## Context

Church recordings are captured as video, often hour-plus files from cameras or streaming appliances. DEC-005 sets the cross-product boundary: Georg Media remains `AGPL-3.0-only` and standalone-first; video playback on hosted plans is delegated to church-owned BYO video providers rather than direct streaming from Georg-operated storage (direct egress from Georg S3 was rejected because two churches would blow past CloudFront's 1 TB/mo free tier); hosted plans include a Georg-hosted **1-year Standard Archive** producing an annual disc/USB pack; and long-term preservation beyond one year is a separate **Forever-Archive** feature that always requires church-owned BYO object storage, even on hosted plans. DEC-005 delegates the exact input-size thresholds, codec/bitrate parameters, and year-end packing details to this project as Media-local decisions. This record fixes those numbers and the publishing profile.

The `/source.tar.gz` corresponding-source tarball required by DEC-005 §5 already shipped (PR #181, ADR 0002 implementation); the BYO YouTube output with resumable upload, chapters, intro/outro clips, and reading-span editing shipped in PRs #192–#194.

## Decision

### 1. Cross-product boundary (from DEC-005)

1. Georg Media remains `AGPL-3.0-only` with `/source.tar.gz` served per DEC-005 §5, and standalone-first per DEC-002: every feature in this record works without Georg Platform or any hosted control plane.
2. The Standard 1-year Archive is a Georg Media feature. On hosted plans it is Georg-hosted storage; there is no BYO Glacier or BYO-bucket requirement for the Standard Archive.
3. Forever-Archive is a separate opt-in feature and requires church-owned BYO S3 / object storage even on hosted plans.
4. Video publishing targets church-owned BYO video providers — YouTube first, with future Vimeo/Bunny/R2 modules possible behind the same output contract. Georg performs zero direct video streaming from Georg-operated S3 on base hosted plans.

### 2. Standard 1-year Archive

**Target medium.** One archive year targets a 100 GB BD-R XL disc (≈93.0 GiB usable, including a 1% UDF/filesystem margin) or a 128 GB USB stick. When a multi-service church's year exceeds 93.0 GiB, the archive splits into multiple volumes at chronological date boundaries; a single service is never split across volumes.

**Holding location and service-span trim (post-approval).** Once service boundaries are approved, the held recording is trimmed to `service_start_ms .. service_end_ms` so hours of empty sanctuary before and after the service never waste CPU or storage, and the raw oversized upload is then dropped from holding. The trim path depends on the input:

- **Pass-through inputs** (≤3.0 GB/hr, ≤1080p, standard H.264/AAC MP4 or MOV): trim losslessly with `ffmpeg -c copy -movflags +faststart` — zero video CPU. The start point snaps to the nearest keyframe at or before `service_start_ms` so speech is never clipped.
- **Oversized or uncompressed inputs** (>3.0 GB/hr, >1080p, or ProRes/HyperDeck masters): run a protective intermediate encode on `service_start_ms .. service_end_ms` only — 1920×1080 at 30 fps, CPU H.264 (`libx264 -preset fast -crf 20 -maxrate 4500k -bufsize 9000k`), AAC 128k, `-movflags +faststart` (≈1.5–2.0 GB/hr). `libx265` and AV1 encodes are avoided on CPU.

**Final Annual Archive profiles** (30 fps CPU H.264):

| Profile | Video | Audio | Size | Hours per 93.0 GiB volume |
| --- | --- | --- | --- | --- |
| Default (recommended) | 1080p30, `libx264 -preset fast`, ≈2.1 Mbps | AAC 128k | ≈1.0 GB/hr | ≈90–95 |
| High | 1080p30, ≈3.3 Mbps | AAC 128k | ≈1.5 GB/hr | ≈60–65 |
| Compact (opt-in) | 720p30, ≈1.0 Mbps | AAC 128k | ≈0.5 GB/hr | ≈180 |

When the held H.264/AAC MP4 is already at or below the church's target bitrate, the final encode is a zero-reencode fast path (`-c copy`).

**Volume layout and retention.** Each volume is chronological folders `YYYY-MM-DD_<slug>/` containing `service.mp4`, the mastered `sermon.mp3`, `transcript.txt`, and `metadata.json`, with a root offline `INDEX.html`, `MANIFEST.json`, and `SHA256SUMS.txt`. Holding retention is rolling 13 months: the 12-month archive year plus a 1-month post-export grace window.

### 3. Forever-Archive (BYO S3 / object storage)

Forever-Archive is a separate optional output module (`forever_archive`) reusing the existing `ScopedObjectStore` abstraction with church-owned BYO credentials. It copies only the **final archive-format files** — the trimmed/encoded annual-archive MP4 plus audio, transcript, `metadata.json`, and checksums — never untouched raw 50 GB uploads.

### 4. BYO video publishing

The YouTube output (`youtube`, shipped in PRs #192–#194) is the first BYO provider module, with:

- modes `sermon_only` and `sermon_and_readings`; `full_service` is deferred until a church requests it and service-wide chapter semantics are designed;
- optional `intro`/`outro` video clips with ≈1 s dip-to-black transitions;
- top-left Scripture badges on reading spans;
- 1080p30 default output;
- automatic YouTube chapters in the description.

When no video output module is configured and the oversized-holding encode is not triggered, Georg performs **zero video CPU** — video encoding work is strictly opt-in per deployment and per input.

## Alternatives considered

- **Direct video streaming from Georg S3/CloudFront on base hosted plans.** Rejected in DEC-005: egress cost blows past the CloudFront free tier with two churches; BYO providers eliminate the risk and keep churches in control of their own channels.
- **Always re-encode held video to a uniform mezzanine.** Rejected: lossless `-c copy` trims cost zero CPU and zero quality loss for the common case (in-camera H.264/AAC uploads), and most churches' uploads already fit the final profiles.
- **Store raw uploads indefinitely as the archive.** Rejected: uncompressed or lightly compressed camera masters (ProRes, HyperDeck) are far larger than needed for a 25-year congregational archive, and holding costs scale with the worst input rather than the actual need.
- **`full_service` YouTube mode now.** Rejected/deferred: service-wide chapter semantics are undesigned, no church has asked for it, and shipping an undesigned mode creates a compat surface that is hard to retract.
- **HEVC/AV1 for archive density.** Rejected for the CPU pipeline: `libx265` and AV1 encoders are many times slower than `libx264` on CPU, and H.264/AAC MP4 plays on every device a church is likely to hand a disc or USB stick to.
- **Splitting a service across volumes when packing.** Rejected: a disc or USB stick that opens mid-sermon is useless; chronological volume boundaries with a per-volume index keep every volume self-contained.
- **Forever-Archive copying raw uploads.** Rejected: the forever-copy is the same final archive-format file set, so storage cost reflects the encoded profiles, not the camera masters.

## Consequences

- Storage and CPU costs are predictable: holding stays bounded by the trim rule, and video CPU is zero unless a deployment opts into video publishing or receives oversized inputs.
- The 93.0 GiB volume target fixes archive sizing arithmetic: a single-service church at ≈1.0 GB/hr fits roughly 90–95 service-hours per volume — years of weekly services on one disc.
- The BYO boundary keeps high-variance egress and storage costs on church-owned accounts, per DEC-005 pricing; Georg-hosted margins do not depend on per-church video consumption.
- Forever-Archive and the annual disc share one file format, so enabling Forever-Archive is an output-module addition with no re-encode and no pipeline change.
- `full_service` publishing and additional providers (Vimeo/Bunny/R2) remain future modules behind the existing output contract; no contract or schema change is required by this record.

No cross-product interface changes beyond those DEC-005 already ratifies. `georg.core.contracts` and the database schema are unchanged by this record.
