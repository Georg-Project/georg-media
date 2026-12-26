# 0006. Optional static sermon archive on S3 and CloudFront

**Status:** Proposed

## Context

Georg is not an archive: its own data directory is working storage with a retention limit, while long-term preservation and public distribution belong to outputs (ADR 0003). Churches nevertheless need a stable public place where approved sermons remain available after Georg's working files are cleaned up.

The reference AWS deployment deliberately stops its EC2 instance when idle. That is appropriate for the review UI and processing worker, but it is a poor way to serve public sermon traffic:

- The instance normally sleeps after its configured idle interval (the reference deployment uses about 15 minutes), while sermon readers and podcast clients arrive at all hours.
- Public visitors cannot be allowed to wake the instance: wake-on-demand is for reviewers, and exposing it to anonymous traffic would create both cost and abuse exposure.
- Even when a reviewer may wake Georg, a public reader should not wait for EC2 boot, container startup, DNS propagation, and certificate renewal.
- Serving public files from Georg would expose the same host as its web session cookies, authentication endpoints, database-backed application, and administrative surface.

A static object store behind a CDN solves a different problem than Georg's application server. It can serve approved public objects continuously while Georg is stopped, with no server-side application, database, cookies, or login surface. Storage and request costs are small at congregational scale, and the archive remains available even during Georg maintenance or a complete application outage.

The archive should also remain an ordinary Georg output. It must implement the `OutputTarget` boundary in `georg.core.contracts`, be configurable through `/admin/inputs-outputs` under ADR 0004, and have no dependency on any central hosting control plane. The same output module must work for a self-hosted church AWS account, a non-AWS S3-compatible deployment, and a future multi-church hosted environment.

## Decision

Add an optional output module of type `static_archive` that publishes an approved sermon rendition and transcript as a static website in a private S3 bucket behind CloudFront. The site is normally public at a church-controlled name such as `sermons.CHURCHDOMAIN`. The output is off unless configured; Georg's existing WordPress, SFTP, and Drive outputs are unaffected.

This ADR records the design only. Implementation code, templates, database changes, and CloudFormation changes are left to later focused pull requests.

### 1. Why a static archive, not the Georg EC2 application

1. **Availability while Georg sleeps.** S3 and CloudFront serve the archive 24 hours a day. The EC2 instance may stop after its configured idle interval without affecting readers, podcast clients, or search engines.
2. **No public wake path.** Archive traffic never touches the wake Lambda or the Georg origin. Anonymous visitors therefore cannot start the instance, and the existing wake page remains an operator/reviewer mechanism rather than public infrastructure.
3. **Zero wake latency.** Reads are cache hits or object-store reads; there is no boot sequence in the public path.
4. **Security isolation.** The public path has no web application, SQLite database, session cookies, admin credentials, review authentication, or writable API. Georg writes objects with one set of credentials; readers receive only the objects CloudFront is allowed to serve.
5. **Near-zero idle cost.** There is no always-on compute for serving. Cost is dominated by stored audio bytes, CDN requests, and egress, all proportional to use.
6. **Correct architectural boundary.** Publication is already an output concern. The archive is implemented as an `OutputTarget`, not as a second application or a feature of the review web server.
7. **Retention independence.** Georg may delete local working files under `[retention]` while the approved public archive persists because the archive is the preservation output.

### 2. Architecture and request path

The public architecture is:

```text
reader / podcast client
        │
        ▼
sermons.CHURCHDOMAIN  ── CloudFront distribution ── private S3 bucket
        │                         ▲
        │                         └── Origin Access Control (OAC)
        │
        └── no route to Georg EC2, its database, or its admin UI
```

- The bucket blocks all public access, uses bucket-owner-enforced ownership, encrypts objects with SSE-S3, denies insecure transport, and has no public bucket policy or public ACLs.
- CloudFront reads the bucket through OAC. The bucket policy allows only the distribution's service principal to read objects.
- HTTPS uses an ACM certificate on the archive hostname. CloudFront redirects HTTP to HTTPS and uses a modern TLS policy.
- A small viewer-request CloudFront Function rewrites directory URLs to their index objects (`/` → `/index.html`, `/sermons/<slug>/` → `/sermons/<slug>/index.html`) and rejects any normalized path containing an internal `_meta` segment, whether the deployment uses a dedicated bucket root or a per-church prefix. It performs no per-request computation involving secrets and does not contact external services.
- A CloudFront Response Headers Policy supplies security headers, including CSP, because S3 objects cannot conveniently carry a uniform policy for every generated page.
- Georg's output module writes to S3 using the S3 API. CloudFront is read-only for the public and is never used as a write proxy.

CloudFront is the AWS reference edge. The object-writing half of the module is S3-compatible so non-AWS installations can use another object store and CDN; CloudFront invalidation is optional and disabled when no distribution id is configured.

### 3. Bucket layout

All object keys are lowercase ASCII, deterministic, and rooted at an optional configured prefix. Keys are shown without a leading slash because they are S3 object keys; viewer URLs add the leading slash. A typical self-hosted installation uses an empty prefix:

```text
index.html                                # home page
sermons/<yyyy>/<stable-slug>/index.html   # one canonical page per sermon
preachers/<slug>/index.html               # generated browse pages
series/<slug>/index.html
years/<yyyy>/index.html
scripture/<normalized-reference>/index.html
catalog.json                              # compact client-side filter catalog
feed.xml                                  # podcast RSS
sitemap.xml
robots.txt
assets/media/<sha256>.mp3                 # immutable public sermon audio
assets/branding/<kind>-<sha256>.<ext>     # immutable logos/icons/fonts
assets/theme/theme-<sha256>.css           # immutable generated theme CSS
assets/search/<sha256>.json               # immutable search chunks
search/index.json                         # short-TTL search manifest
_meta/publications/<encoded-key>.json     # internal per-sermon publication state
_meta/build.json                          # internal build manifest
```

