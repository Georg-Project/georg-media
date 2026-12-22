# 0007. Generic S3-compatible storage (Cloudflare R2 first) and read-only legacy sermon import for the static archive

**Status:** Proposed

**Extends:** ADR 0006 (static sermon archive). Nothing here weakens the `OutputTarget` boundary, the content-addressed asset model, or the security posture of ADR 0006.

## Context

St. Paul (the first target deployment) already has a Cloudflare R2 bucket full of years of sermon audio, served today by a legacy site at `podcast.stpaulaustin.org`. The church wants Georg's static archive to live in that same storage ecosystem without paying double storage, without breaking existing podcast subscribers, and without ever requiring a church media volunteer to SSH into anything.

ADR 0006 designed `static_archive` generically enough for "non-AWS S3-compatible storage" in principle (§11.3), and v0.1.11 already ships a working module. But shipping code is not the same as a deployable design: today there is no validated provider guidance (R2's checksum and region behavior is a real-world integration hazard), no safe-coexistence rules for pointing Georg at a bucket that already contains a decade of legacy objects, no way to publish RSS/HTML for sermons whose audio already exists in R2 without re-uploading gigabytes, and gaps in UI-first configuration.

This ADR closes those gaps as a design only; implementation lands in later focused PRs.

## What v0.1.11 already ships

Grounded in the current code (`src/georg/modules/outputs/static_archive/`):

- `StaticArchiveOptions` already has `endpoint_url`, `region`, `addressing_style` (`virtual`/`path`), `prefix` (normalized, no leading slash, trailing `/`), `auth_mode` (`instance_role`/`access_key`), `access_key_id`/`secret_access_key` (write-only secret form fields), and optional `cloudfront_distribution_id` (`options.py`). The invalidator is only constructed when a distribution id is configured, so non-CloudFront deployments already skip invalidation cleanly (`output.py`).
- `Boto3ObjectStore` implements a narrow `ObjectStore` protocol (PUT/GET/HEAD/LIST/DELETE) over any boto3 S3 client, and `default_store()` passes `endpoint_url` through — the module already speaks to arbitrary S3-compatible endpoints in principle (`storage.py`).
- Audio is content-addressed and immutable at `assets/media/<sha256>.mp3` with `Cache-Control: public, max-age=31536000, immutable`; mutable discovery files (HTML pages, `feed.xml`, `latest.json`, `catalog.json`, search manifest) are regenerated in place with a short TTL (currently `public, max-age=60` for all mutable objects); `_meta/` state is `no-store` (`output.py`).
- Publishing is stateless and convergent: per-sermon publication state lives in `_meta/publications/<encoded-key>.json`, and the whole site is rebuilt from an S3 scan — no database access inside the module.
- The admin UI already has typed module forms with write-only encrypted secret fields (`GEORG_SECRETS_KEY`/`dbsecret:` storage or `env:` references), a connection-check mechanism (`module.check()`), and a **Rebuild archive** button (`src/georg/web/module_forms.py`, `src/georg/web/modules_admin.py`).

## What is missing

1. **No provider presets or validated R2 configuration.** `endpoint_url` is a free-text field. R2 in particular needs `region="auto"` and boto3 checksum behavior adjustments (`request_checksum_calculation="when_required"`, `response_checksum_validation="when_required"`); the current `default_store()` sets neither, so a naive R2 configuration can fail or silently mismatch. No test or documentation pins this down.
2. **No managed write boundary.** The module writes at `{prefix}index.html`, `{prefix}assets/...` etc. and deletes audio on withdrawal. If pointed at St. Paul's existing bucket with an empty prefix, `index.html` and `assets/` writes could collide with or shadow legacy objects, and withdrawal deletes could in principle touch keys the church considers permanent. There is no design-level guarantee that Georg-managed keys form a strict, enumerable boundary disjoint from legacy content.
3. **No legacy-sermon representation.** The publish flow always requires a local rendition artifact, verifies its bytes, and uploads it. There is no way to represent a sermon whose audio already lives in R2 — referenced read-only with its existing public URL, byte length, and duration — inside the same archive pages and `feed.xml`.
4. **No legacy import workflow in the UI.** Importing historical sermons today would require hand-crafting state objects or re-uploading audio: neither acceptable. There is no UI surface for browsing a bucket prefix, mapping legacy objects to sermon metadata, and importing them.
5. **No feed-migration design.** Moving subscribers from a legacy feed (`podcast.stpaulaustin.org`) to the Georg feed needs `<itunes:new-feed-url>` plus an HTTP 301 at the old feed URL; nothing designs this.
6. **UI-first gaps.** Endpoint/region/bucket/prefix/credentials are all form fields already, but there is no provider preset dropdown, no guided custom-domain setup, and no import wizard — the pieces that make this zero-SSH for a church admin.

## Decision

### 1. Generic S3-compatible backend, one code path (DEC-002 compliant)

The same `static_archive` output module, unchanged in its `OutputTarget` contract, must serve all of:

- a self-hosted church bringing its own **Cloudflare R2**, **AWS S3**, **Backblaze B2**, or **MinIO** bucket;
- a future Georg-hosted Media deployment using Georg-managed R2 with per-church prefixes (ADR 0006 §12).

There is exactly one storage implementation (the existing `ObjectStore`/`Boto3ObjectStore`) and one configuration surface. Provider differences are configuration values and a small amount of client-construction logic — never per-provider branches in the publishing logic. This preserves DEC-002's standalone-first boundary: Georg Media works fully without any Platform or hosted control plane, and a hosted deployment consumes the same generic primitives.

#### 1.1 Provider presets

`StaticArchiveOptions` gains an optional `provider` field — one of `aws`, `r2`, `backblaze`, `minio`, `custom` (default: `custom`, preserving backward compatibility with existing configurations). The provider is a **preset, not a mode**: it pre-fills and validates endpoint/region/addressing-style conventions and selects client-construction options, but the underlying options remain explicit and inspectable in the UI. Presets:

| Provider | `endpoint_url` | `region` | Notes |
|---|---|---|---|
| `aws` | empty | required AWS region | `instance_role` preferred; CloudFront invalidation available |
| `r2` | `https://<account_id>.r2.cloudflarestorage.com` | `auto` | access-key only; no CloudFront invalidation; checksum config below |
| `backblaze` | `https://s3.<region>.backblazeb2.com` | B2 region | access-key only |
| `minio` | church's own URL | typically `us-east-1` or as configured | path addressing often required |
| `custom` | free text | free text | escape hatch for other S3-compatible stores |

Because the access-key-only providers can never use an instance role, `auth_mode`
defaults to `access_key` when the provider is `r2`, `backblaze`, or `minio` and no
explicit `auth_mode` is configured; `aws` and `custom` keep the `instance_role`
default of ADR 0006. The setup form applies the same conditional logic interactively.

#### 1.2 R2 client specifics

When the effective endpoint is R2, `default_store()` must:

- pass `region_name="auto"` — R2 ignores region semantics but boto3 requires a value, and `auto` is R2's documented sentinel;
- construct the boto3 client with `Config(request_checksum_calculation="when_required", response_checksum_validation="when_required")`. boto3's newer default checksum behavior (always calculating CRC32 checksums on PUT) is a known interoperability hazard with S3-compatible stores, and R2's documented guidance is exactly this configuration. This is client-construction configuration, not per-request logic, so the publishing path remains provider-neutral;
- use virtual-host addressing by default (R2 supports it); path style remains selectable.

Equivalent checksum-safe configuration should be applied for Backblaze B2 and MinIO endpoints as well, since the same boto3 default-change hazard applies to non-AWS stores generally. AWS-native endpoints keep boto3 defaults.

#### 1.3 Serving: custom domains, not CDN-proxied bucket URLs

R2 has no CloudFront equivalent in front of it by default; production archives on R2 are served through an **R2 custom domain** (e.g. `sermons.stpaulaustin.org` attached to the bucket), which provides HTTPS, caching at Cloudflare's edge, and — critically — native HTTP `Range` request support with correct `206 Partial Content` responses, so browser audio seeking and podcast-client resume work against the immutable `assets/media/<sha256>.mp3` objects. Georg never proxies or re-serves audio itself; the `<audio>` element points at the public archive URL exactly as today.

`base_url` remains the single source of truth for every generated URL (feed enclosures, sermon pages, `latest.json`). The archive is correct with any serving layer as long as `base_url` reaches the bucket content with correct range, cache, and content-type behavior; the implementation's connection check validates this (§5).

#### 1.4 Cache-Control policy

The existing per-object cache metadata carries over unchanged, with one refinement:

- immutable hashed assets (audio, branding, theme CSS, search chunks/JS): `public, max-age=31536000, immutable` — unchanged;
- mutable HTML/catalog/sitemap/search manifest: short TTL, currently `max-age=60` — unchanged;
- **`feed.xml` specifically: `public, max-age=300`.** Podcast clients poll feeds on their own schedules and many honor cache headers loosely; five minutes is short enough that a newly published sermon appears promptly for practical purposes while avoiding pointless revalidation traffic. This is a small refinement of the current uniform 60-second mutable TTL, justified because feed freshness matters more than page freshness.

**Why RSS does not need per-request dynamic generation:** `feed.xml` is a pure function of the set of published sermon state objects, and that set changes only when a publish/rebuild/withdrawal job runs — never when a reader fetches the feed. Regenerating a static `feed.xml` at the end of each publish is therefore exactly equivalent to serving it dynamically, minus the compute, the always-on server, and the attack surface. This is the core reason the whole archive can be static: every artifact readers consume is a deterministic projection of state that changes only at publication time.

#### 1.5 CloudFront invalidation is already optional

When `cloudfront_distribution_id` is unset, no invalidator is constructed and publishing relies on short TTLs — correct behavior for R2/custom-domain deployments. No change needed; the ADR records this as intended design, and the connection check must not treat a missing distribution id as a warning for non-AWS providers.

#### 1.6 R2 custom domains serve from the bucket root — reconciling with `prefix`

An R2 custom domain maps the hostname to the **bucket root**: `https://sermons.example.org/<key>` serves the object at `<key>` exactly. This interacts with `prefix` in three deployment shapes:

1. **Dedicated bucket, empty prefix (the normal self-hosted case).** Keys and URLs align one-to-one; nothing to reconcile. This is the recommended shape for any church that controls its own bucket, including St. Paul *if* a fresh bucket were acceptable.
2. **Prefixed install in a shared or legacy bucket.** Georg writes under `prefix` (e.g. `georg/`), so the public URL of a sermon page is `https://host/georg/sermons/...`. Two clean ways to make pretty URLs:
   - **Accept the prefix in URLs.** Set `base_url = https://host/georg` — URLs carry the prefix but everything is consistent and zero infrastructure is required. `base_url` is already prefix-aware in principle because it is just the canonical root prepended to generated paths; the implementation must verify that all URL generation treats `base_url` as the complete root including any path segment (trailing-slash normalization already exists).
   - **Cloudflare Transform Rules (or equivalent edge rewrite).** A rule on the custom domain's zone rewrites `https://sermons.example.org/(.*)` → `https://sermons.example.org/georg/$1` before resolution, so public URLs are clean while keys stay prefixed. This is church-infrastructure configuration, documented but never required: option (a) must always work with zero edge configuration.
3. **Future hosted multi-tenant** (ADR 0006 §12) already assumes `prefix = <church_uuid>/` with routing handled outside Georg; unchanged.

The implementation constraint is narrow: every generated URL must derive from `base_url` + key path with exactly one consistent join rule, and the connection check must verify a known object round-trips through `base_url` before the output can be enabled.

### 2. Legacy-bucket safety: the managed write boundary

St. Paul's existing bucket contains legacy objects at arbitrary keys (legacy audio files, the legacy site's own HTML/feed) that must **never** be modified, overwritten, or deleted, and existing public URLs (including whatever `podcast.stpaulaustin.org` currently redirects or serves) must keep working.

