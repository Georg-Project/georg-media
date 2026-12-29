# 0011. Video archiving and BYO video publishing

**Status:** Accepted

**Provenance:** owner-approved, 2026-12-28, Xan / Georg Media Architect video archive and publishing decisions, implementing the Media-local portions of cross-product decision DEC-005 in `Georg-Project/georg-architecture` (owner-approved by Xan, 2026-12-26; amended to `v4` and ratified 2026-12-28 in `Georg-Project/georg-architecture` PR #18).

## Context

Church recordings are captured as video, often hour-plus files from cameras or streaming appliances. DEC-005 `v4` sets the cross-product boundary as three archive layers plus optional BYO publishing: a public permanent archive on Cloudflare R2, a Georg-hosted rolling 1-year Standard Archive producing an annual disc/USB pack and private service download links, and an opt-in Forever-Archive using church-owned object storage. DEC-005 delegates the exact input-size thresholds, codec/bitrate parameters, and year-end packing details to this project as Media-local decisions. This record fixes those numbers and the publishing profile.

The earlier blanket rule against direct video streaming from Georg-operated storage is superseded only for permanent sermon video on Cloudflare R2. Direct video streaming from AWS S3/CloudFront remains avoided on base hosted plans because unbounded egress can blow past CloudFront's 1 TB/mo free tier with only two churches; R2's `$0` egress is what makes permanent archive sermon video viable.

The `/source.tar.gz` corresponding-source tarball required by DEC-005 §5 already shipped (PR #181, ADR 0002 implementation); the BYO YouTube output with resumable upload, chapters, intro/outro clips, and reading-span editing shipped in PRs #192–#194.

## Decision

### 1. Cross-product boundary (from DEC-005 `v4`)

1. Georg Media remains `AGPL-3.0-only` with `/source.tar.gz` served per DEC-005 §5, and standalone-first per DEC-002: every feature in this record works without Georg Platform or any hosted control plane.
2. **Layer 1 — Public Permanent Archive.** Georg-hosted static archives standardize on Cloudflare R2 (`$0` egress, R2 Standard storage class by default) and permanently host mastered sermon MP3s, transcripts, metadata, podcast `feed.xml`, optional bulletin PDFs, and permanent `720p30 @ ~1.0 Mbps` H.264 + `128k` AAC sermon video in `sermon_only` or `sermon_and_readings` mode. This sermon video is included in base Georg-hosted Media plans; full-length `service.mp4` is not part of permanent public hosting.
3. **Layer 2 — 1-Year Standard Archive.** The Standard 1-year Archive is a Georg Media feature. On hosted plans it is Georg-hosted storage; there is no BYO Glacier or BYO-bucket requirement for the Standard Archive. It holds trimmed full-service `service.mp4` files for the rolling archive year, produces the annual disc/USB export, and supports unguessable private service download links.
4. **Layer 3 — Forever-Archive.** Forever-Archive is a separate opt-in feature and requires church-owned BYO S3 / object storage even on hosted plans.
5. **Optional BYO video publishing.** Video publishing additionally targets church-owned BYO video providers — YouTube first, with future Vimeo/Bunny/R2 modules possible behind the same output contract. BYO publishing remains supported alongside native R2 archive sermon video.

### 2. Layer 1 — Public Permanent Archive on Cloudflare R2

Permanent public archive video is `720p30 @ ~1.0 Mbps` H.264 with `128k` AAC, covering the configured sermon span (`sermon_only` or `sermon_and_readings`). Full-service video remains outside Layer 1 so cumulative public storage stays bounded.

Hosted R2 archives use these delivery guardrails:

- Cloudflare Custom Domain only, never `r2.dev`, with Smart Tiered Cache enabled for files under Cloudflare's 512 MB edge-cache ceiling;
- R2 Standard storage class by default, deferring Infrequent Access lifecycle rules because retrieval fees reintroduce bot/scraper billing risk;
- MP4 encoded with `-movflags +faststart` and immutable keys served as `Cache-Control: public, max-age=31536000, immutable`;
- WAF rate-limiting on the custom domain to cap abusive request floods, without `Referer` hotlink blocking that breaks mobile applications, podcast clients, and church embeds.

### 3. Layer 2 — Standard 1-year Archive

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

**Unguessable private service download links.** On demand, or optionally auto-published after approval, the trimmed `service.mp4` is uploaded under a high-entropy random object key `share/<256-bit-token>/...` with `Content-Disposition: attachment`. The archive serves `Disallow: /share/` in `robots.txt`, and private service objects are never indexed in the public archive, search, or sitemap. The review UI provides Copy and Revoke controls so churches can privately share services such as funerals, baptisms, shut-in viewing, or visiting family without making the recording public.

### 4. Layer 3 — Forever-Archive (BYO S3 / object storage)

Forever-Archive is a separate optional output module (`forever_archive`) reusing the existing `ScopedObjectStore` abstraction with church-owned BYO credentials. It copies only the **final archive-format files** — the trimmed/encoded annual-archive MP4 plus audio, transcript, `metadata.json`, and checksums — never untouched raw 50 GB uploads.

### 5. Optional BYO video publishing

The YouTube output (`youtube`, shipped in PRs #192–#194) is the first BYO provider module, with:

- modes `sermon_only` and `sermon_and_readings`; `full_service` is deferred until a church requests it and service-wide chapter semantics are designed;
- optional `intro`/`outro` video clips with ≈1 s dip-to-black transitions;
- top-left Scripture badges on reading spans;
- 1080p30 default output;
- automatic YouTube chapters in the description.

When no video output module is configured and the oversized-holding encode is not triggered, Georg performs **zero video CPU** — video encoding work is strictly opt-in per deployment and per input, except for archive video explicitly included by a hosted plan.

## Alternatives considered

- **Direct video streaming from AWS S3/CloudFront on base hosted plans.** Rejected in DEC-005 and still rejected: egress cost blows past the CloudFront free tier with two churches. DEC-005 `v4` supersedes only the broader zero-direct-streaming formulation for Cloudflare R2 sermon video because R2 has `$0` egress and enforceable cache/rate-limit guardrails.
- **Keeping video playback exclusively on BYO providers.** Rejected for hosted archives: requiring YouTube for every embedded sermon video couples archive completeness to an external platform's policies and availability. R2-hosted sermon video provides a permanent archive copy while BYO YouTube remains useful for discovery and church-managed channels.
- **Placing full-length `service.mp4` in the permanent public archive.** Rejected: cumulative storage and abuse exposure grow quickly, while most public viewers need the sermon rather than the full service. Full-service video stays in the bounded 1-year Standard Archive and optional BYO Forever-Archive.
- **Always re-encode held video to a uniform mezzanine.** Rejected: lossless `-c copy` trims cost zero CPU and zero quality loss for the common case (in-camera H.264/AAC uploads), and most churches' uploads already fit the final profiles.
- **Store raw uploads indefinitely as the archive.** Rejected: uncompressed or lightly compressed camera masters (ProRes, HyperDeck) are far larger than needed for a 25-year congregational archive, and holding costs scale with the worst input rather than the actual need.
- **Guessable or public-indexed private service links.** Rejected: private sharing must not depend on obscurity alone in one place while exposing the file through archive indexes elsewhere; high-entropy unindexed keys plus explicit revocation are the boundary.
- **`full_service` YouTube mode now.** Rejected/deferred: service-wide chapter semantics are undesigned, no church has asked for it, and shipping an undesigned mode creates a compat surface that is hard to retract.
- **HEVC/AV1 for archive density.** Rejected for the CPU pipeline: `libx265` and AV1 encoders are many times slower than `libx264` on CPU, and H.264/AAC MP4 plays on every device a church is likely to hand a disc or USB stick to.
- **Splitting a service across volumes when packing.** Rejected: a disc or USB stick that opens mid-sermon is useless; chronological volume boundaries with a per-volume index keep every volume self-contained.
- **Forever-Archive copying raw uploads.** Rejected: the forever-copy is the same final archive-format file set, so storage cost reflects the encoded profiles, not the camera masters.

## Consequences

- Storage and CPU costs are predictable: public permanent video uses a bounded 720p30 sermon profile, holding stays bounded by the trim rule, and additional video CPU is zero unless a deployment opts into video publishing or receives oversized inputs.
- Cloudflare R2's `$0` egress makes permanent archive sermon video viable in base hosted Media plans; direct AWS S3/CloudFront streaming remains outside the base hosted plan because egress exposure is unbounded.
- The 93.0 GiB volume target fixes archive sizing arithmetic: a single-service church at ≈1.0 GB/hr fits roughly 90–95 service-hours per volume — years of weekly services on one disc.
- Churches can share sensitive full-service recordings privately without making them public or copying them manually, and revocation removes access when a link should no longer work.
- BYO YouTube publishing and native R2 archive sermon video coexist: R2 is the permanent archive copy, while YouTube remains optional for discovery, channel presence, and embeds controlled by the church.
- Forever-Archive and the annual disc share one file format, so enabling Forever-Archive is an output-module addition with no re-encode and no pipeline change.
- `full_service` publishing and additional providers (Vimeo/Bunny/R2) remain future modules behind the existing output contract; no contract or schema change is required by this record.

No cross-product interface changes beyond those DEC-005 already ratifies. `georg.core.contracts` and the database schema are unchanged by this record.