The exact first layout iteration may add static pagination where needed, but it must keep these properties:

- **Stable sermon URLs.** The slug is allocated on first publication from the service date and title, with a short hash of the publication key when needed to avoid collisions. It is stored in the per-sermon state object and does not change when the title is edited. Stable links matter more than perfect slugs.
- **Content-addressed immutable assets.** Audio, branding images, fonts, generated theme CSS, and search chunks include their content hash in the key. Updated content gets a new object key rather than overwriting a cached object.
- **Mutable generated discovery files.** HTML pages, `catalog.json`, RSS, sitemap, and search manifests are generated objects and may be replaced in place because they are either unhashed navigation endpoints or need stable URLs.
- **Internal state is not public content.** `_meta/` objects are needed by the output for stateless rebuilding. They contain only data approved for publication, never secrets or unpublished working material. The CloudFront Function denies direct viewer access to this prefix even though the bucket itself remains private.

#### Cache behavior

Object writes set explicit cache metadata:

| Object kind | Cache-Control |
|---|---|
| Hashed media, branding, fonts, theme CSS, search chunks | `public, max-age=31536000, immutable` |
| HTML pages, `catalog.json`, `feed.xml`, `sitemap.xml`, search manifest | `public, max-age=60` |
| Internal `_meta/` state | not served to viewers; write with `no-store` or a restrictive cache header as defense in depth |

HTML receives a short TTL because sermon corrections, feed updates, and re-themes should appear quickly without requiring a full-distribution invalidation. Immutable assets receive a one-year cache lifetime because a content change necessarily changes their URL. CloudFront compression is enabled for compressible types.

### 4. Static site features in V1

V1 is a public archive, not a church CMS replacement. It provides:

1. **Home/index page.** Archive title, church identity, recent sermons, and links into browse views.
2. **Per-sermon pages.** Title, service date, preacher, series, occasion, Scripture references, summary, an HTML audio player for the published sermon rendition, duration/file metadata when known, and the formatted transcript.
3. **Browse and filter.** Static preacher, year, series, and Scripture index pages plus a compact `catalog.json` containing only public metadata needed for instant client-side filtering. The static pages remain useful without JavaScript; `catalog.json` makes filtering fast when JavaScript is available. Because Scripture references are free-form, V1 groups exact normalized references and additionally groups confidently parsed book/chapter prefixes; references that cannot be parsed conservatively remain searchable exact strings rather than being guessed at.
4. **Podcast RSS.** `feed.xml` with one item per published sermon, a stable non-permalink GUID derived from the publication key, the audio enclosure URL, byte length, MIME type, publication date, title, summary, and duration when present in the artifact metadata. The feed contains public archive URLs only.
5. **`sitemap.xml` and `robots.txt`.** Canonical public URLs for discoverability, with internal paths excluded.
6. **Full-text transcript search.** A static search implementation; no server-side search service and no per-request compute. The alternatives are compared in §9.
7. **Church branding.** Logo/favicons, constrained color tokens, main-site typography discovery with curated font presets as fallback, archive title, and a link back to the church's main website as described in §7.
8. **Accessible plain HTML.** Semantic headings, keyboard-visible focus states, sufficient color contrast, descriptive links, transcript text as real HTML text, and an audio element using the browser's native accessible controls.

The generated pages must be deterministic for fixed input and module/version settings. Deterministic output makes tests stable and lets publishing skip unchanged objects reliably.

### 5. Output module configuration

The output follows ADR 0004: it is added, edited, disabled, versioned, restored, and tested at `/admin/inputs-outputs`. Its configured output normally requests the `sermon` rendition and `transcript = true`. A rendition other than the sermon can be allowed only if explicitly intended; the archive's default must not accidentally publish full service recordings.

Proposed options:

| Option | Meaning |
|---|---|
| `bucket` | Target bucket name. May be an `env:NAME` reference. |
| `region` | AWS region or S3-compatible region value. |
| `prefix` | Optional key prefix, normalized without leading slash. Empty for a dedicated bucket; `<church_id>/` in a shared hosted bucket. |
| `base_url` | Canonical public site root, e.g. `https://sermons.example.org`. Required so feed, sitemap, and media URLs never depend on request context. |
| `timezone` | Optional IANA zone used with `service_time` for display and RSS timestamps; defaults to the instance timezone passed when core constructs the output. |
| `cloudfront_distribution_id` | Optional distribution used for targeted invalidations. Empty for no invalidation support. |
| `auth_mode` | `instance_role` (default) or `access_key`. |
| `access_key_id` / `secret_access_key` | Optional scoped credentials for non-AWS or non-instance-role use, normally `env:NAME` references or DB-encrypted secrets under ADR 0004. |
| `endpoint_url` | Optional S3-compatible endpoint, e.g. Cloudflare R2 or another compatible store. Empty for AWS. |
| `addressing_style` | Optional `virtual` or `path` style where required by the compatible store. |
| `archive_title` | Public archive title. |
| `church_name` | Church display name used in headings, metadata, and feed ownership text. |
| `church_url` | Optional main website URL for the "Back to <Church Name>" link. |
| `logo_asset` / `favicon_asset` / `apple_touch_icon_asset` / `body_woff2_asset` / `heading_woff2_asset` | Optional references to validated assets managed by the admin UI or automatic discovery (§7). |
| `theme` | Structured color/font token choices plus sanitized discovered typography names and body size (§7), never arbitrary CSS. |
| `feed_title` / `feed_description` / `feed_language` / `feed_owner_email` | Optional podcast metadata. Owner email is public and therefore must be entered deliberately, never copied from a secret. |
| `transcript` behavior | Uses the output-level `transcript` checkbox; pages omit transcript sections cleanly when absent. |