The design rule is a strict, enumerable **managed write boundary**:

1. **Georg-managed keys are exactly and only the keys under the configured `prefix`.** When the bucket is shared with legacy content, the UI requires a non-empty prefix (recommended default `georg/`); the output refuses to enable against a bucket that already contains objects at keys the module itself would write (collision check in §5).
2. **No key outside the prefix is ever written or deleted by any module operation** — publish, rebuild, withdrawal, garbage collection, or import. Withdrawal already deletes only the audio object referenced by the sermon's own state, which lives under the prefix; this invariant is now documented as a hard boundary and tested by property, not by inspection of individual call sites.
3. **The build manifest and publication states under `_meta/` enumerate everything Georg manages.** Anything in the bucket outside `{prefix}` is invisible to the module's write path. The state scan already lists only `{prefix}_meta/publications/`; this design extends the same discipline to reads of legacy content (§3), which are explicit HEAD/GET of individual known keys, never prefix-wide operations outside the managed boundary.
4. **Refusal on collision.** Before first publish (and in the connection check), the module HEADs the keys it is about to write at the boundary root — `{prefix}index.html`, `{prefix}feed.xml`, `{prefix}_meta/build.json` — plus verifies `{prefix}` does not shadow legacy keys that legacy serving depends on (the admin confirms this mapping in the import wizard; Georg cannot know legacy semantics automatically). If any of those keys already exist with content not produced by this module (no `_meta/build.json` or no matching manifest hash lineage), the output refuses with a plain-language error rather than overwriting. Retried publishes after the first successful build never re-trigger the refusal because the manifest proves ownership.
5. **Legacy redirects stay intact** because Georg never touches the legacy site, its DNS, or its objects. Migration, when the church chooses it, is an explicit later act (§4).