V1 supports exactly one public audio rendition per archive output, defaulting to `sermon`; configuring zero or several renditions is rejected rather than guessing. `base_url` must be an absolute HTTPS URL outside local test configurations and is normalized without a trailing slash. No option may contain a private source URL, reviewer credential, database path, or secret plaintext. Secret fields are declared write-only for the ADR 0004 form system so they can be stored encrypted with `GEORG_SECRETS_KEY` or left as `env:NAME` references.

The module writes its own internal publication-state schema/version stamp; that is implementation metadata, not an administrator-editable option. A future incompatible layout migration must be explicit and tested.

### 6. Stateless publishing inside the `OutputTarget` boundary

Output modules must not import the database, job queue, artifact store, web layer, or other modules. The static archive honors that boundary strictly. It receives only its configuration and the `PublicationRequest` passed to `publish()`. S3 is therefore both the publication destination and the module's own public-state store.

#### Per-sermon publication state

For each publication key, the module stores a JSON object at:

```text
_meta/publications/<url-encoded-publication-key>.json
```

The object is a complete *publication representation*, not a database mirror:

```json
{
  "schema": 1,
  "state": "published",
  "publication_key": "georg:<church-uuid>:sermon-<id>:<target>",
  "slug": "2026-11-01-great-expectations-a1b2c3",
  "canonical_path": "sermons/2026/2026-11-01-great-expectations-a1b2c3/",
  "service_date": "2026-11-01",
  "metadata": { "title": "…", "preacher": "…", "scripture": ["…"] },
  "summary": "…",
  "transcript_markdown": "…",
  "audio": {
    "key": "assets/media/<sha256>.mp3",
    "sha256": "…",
    "size": 123456,
    "mime": "audio/mpeg",
    "duration_ms": 1234000
  },
  "content_hash": "…",
  "first_published_at": "…",
  "updated_at": "…"
}
```

This object intentionally contains only information approved for public display. It must not contain approver identity unless explicitly wanted as public metadata, internal artifact paths, service source identifiers, fields the reviewer chose to skip, secrets, or unpublished media references.

`find_existing(publication_key)` reads this object. It returns an `ExternalRef` when either a published or tombstoned state object exists, because both represent the same logical external publication. The state object key is the stable external id and the canonical sermon page URL is the external URL.

#### Publish flow

`publish(request)` performs a convergent, idempotent update:

1. Validate that the required rendition exists and matches its `ArtifactRef` size and SHA-256 before uploading.
2. Read any existing per-sermon state object for `request.publication_key`.
3. Allocate or reuse the stable slug/canonical path. First publication allocates it; later publications always reuse it.
4. Upload the sermon audio to `assets/media/<sha256>.mp3` if not already present with the expected size/hash metadata. Because the key is content-addressed, retries are harmless and re-publication never duplicates unchanged audio.
5. Render the public transcript and metadata using safe, deterministic templates. Treat Markdown as untrusted input: disable raw HTML, escape text, and allow only a conservative set of elements and safe link schemes.
6. Compare the new public representation with the stored one, honoring `request.previous` and `request.skip` where those represent fields the reviewer chose not to overwrite. Static archive objects are not human-editable like WordPress posts, so conflict detection is simpler than the WordPress output, but the module must still not resurrect fields explicitly skipped by the reviewer.
7. Write or update the per-sermon state object.
8. Read all `_meta/publications/*.json` objects in the configured prefix and derive the complete site model. This scan replaces any database access. At congregational scale (hundreds or thousands of small JSON objects) it is acceptable; it is deterministic and can be optimized later without changing the boundary.
9. Generate deterministic per-sermon HTML, browse pages, home, catalog, feed, sitemap, search index/chunks, theme assets, and the proposed object manifest.
10. Compare object hashes with `_meta/build.json`; upload only new/changed objects. Before changing public objects, a build based on a completed manifest first rewrites that manifest with `complete=false`, so an interruption cannot leave the prior completion record falsely certifying a partially overwritten generation. A completed build manifest is authoritative during ordinary publish/withdrawal builds, so unchanged objects need no per-object HEAD verification; explicit rebuilds and incomplete manifests verify existing objects and repair missing or drifted bytes. Hashed immutable assets are skipped when already present.
11. Write files in dependency order: hashed `assets/` first, sermon pages next, browse pages next, then home/catalog/feed/sitemap/search manifest. Uploading referenced theme and branding assets before any HTML prevents edge caches from negatively caching a new asset URL during a partial deploy.
12. If a CloudFront distribution id is configured, create one batched invalidation containing only changed short-TTL viewer paths. Never invalidate immutable media or other content-addressed assets. Where the directory-rewrite function can cache both a directory URL and its `index.html` form, the planner includes both targeted forms rather than relying on assumptions about which one populated the cache; it does not use broad wildcard invalidations. Repeating an invalidation is harmless, so this step happens before the completion record.
13. Write `_meta/build.json` last as the completion record, including the invalidation batch id when one was created.
14. Return an `ExternalRef` for the canonical sermon page.

S3 gives atomic single-object PUTs but not multi-object transactions. A crash can therefore leave a briefly inconsistent generation. That is acceptable because publication is convergent: retrying the same publication reconstructs the same desired state and completes missing writes. The build manifest is written last so a partial build is never recorded as complete.

#### Serialization and concurrent jobs

Catalog, feed, home, and search objects are shared across all sermons, so two publishers must not regenerate them concurrently from overlapping but incomplete scans. Portable S3-compatible storage does not give Georg a universal compare-and-swap or lease primitive, and the module must not invent a database of its own. Serialization is therefore a core job-scheduling requirement rather than hidden module state: at most one publish, rebuild, or withdrawal job may run for a given configured static-archive output at a time. Georg's normal single-worker deployment already satisfies this; if the job runner later parallelizes publication jobs, it needs a per-output mutex or job key before enabling this module. Retrying the same job remains safe, and jobs for different prefixes or buckets may run concurrently.

#### Why storing state in S3 is not a hidden database dependency

The module is still DB-free. It does not know sermon ids, revisions, approvals, publication rows, or SQLite. The publication key is the only identity it needs. Storing the public representation beside the public output lets the module:

- regenerate catalog/index/feed data after Georg's retention cleanup deletes local files;
- retry an interrupted publish without asking the core for historical state;
- rebuild HTML after a branding or template change without re-uploading audio;
- preserve stable URLs when titles or metadata change;
- operate identically in self-hosted and future hosted environments.

`request.previous` remains useful for efficient field comparison, but correctness does not depend on SQLite being available after publication because S3 carries the public state needed for regeneration.

#### Republish, rebuild, and re-theming

A normal re-approval/re-publish updates the same canonical sermon page and regenerates only affected discovery files. Audio is reused when its SHA-256 is unchanged. Changed audio receives a new content-addressed object. Because those objects were already public and storage is small at congregational scale, V1 may retain superseded media initially; any later garbage collection must be a deliberate rebuild operation with a grace period and must delete only objects unreferenced by every publication state in the same prefix. It must never treat an unreferenced object as proof of withdrawal by itself.

A branding-only change should not require republishing every sermon through the pipeline. The implementation should expose an optional module-level `rebuild()` capability in addition to the required `OutputTarget` methods. The core can invoke it from a small output-maintenance job when archive branding/theme configuration changes or when an admin presses **Rebuild archive**. `rebuild()` scans the same S3 publication state, regenerates shell HTML/CSS/assets/catalog/search/feed, and performs targeted invalidation. It uploads no audio whose hash is already present. This is an additive capability detected at runtime; it does not weaken or replace the existing `OutputTarget` contract.

#### Tombstone and unpublish lifecycle

The static archive needs an explicit withdrawal representation even though Georg's current core does not yet expose a general unpublish workflow for any output.

The per-sermon state object therefore supports:

```json
{ "state": "withdrawn", "withdrawn_at": "…", "publication_key": "…" }
```

A withdrawal operation:

1. reads the current publication state and deletes the audio object when no other published state object references the same content hash (deleting a missing object is a successful retry);
2. rewrites the state object as withdrawn, retaining only the publication key, canonical path, minimal title/date metadata needed for administration, and withdrawal time; the tombstone state does not retain the transcript, summary, full metadata payload, or audio object reference;
3. replaces the sermon page with a plain, no-index tombstone saying the sermon is no longer available;
4. omits the sermon from home, browse indexes, `catalog.json`, RSS, sitemap, and search;
5. invalidates the changed short-TTL paths;
6. leaves enough internal state for a later authorized re-publish to reuse the same stable URL rather than minting a duplicate.

Normal publishing never invalidates immutable media. Applying that rule literally to withdrawal means an already-cached audio object can remain available at a CDN edge by its direct hashed URL until the cache entry expires, even after S3 deletion and page removal. That is materially different from a downloaded copy, which can never be recalled. This ADR therefore treats edge-cache behavior as an explicit withdrawal-semantics question below rather than silently weakening the "never invalidate immutable media" rule.

Because a purely static site cannot run application logic at request time, the initial tombstone page may be an ordinary `200` HTML response with `noindex` rather than a true application-generated `410`. This is a static-hosting tradeoff. If a later CDN design can reliably serve `410` for withdrawn paths without adding compute or coupling, it may do so as an implementation refinement.

The existing `OutputTarget` protocol has no `unpublish` method, and V1 of the archive should not pretend that removing approval or purging local files is an unpublish signal. The implementation should instead expose an additive optional capability such as `unpublish(publication_key)` on the module. A future core withdrawal workflow should be explicit per sermon and target: an admin confirms that the public object will be withdrawn (while already-downloaded/cached copies cannot be recalled), the core enqueues a withdrawal job carrying the existing publication key, and the job invokes the capability only when the target still exists. The publication row's resulting state is a core schema/workflow question outside this ADR; the output module needs only the key. Re-approval or a manual re-publish is the only way back, and it reuses the same key and URL. Until that workflow exists, the tombstone primitive is implemented and tested but not triggered implicitly. This avoids dangerous guesses: retention cleanup, disabled outputs, missing local files, or a failed publish must never silently withdraw the public archive.

### 7. Branding and theming: evoke, don't mimic

The archive should visibly belong to the church without pretending to be the church's main website. V1 uses a clean, accessible sermon-archive layout:

- a compact header containing the church logo (with useful alt text, normally the church name), archive title, and church name;
- a clear **Back to <Church Name>** link when `church_url` is configured;
- simple navigation for sermons, preachers, series, years, Scripture, and search;
- no attempt to clone the main site's WordPress theme, menus, widgets, or page structure.

#### Automatic brand discovery (owner-approved 2026-12-23)

Branding is discovered automatically from the church's main website rather than
prompted for in the admin UI. When `church_url` is configured, every archive
rebuild fetches the main site SSRF-safely (public IPs only, redirect
re-validation, short timeout, strict byte caps) and rediscovers the brand:
the church name (archive title is always `<church name> Sermons`), accent and
readable text-background colors, logo, standard favicon, apple touch icon,
body/heading font families, body font size, and self-hostable WOFF2 font files.
Extraction is deterministic candidate gathering from the HTML and up to two
external stylesheets. Georg's configured local LLM does not receive the raw
site: it receives only bounded normalized evidence (for example readable
color/font-size frequencies, inline heading font observations, and font-file
associations) plus the exact extracted candidates. It may judge frequency and
emphasis, but any pick that is not an exact extracted candidate is rejected — a
hallucinated color or URL can never reach the archive. When no LLM is available
or it fails, deterministic rules choose instead. Discovered logo/favicon bytes
are downloaded through the same SSRF-validated path and must pass the same structural validation and byte limits
as a manual upload before being stored content-addressed. Discovered WOFF2
bytes use the same SSRF-validated fetch path, are checked for the WOFF2 magic
header and a strict byte cap, and are likewise stored content-addressed.