In a shared bucket the credentials Georg uses should additionally be scoped by bucket policy/IAM to `prefix` writes where the provider supports it (R2 API tokens support per-prefix permissions) — defense in depth, documented in setup guidance but not required for correctness, since correctness rests on the write boundary itself.

### 3. Read-only legacy audio referencing and import

#### 3.1 Design intent

A historical sermon whose audio already lives in the bucket at a legacy key (e.g. `audio/2015-03-01-sermon.mp3`) must be publishable into the Georg archive — its own sermon page, inclusion in browse indexes, and an item in `feed.xml` — **without re-uploading, copying, moving, or modifying the audio object**, and without changing its existing public URL. Churches keep one copy of their history; existing links into legacy audio keep working.

#### 3.2 State representation

The per-sermon publication state schema gains an alternative audio representation (schema version bump to `2`, with a tested migration/no-migration-needed read path for schema `1` states, since schema-1 states already carry only Georg-managed audio):

```json
"audio": {
  "key": "audio/2015-03-01-sermon.mp3",
  "external": true,
  "url": "https://podcast-files.stpaulaustin.org/audio/2015-03-01-sermon.mp3",
  "size": 24117248,
  "mime": "audio/mpeg",
  "duration_ms": 1830000
}
```

Semantics of `external: true`:

- `key` is informational provenance only — where the bytes happen to live. The module **never writes or deletes it**. Withdrawal of an external-audio sermon performs every step of the ADR 0006 tombstone lifecycle *except* the audio-object deletion.
- `url` is the canonical public audio URL used in the HTML player and the RSS enclosure. It is captured at import time and treated as immutable: the value proposition of legacy referencing is that existing public URLs are never altered. The URL must be absolute HTTPS and must not point at Georg itself.
- `size`, `mime`, `duration_ms` feed the RSS enclosure (`length`/`type`) and `<itunes:duration>` exactly as for native publications. Byte length is verified by HEAD at import time; duration comes from the import workflow (§3.3) since Georg must not download the object just to measure it.
- There is deliberately **no `sha256`** on external audio: Georg never reads the bytes, so it cannot honestly claim a hash. RSS does not require one. If the bytes are ever re-ingested through the normal pipeline, the sermon becomes a normal native publication with content-addressed audio instead.

Publication states for imported sermons use a normal publication key namespaced for imports (e.g. `georg:<church>:legacy-import:<slug-or-id>:<target>`), so they participate identically in `_scan_states()`, slug allocation, browse pages, search, catalog, and `latest.json` eligibility. A legacy sermon is indistinguishable from a native sermon in the rendered archive except that its audio URL points at the legacy public location.

#### 3.3 Import workflow (UI-only, zero SSH)

A new **Import legacy sermons** workflow on the static archive output's admin page:

1. **Browse/list.** The admin enters a legacy key prefix within the same bucket (e.g. `audio/`) — or, for audio served from a *different* bucket/host, pastes URLs or uploads a small CSV (`url, date, title, preacher, duration`). For same-bucket listing, the UI lists objects under the given legacy prefix (read-only LIST, explicitly outside the managed write boundary, which is why reads are design-sanctioned as individual object metadata reads). Pagination/filtering for large buckets.
2. **Per-item metadata entry.** For each selected object: service date (required), title (required), optional preacher/series/scripture/summary. Duration auto-fills where the object metadata or a HEAD-derived probe can't supply it by manual entry in minutes/seconds; byte length is always taken from HEAD. Batch editing affordances (paste dates/titles as lines) keep hundreds of sermons practical, but every row is visible and editable before commit.
3. **Audio URL resolution.** For same-bucket imports the public URL is derived from a configured **legacy base URL** (e.g. `https://podcast-files.stpaulaustin.org/`) joined to the legacy key — a separate explicit option, never guessed from `base_url`, because legacy audio may be served from a different hostname than the archive. For external-host CSV imports the URL is taken verbatim. The workflow HEAD-verifies every URL (status 200 or 206, expected byte length, audio content type) before import and reports failures per row; nothing is written for failed rows.
4. **Import commit** enqueues a normal publish-family job that writes publication states with `external` audio and triggers one site rebuild. The job is idempotent: re-running the same import updates metadata but never duplicates sermons (deduplication by publication key derived from the legacy key/URL hash).
5. **Review surface.** After import, sermons appear in the archive like any other. Corrections happen through the same import screen (edit metadata, re-run) — not through the review pipeline, since there is no local artifact and nothing to reprocess. A withdrawal of an imported sermon tombstones it without touching audio (§3.2).

Imported sermons carry no transcript initially (none exists). Transcript support for legacy audio — which would require downloading and transcribing through the normal pipeline as a *new native sermon* — is explicitly out of scope; the design notes it as the migration path for churches that want transcripts for their back catalog.

### 4. Podcast feed migration

Moving existing subscribers from a legacy feed (e.g. `podcast.stpaulaustin.org/feed.xml` or whatever the legacy site serves) to the Georg archive feed is a deliberate, explicit, admin-initiated act:

1. The Georg archive feed URL is stable: `{base_url}/feed.xml`.
2. When the church is ready, the standard migration is: serve **HTTP 301 Moved Permanently** from the legacy feed URL to the new feed URL, and include `<itunes:new-feed-url>` in the *new* feed for a transition period. Apple Podcasts and most major clients honor the 301 by updating subscriptions in place; the `itunes:new-feed-url` tag covers clients that re-fetch the old URL through intermediaries.
3. Georg's side of this is minimal: `feed.xml` gains an optional `<itunes:new-feed-url>` element pointing at itself, controlled by a UI checkbox (**Podcast feed migration mode**) with copy explaining when to enable it (while migrating subscribers from a legacy feed) and that it can be left enabled harmlessly. Georg cannot create the 301 at the legacy host — that is church infrastructure, documented step-by-step in `docs/static-archive.md` for the common cases (Cloudflare redirect rule for R2/custom-domain-hosted legacy sites, web server redirect for hosted legacy sites).
4. Because legacy sermon audio keeps its original URLs in the migrated feed, existing subscribers' already-downloaded episodes and episode URLs remain valid throughout the migration; only the feed URL itself moves.