Successfully discovered values are persisted as a new saved version of the
output, so once the main site has ever been reachable a later outage falls back
to the last-known discovered branding instead of generic defaults. Discovery is
strictly best-effort: an unreachable or changed main site never fails a rebuild.
The admin form no longer prompts for `church_name`, `archive_title`, `accent`,
`background`, logo, favicons, or discovered typography; values already stored
in existing configurations are kept and serve as the fallback. The validation
and storage layer below is the layer that discovered images and fonts reuse.

#### Brand image and font asset handling

Automatic discovery reuses the validated asset storage mechanism originally
built for manual uploads. The static-archive form does not currently expose
manual logo/favicon controls; legacy stored references remain valid fallbacks.
The asset rules are:

- **Logo formats.** Accepted raster formats in V1: PNG and WebP. SVG is rejected initially rather than sanitized: SVG can carry active content and external references, and correct sanitization is easy to get wrong. A future SVG option must use a strict allowlist sanitizer, strip scripts/events/external references, and still be served under the restrictive CSP.
- **Icon formats.** Standard favicon and apple-touch-icon assets accept PNG or ICO.
- **Validation.** Validate magic bytes and actual image structure rather than trusting extensions or MIME headers; enforce maximum dimensions and byte limits (suggested initial limits: logo 256 KiB and favicon 64 KiB). Reject embedded scripts, polyglot files, malformed images, and unsupported color/animation features rather than attempting to interpret them.
- **Icon fallback.** When no separate standard favicon exists, the build reuses a PNG logo as the favicon when possible. When no distinct apple touch icon exists, it reuses the favicon reference. If neither source exists, no icon is invented.
- **Storage and resolution.** Brand assets are public configuration assets, not secrets. Discovery (or the legacy upload path) writes validated bytes content-addressed under Georg's data directory, for example `<data_dir>/output-assets/<sha256>.<ext>`; the module configuration stores only a logical reference such as `asset:<sha256>:png` plus display metadata. Browser forms never accept arbitrary host paths. When core constructs the output, it resolves that controlled reference to the corresponding file under the configured data directory (analogous to the existing just-in-time `dbsecret:` resolution) and places the local path in the runtime options. The output module reads only that resolved file and never queries the database or artifact store. Export/import should include these small public assets so a moved instance keeps its archive branding.
- **Publication.** At build time the module writes the exact validated bytes to immutable keys such as `assets/branding/logo-<sha256>.png` or `assets/branding/font-<sha256>.woff2` and references those hashed URLs. Replacing an asset creates a new object rather than overwriting a cached one.

The binary asset upload mechanism is a small extension to the typed module-configuration forms introduced by ADR 0004. It is not stored in `secrets_ciphertext`, because the bytes are public and version rollback should not require treating them as credentials. These files are configuration data, not service working artifacts, so retention cleanup must not remove a referenced asset; unreferenced old hashes may be garbage-collected later by an explicit safe cleanup operation.

#### Colors

The theme accepts structured hex color tokens, for example:

- `accent` (required; used for links, active navigation, and emphasis);
- optional `background`, `surface`, `text`, and `muted_text` overrides;
- optional dark-mode counterparts only if the implementation commits to testing both modes.

Validation rules:

- only `#RRGGBB` values are accepted;
- no arbitrary CSS, URLs, expressions, or style attributes are accepted;
- foreground/background combinations are checked for WCAG contrast: body text must meet at least WCAG AA 4.5:1, while large text and non-text UI emphasis must meet at least 3:1; impossible combinations are rejected and borderline secondary combinations produce visible admin warnings;
- derived hover/focus/border colors are computed deterministically from tokens rather than entered as free CSS.

The generated theme is emitted as an external immutable stylesheet:

```css
:root {
  --accent: #354f8c;
  --background: #ffffff;
  --surface: #f6f3ed;
  --text: #1e242c;
}
```

Because the values live in a generated static CSS file, the HTML needs no inline style attributes and the CSP need not allow inline CSS.

Automatic background discovery resolves simple `var(--token, fallback)`
references before reading stylesheet and inline `background`/`background-color`
declarations. Custom property definitions such as `--button-background` are not
themselves counted as painted content backgrounds. Readable light colors are
ranked first by how often content rules use them; on ties, a warm or tinted paper
color outranks pure white, while dark hero colors are only fallback candidates.
The LLM receives the same grounded ordered candidates and is instructed to choose the paper background used for
most written content. When the selected background is non-white and `surface`
is still the archive default, the generated stylesheet derives the surface by
mixing 5% of the text color into that background; an explicit surface override
is never rewritten.

#### Fonts

Font selection is normally discovered from the main site's CSS and inline
heading/paragraph styles, but never as arbitrary font CSS. Family names are
constrained to plain alphanumeric font names. Readable body sizes (14–22 px)
are ranked by frequency across ordinary body/paragraph declarations and inline
paragraph styles; clamped out-of-range reset/display sizes never outrank a
frequent readable size. Header, navigation, and footer chrome selectors are not
body-text evidence, and WOFF2 matching follows CSS's case-insensitive font-family
semantics. Unconditional cascade layers are flattened for extraction. Within a
style rule, direct declarations in nested unconditional layers are evidence for
that rule, while nested style rules and conditional at-rule bodies are ignored
rather than guessing which selector, viewport, or feature context applies.
Discovery is deliberately not a full CSS cascade engine: frequency and
readable-text evidence decide ties rather than exact specificity, layer-order,
or inheritance semantics. The archive falls back to curated high-quality system
stacks whenever discovery is incomplete:

- **System serif:** a traditional reading-oriented stack;
- **System sans:** a clean modern stack;
- **Classic pairing:** serif headings with sans navigation/metadata, still using local system fonts.

When the main site declares matching upright WOFF2 files in `@font-face`, Georg
resolves stylesheet-relative font URLs against the stylesheet (not the HTML
page), downloads the regular Latin variant preferentially through the SSRF-safe
brand-discovery path, validates the WOFF2 magic bytes and size, stores it
content-addressed as a configuration asset, and publishes it immutable under
`assets/branding/font-<sha256>.woff2`. Italic or oblique faces are not registered
as regular archive text. The generated stylesheet emits only relative same-origin
`@font-face` URLs. A stored WOFF2 is associated with the family it was discovered
for: discovery never substitutes bytes downloaded for a different family, a
bounded number of unavailable candidates is tried per rebuild, and if a later
main-site design changes that family without a replacement WOFF2, the stale file
association is cleared rather than serving the old bytes under the new name.
Copying rather than merely referencing a font makes redistribution rights an operator responsibility: the
church must confirm that its font licenses permit self-hosting those public files
in the archive. Third-party font CDNs such as Google Fonts are never referenced
by the archive: self-hosting keeps CSP strict (`font-src 'self'`), avoids leaking visitor IP addresses and browsing behavior
to a font provider, and keeps the archive usable when external services are
unreachable.

Arbitrary user font uploads are not required for V1. If added, they must be limited to WOFF2, validated by content type and size, published content-addressed, and accompanied by a confirmation that the church has redistribution rights.

#### Re-theming

Changing branding or theme configuration creates a new module configuration version under ADR 0004 and enqueues the output's lightweight `rebuild()` operation. The rebuild:

- uploads only newly hashed logo/favicon/font/theme assets;
- regenerates HTML shell pages and catalog/search metadata affected by titles or labels;
- reuses all unchanged immutable audio;
- writes targeted invalidations for changed mutable HTML/feed/catalog/search paths, split into multiple batches if service quotas require; for a genuine whole-site retheme it may use narrow generated-tree wildcards such as `/sermons/*`, never `/assets/*` or a whole-distribution `/*` wildcard;
- does not reprocess sermons, re-read retained media, or require network access to Georg's database content beyond constructing the output job.

Rollback works naturally through ADR 0004 version history: restoring a prior configuration version restores the prior asset references and tokens, followed by another lightweight rebuild.

### 8. AWS deployment support

The self-hosted AWS template should make the archive optional in the same style as S3 ingest:

```text
EnablePublicArchive = false  (default)
ArchiveHostname = ""          e.g. sermons.example.org
ArchiveHostedZoneId = ""      optional Route 53 zone for DNS validation/alias
ArchiveCertificateArn = ""    existing us-east-1 ACM certificate, when needed
```

`EnablePublicArchive=true` requires `ArchiveHostname` and a usable us-east-1 certificate source. Outside us-east-1 that means `ArchiveCertificateArn` must be supplied; the template should fail validation with a clear message rather than attempting to create a regional certificate CloudFront cannot use. When enabled, `deploy/aws/georg.yaml` should conditionally provision:

- private archive bucket with public access blocked, SSE-S3, bucket-owner-enforced ownership, insecure-transport denial, retention-oriented deletion policy, and lifecycle cleanup only for incomplete multipart uploads;
- CloudFront distribution with the archive hostname alias, OAC, HTTPS redirect, modern TLS, compression, the directory-rewrite viewer-request CloudFront Function, and a Response Headers Policy;
- bucket policy allowing only CloudFront OAC reads;
- instance-role permissions limited to listing the archive bucket and writing/deleting objects only under the configured archive prefix;
- optional CloudFront invalidation permission for that distribution only;
- outputs containing the bucket name, distribution id, distribution domain, and canonical archive URL for easy copying into the output configuration.

#### The us-east-1 ACM certificate caveat

CloudFront requires ACM certificates in **us-east-1**, regardless of the region where the Georg stack is deployed. A CloudFormation template deployed in another region cannot natively declare an `AWS::ACM::Certificate` resource in us-east-1; CloudFormation resources are created in the stack's own region. Therefore the implementation must not pretend `georg.yaml` can directly create the certificate cross-region.

The clean deployment design is:

1. keep or extend the companion `deploy/aws/cloudfront-certificate.yaml` flow for a DNS-validated certificate deployed once in us-east-1;
2. pass its ARN to the main stack as `ArchiveCertificateArn`;
3. when the main stack itself is deployed in us-east-1, optionally allow native certificate creation behind a separate clearly documented condition, or continue using the same companion flow for consistency;
4. document that Route 53 validation records must exist before the distribution becomes usable.

This preserves the existing deployment pattern and avoids a fragile custom cross-region resource in the main template.

### 9. Static full-text search alternatives

Both approaches are static and compatible with a public bucket; neither uses a server-side search service. In either case withdrawn sermons are omitted entirely, and the small mutable `/search/index.json` manifest points at immutable hashed chunks so old search code never mixes generations.

For the pure-Python option, the build normalizes Unicode case and accents, tokenizes transcript and metadata text, assigns each sermon a compact document id, and writes inverted-index postings plus short excerpts into content-hashed JSON chunks selected by a stable hash of each term. The client downloads only the manifest and the chunks for the query terms, intersects document ids locally, ranks title/preacher/Scripture matches above transcript matches, and links to the static sermon pages. This is deliberately simple; it is not a full search engine.

| Criteria | Pagefind | Pure-Python prebuilt chunked index |
|---|---|---|
| Implementation | Run the versioned Pagefind binary over generated HTML during publish/build | Generate token/postings chunks directly in the output module |
| License | MIT (AGPL-3.0-compatible as a separate build-time tool) | Georg's own AGPL-3.0-only code; no additional license surface |
| Dependency shape | External Rust binary must be pinned, downloaded or bundled into the image, and updated for CVEs; architecture-specific | Python only; no new binary supply-chain surface |
| Search quality | Mature ranking, stemming, excerpts, and browser UI | Simpler token match/ranking unless more implementation work is done |
| Determinism/testing | Test must control binary version and output format; still feasible offline | Fully deterministic pure functions and straightforward golden tests |
| Publish complexity | Requires writing a complete local/static tree or intermediate representation before invoking the binary | Generated in the same pass as catalog/pages |
| Visitor privacy | Static chunks and client-side JavaScript; no third-party service | Same |
| Operational risk | Binary availability/version drift in Docker and offline development | More Georg-owned code and edge cases (Unicode, stemming, ranking) |