### 5. UI-first configuration (hard requirement)

Every operation in this ADR is performable through the Georg web UI by a non-technical church admin. Zero SSH, zero hand-edited `georg.toml`, zero manual object-store operations. Concretely:

- **Provider preset dropdown** in the output's typed form (`aws` / `r2` / `backblaze` / `minio` / `custom`). Selecting a preset pre-fills endpoint pattern, region behavior, and addressing style, and adjusts help text per provider (e.g. for R2: where to find the account id, how to create an API token scoped to the bucket, that `region` stays `auto`).
- **All connection options are form fields**: endpoint URL, region, bucket, prefix, base URL, legacy base URL, custom-domain guidance, credentials. Credentials remain write-only encrypted secrets (`dbsecret:` under `GEORG_SECRETS_KEY`) or `env:` references — unchanged mechanism, unchanged portability.
- **Test connection** (extending the existing `module.check()` surface) performs, and reports plainly in the UI:
  1. bucket reachable and credentials valid (LIST with `MaxKeys=1` scoped to the prefix);
  2. write permission inside the boundary: PUT + HEAD + DELETE of a single probe object under `{prefix}_meta/` — never anywhere outside the prefix;
  3. public serving check: GET of a probe object through `base_url` verifying status, content-type, and — for audio correctness — a `Range` probe expecting `206 Partial Content` (warn-only, since some deployment shapes legitimately serve through layers that buffer ranges; audio seeking degrades but nothing breaks);
  4. collision check (§2.4) for first-time setup;
  5. optional CloudFront reachability only when a distribution id is configured.
- **Legacy import wizard** as in §3.3, entirely in the web UI.
- **Rebuild archive** continues to cover imported sermons automatically because rebuild derives everything from publication states.
- **Export/import portability:** provider, endpoint, prefix, base URLs, and all non-secret options flow through `georg export`/`import` exactly as today; secrets remain encrypted with `GEORG_SECRETS_KEY` and are re-enterable in the UI on the target instance. Imported legacy publication state itself lives in the bucket, so moving a Georg instance loses nothing about the archive — this is already true by ADR 0006's stateless design and is preserved.

### 6. Implementation plan (Lite-sized PRs)

Design-only ADR; implementation in focused PRs after acceptance. Ordering groups independent seams first.

- **PR 1 — Provider presets and hardened client construction.** `provider` option with validation, per-provider defaults, R2 region `auto` + checksum-safe boto3 `Config` for non-AWS endpoints, `feed.xml`-specific `max-age=300`, connection-check extension (probe PUT/HEAD/DELETE inside prefix, range probe, collision check), provider-aware admin help text and docs update.
- **PR 2 — Write-boundary enforcement.** First-publish ownership refusal via `_meta/build.json` lineage, non-empty-prefix requirement when the bucket is non-empty outside the prefix, property tests proving no write/delete outside the prefix for every module operation including withdrawal and rebuild.
- **PR 3 — External audio publication states.** Schema v2 states with `external` audio, rendering/RSS support for external enclosures (`url`, `size`, `mime`, `duration_ms`; `<itunes:duration>`), withdrawal semantics without audio deletion, `<itunes:new-feed-url>` migration-mode checkbox.
- **PR 4 — Import wizard UI.** Legacy object listing/metadata entry/CSV path, HEAD verification, idempotent import job, re-import editing, docs with the end-to-end St. Paul walkthrough including the 301/`<itunes:new-feed-url>` migration steps.

PRs 1–2 are independent of 3–4 and can land in either order; PR 4 depends on PR 3.

### 7. Acceptance criteria for the implementation as a whole