The ADR does not require the rest of Georg to adopt either tool. The output module should hide the choice behind a small internal search-index abstraction so tests can compare deterministic generated artifacts. A reasonable implementation posture is to prototype the pure-Python chunked index first for dependency simplicity, while measuring whether its result quality is acceptable for real transcripts; choose Pagefind only if the additional binary dependency buys clearly better search quality and maintainability. This remains an open question for the owner below.

### 10. Security and privacy controls

- **Least-privilege writes.** Georg's writer role can write only the configured bucket/prefix and invalidate only the configured distribution. It has no permission to alter bucket public-access settings or the bucket policy.
- **Private bucket always.** Public access is blocked even though the content is intended to be public. CloudFront OAC is the only read path.
- **No secrets in the archive.** The bucket must never receive private source recordings, unpublished renditions, reviewer names/credentials, database backups, environment files, or config secrets. Publication state contains only approved public data.
- **Safe rendering.** Escape all metadata and transcript text by default. Markdown rendering disables raw HTML and restricts URL schemes (`https`, `http`, and relative/archive-internal URLs as appropriate). Attributes are generated by templates, never concatenated unescaped.
- **CSP and browser hardening.** Serve generated pages with a response policy along the lines of `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; media-src 'self'; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; upgrade-insecure-requests`, plus `X-Content-Type-Options: nosniff`, an appropriate referrer policy, and no CORS wildcard exposure. Exact CSP syntax is finalized in implementation and tested against the generated pages.
- **No third-party beacons.** No analytics, font CDN, or external JavaScript in V1. CloudFront access logs can be enabled later if a church wants aggregate operational logs.
- **Audio is public.** Once published, the sermon rendition and transcript must be treated as public. Static V1 is not suitable for member-only sermons, expiring links, or per-user authorization.
- **Tombstone cache awareness.** Withdrawal invalidates changed discovery/page paths, but already-downloaded copies cannot be recalled; direct media URLs may also remain edge-cached unless an explicit withdrawal exception invalidates them. The UI must state this plainly when withdrawal becomes available.
- **Access-key minimization.** `instance_role` is preferred on AWS. Long-lived access keys are only for environments where no role mechanism exists, are scoped to one bucket/prefix, and are stored only as encrypted module secrets or environment references.

### 11. Self-hosted compatibility

A self-hosted church can use the module in three ways:

1. **Reference AWS deployment.** Enable the CloudFormation archive resources and use the EC2 instance role. This is the lowest-credential path.
2. **Existing AWS account without the reference template.** Create a private bucket and distribution manually or with another infrastructure tool, then configure bucket, prefix, base URL, distribution id, and either role or scoped keys.
3. **Non-AWS S3-compatible storage.** Configure `endpoint_url`, region/addressing style as required by the provider, scoped keys, and the public base URL of whatever CDN serves the bucket. CloudFront invalidation is simply omitted. The module must not require AWS-specific bucket features beyond ordinary S3 object PUT/GET/LIST/HEAD/DELETE semantics.

Docker-only and office-machine installations work identically because publication happens when Georg is running; afterwards the object store continues serving independently.

### 12. Future multi-church hosted compatibility, without Platform coupling

ADR 0003 keeps churches isolated as separate Georg instances. A future Georg Platform may operate many such instances, but `georg-media` must not import or call a Platform service. The archive output therefore exposes only generic primitives: bucket, prefix, base URL, credentials, and optional distribution id.

A hosted design can use:

```text
shared archive bucket
└── <church_uuid>/                     # ADR 0003 permanent UUID, not mutable slug
    ├── assets/...
    ├── sermons/...
    └── _meta/...
```

- Each church's Georg instance receives credentials or an assumed role scoped with IAM resource/condition patterns to exactly its `<church_uuid>/` prefix: object actions on `arn:...:bucket/<church_uuid>/*` and bucket listing only with `s3:prefix` equal to `<church_uuid>/` or its descendants.
- Prefix isolation prevents one instance from reading or overwriting another church's objects even though they share a bucket.
- The same output module is configured with `bucket = shared-bucket`, `prefix = <church_uuid>/`, and that church's `base_url`. It contains no multi-tenant logic.
- A Platform provisioning layer outside this repository can create distributions, aliases, certificates, IAM roles, and routing metadata. Georg Media only consumes the resulting values.

Two CDN routing patterns are possible:

1. **Per-church distributions.** `sermons.churchA.org` is an alias on a church-specific distribution whose origin path or function prepends `<church_uuid>/`. This is simplest and strongest isolation but uses more CloudFront resources.
2. **Shared multi-tenant distribution.** Several hostnames share one distribution. A viewer-request CloudFront Function rewrites `/...` to `/<church_uuid>/...` based on the Host header. This can serve both church-controlled aliases such as `sermons.churchA.org` and provider-controlled names matching `*.sermons.<georg-domain>`. For either form, a CloudFront KeyValueStore maps exact hostnames to church prefixes; static string manipulation alone must not trust arbitrary hostnames because host confusion could expose another tenant's content. Certificates and alternate-domain quotas must be planned explicitly.

The output module does not care which pattern is used. It only writes under its configured prefix and generates absolute URLs from `base_url`. For a shared multi-tenant distribution, the church module should initially omit `cloudfront_distribution_id` and rely on short TTLs or Platform-coordinated invalidation, because viewer-path-to-tenant-prefix cache behavior is part of the shared routing design rather than the tenant output's private concern. Per-church distributions can use the module's normal targeted invalidation. This preserves DEC-002's standalone-first boundary: a future Platform can provision the seam, but Georg Media remains fully usable without Platform.

### 13. Operational tradeoffs and explicit limitations

Accepted for V1:

- no comments or interactive features;
- no server-side personalization;
- no member-only or gated sermons;
- no true per-request application status logic for tombstones;
- brief generation inconsistency is possible while a multi-object publish converges;
- catalog regeneration is O(number of published sermons) per publish, acceptable at expected scale;
- CloudFront invalidation and edge cache expiration are not instantaneous;
- search quality depends on the chosen static index implementation;
- static pages cannot use live Georg data, so corrections appear only after a publish/rebuild job runs;
- the archive intentionally survives Georg retention cleanup, instance shutdown, and application upgrades.

If a church needs comments, accounts, dynamic recommendations, or access control, those belong in a separate dynamic application or a future explicitly designed output. They must not be bolted onto this public static bucket.

### 14. Implementation breakdown

Deliver implementation in three focused pull requests after this ADR is accepted. Each is small enough for a Lite-sized reviewable change and includes offline tests only.

#### PR 1 — Static archive output core

- Add `static_archive` output module with typed options, S3-compatible object client injection, publication-state objects, content-addressed audio upload, deterministic HTML/RSS/catalog/sitemap generation, first search implementation, targeted invalidation planning, and additive `rebuild()` / `unpublish()` primitives.
- Add no database access and no web-layer dependency; enforce or document the core's per-output serialization rule for publish/rebuild/withdrawal jobs.
- Tests use a fake in-memory S3/CloudFront client and generated small audio bytes. Cover initial publish, retry after simulated crashes, idempotent re-publish, metadata/transcript correction with unchanged audio, stable slug behavior, path-prefix isolation, catalog/feed/sitemap determinism, safe HTML escaping, tombstone state, rebuild without audio re-upload, serialization of same-target jobs, and invalidation paths excluding immutable assets.

#### PR 2 — Admin configuration and branding assets

- Extend `/admin/inputs-outputs` typed forms for validated public binary assets.
- Store content-addressed branding assets under `<data_dir>/output-assets/`, include them in export/import, and wire structured theme tokens/font presets.
- Add connection check, rebuild trigger on branding/theme save, and admin copy explaining public visibility and archive behavior.
- Tests cover file type/size validation, SVG rejection, malformed image rejection, clear/fallback favicon behavior, CSS token generation and contrast validation, CSP-compatible external theme references, export/import inclusion, and rebuild job behavior without database access inside the module.

#### PR 3 — Optional AWS CloudFormation support

- Add `EnablePublicArchive` and related parameters/resources to `deploy/aws/georg.yaml`, plus the us-east-1 certificate companion-flow documentation.
- Keep default behavior unchanged when disabled.
- Tests/checks include `cfn-lint`, template condition tests where the existing deploy test suite supports them, IAM least-privilege inspection, OAC/bucket-policy assertions, CloudFront Function source validation, and documentation review for the cross-region ACM requirement.

PR ordering may put PR 3 after real-world validation of PRs 1–2. The output module is useful without the template, and the template must not be required for correctness.

### 15. Test plan for implementation

All tests must be offline and deterministic:

- fake S3 client implementing PUT/GET/HEAD/LIST/DELETE with configurable failure injection;
- fake CloudFront client capturing invalidation batches;
- fixed timestamps and small generated media fixtures;
- golden or structural assertions for HTML, RSS XML, `catalog.json`, search chunks, `sitemap.xml`, and theme CSS;
- idempotency: repeating the same publish makes no semantic changes and uploads no duplicate immutable assets;
- crash convergence: failing after each significant write and retrying reaches the same final object set;
- isolation: two configurations sharing one bucket with different prefixes cannot read, overwrite, invalidate, or catalog each other's publications;
- security: hostile metadata/transcript strings are escaped, raw HTML is not emitted, unsafe links are dropped, SVG logos are rejected, CSP contains no inline-script/style relaxation;
- unpublish/tombstone: content disappears from public indexes while the stable key and minimal tombstone state remain;
- retention independence: rebuild from S3 state succeeds after local artifact files are no longer available;
- template validation: `cfn-lint` for the AWS template, plus focused assertions on bucket public-access blocking, OAC-only read policy, conditional resources, and IAM prefix scoping.

## Consequences

- Churches gain a durable public sermon archive that remains online while Georg is stopped and after working files are cleaned up.
- The public attack surface is reduced because readers never interact with Georg's application server.
- The output module carries enough public state in S3 to rebuild itself without violating module boundaries or depending on SQLite.
- Branding is safe and constrained: churches can evoke their main site through logo, color, typography, and naming without arbitrary CSS, third-party font CDNs, or theme cloning.
- The same implementation serves self-hosted AWS, S3-compatible storage, and a future multi-church hosted bucket with per-church prefixes.
- Georg gains optional additive output capabilities (`rebuild`, `unpublish`) without changing the basic `OutputTarget` contract. Core UI/workflow support for withdrawal remains a separate design/implementation task.
- Static hosting gives up interactive and access-controlled features; those are explicitly out of scope for V1.

## Open questions for Xan

1. **Search implementation:** prefer the dependency-light pure-Python chunked index even if ranking is simpler, or accept the pinned external Pagefind binary for more mature search behavior?
2. **Font scope:** are system-font presets sufficient for V1, or should one bundled open-license WOFF2 serif/sans pairing be included immediately?
3. **Branding controls:** is the proposed token set (`accent`, optional background/surface/text/muted text) enough, or should explicit light/dark palette support be committed to in V1?
4. **AWS template timing:** should `EnablePublicArchive` CloudFormation support land immediately after the output module, or wait until the module has been validated against a manually provisioned bucket/distribution?
5. **Withdrawal semantics:** is implementing only the archive module's tested tombstone primitive enough for now, with the core user-facing withdrawal workflow deferred? And when withdrawal does exist, may it invalidate the exact withdrawn media URL as a narrow exception to the normal "never invalidate immutable media" rule, accepting that already-downloaded copies still cannot be recalled?