1. A church admin can configure a static archive on Cloudflare R2 — bucket, credentials, custom domain — entirely through the web UI, guided by provider-specific help, with a passing connection check, never touching a terminal.
2. The same output module, unmodified in contract, works against AWS S3, R2, Backblaze B2, and MinIO in offline-fake-backed tests parameterized by provider.
3. Pointed at a bucket containing pre-existing legacy objects, the module never writes or deletes outside its prefix under any operation, proven by property tests recording every write/delete key.
4. First-time setup against a bucket with colliding root keys refuses with a plain-language error rather than overwriting.
5. Imported legacy sermons render in pages and `feed.xml` with their original public audio URLs, correct byte lengths, and durations; the audio objects are never uploaded, copied, or deleted; withdrawal of an imported sermon leaves its audio object untouched.
6. Re-running an import is idempotent; editing metadata re-publishes without touching audio.
7. Feed migration mode emits `<itunes:new-feed-url>`; docs give exact 301 instructions.
8. `georg export`/`import` round-trips the full configuration (secrets re-enterable); an archive survives instance migration with zero re-import because state lives in the bucket.
9. All secrets remain encrypted write-only fields; no credential or legacy object content ever appears in logs, state objects, or generated pages.

### 8. Offline test strategy

All tests offline and deterministic, extending the ADR 0006 strategy:

- in-memory fake `ObjectStore` recording every mutating call key — the write-boundary property test asserts all keys start with the configured prefix across publish/rebuild/withdrawal/import/GC scenarios;
- provider-parameterized client-construction tests asserting region/endpoint/checksum-config wiring (boto3 client construction injected/faked, no network);
- golden/structural RSS assertions for external enclosures: correct `length`, `type`, `<itunes:duration>`, original URL, and `<itunes:new-feed-url>` presence in migration mode;
- schema v1→v2 coexistence: archives with mixed native/imported states build deterministically;
- import-job idempotency: same inputs → same object set, no duplicate publication states;
- collision refusal: pre-seeded foreign keys at boundary positions produce the refusal error and zero writes;
- HEAD-verification failure matrix in the import wizard (404, wrong size, non-audio content type) with per-row reporting and no partial writes;
- browser/UI tests (playwright, per repo convention) for the preset dropdown, connection-check reporting, and the import wizard happy path.

### 9. Open decisions for architect review

1. **Import without duration:** for legacy objects where duration is unknown and the admin doesn't supply it, should the RSS item omit `<itunes:duration>` (tolerated by clients) or should import require duration outright? Proposal: omit, since accurate duration requires downloading audio Georg deliberately never reads.
2. **Duration probing:** optionally measure duration by range-fetching only the MP3 header frames? Rejected by default as fragile across codecs — but is a small, bounded "probe duration" button (downloads the object once, in the UI, explicitly) acceptable as an opt-in convenience, given it violates the strict never-read rule in spirit though not in letter?
3. **Shared-bucket vs. fresh bucket for St. Paul:** even though coexistence is safe by design, is the operationally simpler path — a fresh dedicated bucket plus legacy audio left in place in the old bucket, imported read-only across buckets via public URLs — preferable for the first deployment? The design supports both; the choice is per-church, but the recommended default matters for docs.
4. **Legacy base URL per-import vs per-output:** one `legacy_base_url` option on the output (simple, covers the common one-legacy-site case) vs. a URL prefix mapping table (flexible, more UI complexity). Proposal: single field in V1.
5. **`<itunes:new-feed-url>` retention:** some guidance recommends eventually removing the self-referencing tag after migration completes. Proposal: leave the checkbox semantics to the admin with docs guidance, since harm is negligible — confirm acceptable.

## Consequences

- The static archive becomes deployable for real churches with real history: R2-first, generic across S3-compatible stores, no re-upload of existing audio, no broken legacy URLs.
- The managed write boundary turns "be careful in a shared bucket" from a hope into a tested invariant.
- Church admins never need a terminal: provider presets, test-connection, import wizard, migration checkbox are all UI surfaces.
- The module contract, stateless-publishing model, and security posture of ADR 0006 are preserved unchanged; all additions are configuration, client construction, state-schema extension, and UI.
- Cost stays minimal: no duplicated storage for legacy audio, no CDN compute, R2's zero egress fees benefit audio-heavy churches.
