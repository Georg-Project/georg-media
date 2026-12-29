# Static sermon archive

The optional `static_archive` output publishes approved sermons as a static website in
your own AWS S3 or S3-compatible bucket (Cloudflare R2, Backblaze B2, or MinIO),
normally behind a CDN or custom domain (ADR 0006). Sermon audio, transcripts, metadata,
and permanent sermon video published in the archive are **public**. Private service
download links are different: they are unlisted, unindexed, and shared only with the
people an editor sends them to (see below). The archive keeps serving while Georg itself
is stopped, and it is unaffected by retention cleanup of Georg's working files.

An optional stateless telephone companion can read the archive's `phone/manifest.json`
without waking Georg; operators configure it in [docs/dial-a-sermon.md](dial-a-sermon.md).

## Choosing a storage provider

Add the output under **Admin → Inputs & Outputs → Add output → Static sermon archive**
and choose the provider preset first. The preset validates the conventions for the
storage service; the storage and publishing code path is the same for every provider.

### Cloudflare R2

1. Create or choose an R2 bucket. For a shared bucket, enter a unique **prefix** such as
   `georg/` so the archive's managed files stay separate from existing content.
2. In Cloudflare, create an R2 API token with object read/write permission scoped to
   the bucket (and to the prefix when your token policy supports it). Use the access key
   id and secret access key in Georg's write-only credential fields.
3. Set **Endpoint URL** to `https://<account_id>.r2.cloudflarestorage.com`, using the
   account id shown in the Cloudflare R2 dashboard. Leave **Region** empty; Georg saves
   R2's required `auto` value automatically.
4. Attach a custom domain such as `sermons.example.org` to the bucket in Cloudflare and
   use that HTTPS address as **Base URL**. If the archive uses a prefix, either include
   the prefix in the base URL/path or configure the equivalent edge rewrite in
   Cloudflare. The custom domain provides HTTPS and byte-range responses for audio
   seeking.
5. Configure Cloudflare edge rules for the custom domain. R2 maps URL paths directly to
   object keys and does not implement static-website directory indexes by itself. Add a
   URL rewrite rule so directory-style sermon pages work, for example matching
   `ends_with(http.request.uri.path, "/")` on the archive hostname and rewriting the
   path dynamically to `concat(http.request.uri.path, "index.html")`. Add a Cloudflare
   WAF custom rule blocking internal Georg state, using
   `starts_with(http.request.uri.path, "/_meta/")` for a bucket-root archive or
   `starts_with(http.request.uri.path, "/georg/_meta/")` when the prefix is `georg/`.
   These rules are the R2 equivalents of the CloudFront viewer-function behavior in
   ADR 0006: directory URLs resolve to `index.html`, while `_meta/` remains unavailable
   to anonymous visitors.
6. Leave **CloudFront distribution id** empty. CloudFront is AWS-specific and is not
   needed for R2; Cloudflare's custom domain already caches at the edge.

R2 credentials use `access_key` authentication. Georg configures boto3 for R2's checksum
compatibility requirements automatically; there is no terminal or `georg.toml` setup.

### Backblaze B2

Use the bucket's S3 endpoint, for example `https://s3.<region>.backblazeb2.com`, the
matching region, and an application key with access to the bucket. Serve the archive
through an HTTPS CDN/custom domain and enter that address as **Base URL**. CloudFront is
not used.

### MinIO

Use the MinIO server's S3 endpoint and access credentials. Georg selects path-style
addressing automatically for MinIO because that is the deployment shape most self-hosted
MinIO servers require. Serve the bucket through HTTPS (directly or through a reverse
proxy) and enter that public address as **Base URL**. If MinIO is only reachable over
HTTP inside a trusted network, storage can still be configured that way, but the public
base URL must be HTTPS except in local tests.

### AWS S3

Choose AWS S3, leave **Endpoint URL** empty, enter the AWS region, and prefer
`instance_role` authentication when Georg runs on AWS. A CloudFront distribution id is
optional; when present Georg performs targeted invalidations after publication.

### Custom S3-compatible

Choose Custom for another S3-compatible service. Enter its endpoint, region,
addressing style, and credentials according to the provider's documentation. Georg uses
interoperable checksum behavior automatically whenever an endpoint URL is configured.

## Configuring the output

Add it under **Admin → Inputs & Outputs → Add output → Static sermon archive**.

- **Bucket / region / prefix**: the bucket (and optional key prefix) the archive lives
  in. On AWS the bucket itself never needs public access because CloudFront reads it
  through origin access control; on R2, B2, and MinIO the serving layer or custom
  domain controls public access according to that provider's model.
- **Base URL**: the canonical public address of the archive, e.g.
  `https://sermons.example.org`. Feed, sitemap, and media URLs are built from it.
- **Auth mode**: `instance_role` on AWS (preferred, no keys to manage), or `access_key`
  for S3-compatible storage. Access keys are stored encrypted in Georg when
  `GEORG_SECRETS_KEY` is configured, or can be `env:NAME` references.
- **CloudFront distribution id**: optional; enables targeted cache invalidation so
  corrections appear quickly.
- **Branding**: when **Main website URL** is configured, every archive rebuild
  best-effort rediscovers the public site's church name, accent and readable text
  background, logo, standard favicon, apple touch icon, body/heading fonts, body font
  size, and self-hostable WOFF2 files. Fetches are restricted to public http(s) hosts;
  images and fonts are structurally validated and stored content-addressed, and the
  archive publishes fonts itself rather than referencing a third-party font CDN.
  When a local LLM is configured, it judges only bounded normalized evidence and
  exact extracted candidates, never the raw page or invented URLs. Discovered values
  persist as the fallback for later main-site outages. Text colors
  are checked for WCAG contrast; impossible combinations are rejected and borderline
  ones produce a warning. SVG logos are not supported because SVG can carry active
  content. Curated system-font stacks remain the fallback when typography cannot be
  discovered or safely self-hosted.
- **Advanced settings**: less common options (key prefix, timezone, addressing style,
  CloudFront distribution id, rendition, theme color overrides, font preset, podcast
  feed details, and legacy base URL) are collapsed under an expandable section so
  the essential setup stays short. The section opens by itself when a value inside it
  needs correction. Fields that do not apply to the chosen storage provider (such as
  region for Cloudflare R2 or CloudFront for B2/MinIO) hide automatically.

Saving branding, theme, or church metadata queues a lightweight **archive rebuild**:
pages, the theme stylesheet, the feed, and search indexes are regenerated without
re-uploading or reprocessing any sermon audio. You can also press **Rebuild archive**
on the output's edit page at any time.

## Private service download links

When a `static_archive` output is enabled and a reviewed service has recording parts,
editors can open **Private service download link** on the sermon review page. Georg
trims the current revision's `service_start_ms .. service_end_ms` span to a
full-service MP4 in either Compact 720p (about 500 MB/hour) or Standard 1080p (about
1 GB/hour), then stores it as `share/<256-bit-token>/<date>-<slug>-service.mp4`.
The job runs in the background worker because trimming and encoding long services can
take minutes.

The URL is unguessable but not password-protected: anyone with it can download the
video. It is served as an attachment with `Cache-Control: private, no-store`, is
disallowed in `robots.txt`, and never appears in archive pages, `catalog.json`,
`latest.json`, `search/index.json`, `sitemap.xml`, or `feed.xml`. Archive rebuilds and
routine convergence never delete `share/` objects. Creating a replacement link deletes
the previous object after the new upload, and **Revoke link** deletes the object and
clears the review-page state immediately.

The control appears only when the sermon revision's recording parts may contain video;
an audio-only service has no service MP4 to share. If retention cleanup later removes the
original recording, an existing link can still be copied or revoked but cannot be
replaced.

Use these links only for private circumstances such as funerals, baptisms, shut-ins,
or special services. Send the URL directly to the intended people rather than posting
it anywhere public.

## Dial-a-Sermon phone manifest

Dial-a-Sermon is an optional additive channel on the static archive. It does not
replace or change the separate SFTP phone output. Set **Phone sermon rendition**
(for example `sermon_phone`), **Phone service rendition** (for example
`service_phone`), or both in the archive output's advanced settings. When either is
set, the output requests that rendition in addition to its principal sermon rendition,
publishes the resulting MP3 content-addressed below `assets/media/`, and writes
`phone/manifest.json` with schema version 1. New web configurations store those phone
renditions in the output's rendition selection; existing configurations that still list
only the principal rendition remain valid and request the same union. When neither phone
rendition is set, no `phone/` object is written and existing archives are unchanged.

Each manifest item is newest-first and contains the service date, nullable title,
occasion, preacher, and the available sermon/service audio URLs and durations in
seconds. A sermon without a phone-specific sermon rendition falls back to its main
published sermon audio so legacy-imported sermons remain callable; a missing optional
phone rendition also does not block publication of the principal sermon rendition.
`phone_limit = 0`
includes every item with at least one audio URL; a positive limit keeps only the
newest that many items. `phone_greeting_url` may point at an HTTPS-hosted custom
greeting MP3 and is otherwise `null`. The manifest's `generated_at` is derived from
the included publication states rather than the build clock, so rebuilding unchanged
content does not change the object or cause an unnecessary upload.

Phone audio is limited to 300 seconds (5 minutes) and 8 MiB (`8 * 1024 * 1024` bytes) per chunk,
safely below common telephony-provider `<Play>` limits. Audio within both limits is
stored unchanged as one chunk. Longer or larger audio is split losslessly with FFmpeg
stream-copy segments; segment sizing accounts for the file's average bitrate and MP3
frame granularity, every chunk is duration- and byte-checked, and an over-limit
chunk causes a shorter re-split. The ordered chunks are uploaded content-addressed below `assets/media/`.
Publication state stores that ordered `chunks` list and total duration while keeping
top-level `key`/`sha256` pointed at the first chunk for compatibility. In the manifest,
singular `sermon_audio_url` and `service_audio_url` are first-chunk URLs, while
`sermon_audio_urls` and `service_audio_urls` are the ordered chunk URL lists (`[]`
when the track is absent). The legacy service importer applies the same chunking.

The advanced **Phone stream PCM** option is disabled by default. When enabled, each
newly published phone rendition and each legacy imported service MP3 is also transcoded
with FFmpeg to raw 16 kHz mono signed 16-bit little-endian PCM. PCM objects are immutable,
content-addressed as `assets/media/<sha256>.pcm`, and served as `application/octet-stream`.
The manifest then includes optional nullable `sermon_pcm_url` and `service_pcm_url` fields
for tracks with PCM objects while retaining schema version 1; Lambda deployments and older consumers can ignore them.
The output records separate fingerprints of its source-rendition selection, PCM generation,
bulletin-publication options, and sermon-video options in the core publication states it writes. When one differs, core publishing re-enters
the output's normal idempotent publish path instead of skipping solely because the same revision
was previously published; unchanged options still skip normally. Archive rebuild may advance the
PCM fingerprint only after actually reconciling archived media, so source-selection changes still
re-enter publication rather than being silently marked current.

Enabling the option also retrofits already-published phone tracks during the next archive
rebuild. Because the ordered phone MP3 chunks are immutable archive objects, rebuild reads them
back, verifies their state-recorded sizes and SHA-256 hashes, transcodes the ordered chunks independently,
concatenates the resulting PCM frames, and updates the publication state and manifest. This works
after local retention cleanup and does not require re-importing legacy phone-service MP3s.
Disabling the option removes PCM references from publication state during reconciliation;
immutable objects already written under `assets/media/` are retained under the archive's
no-garbage-collection media policy. The optional ECS streamer in
[docs/dial-a-sermon.md](dial-a-sermon.md#optional-ecs-pcm-streaming-tier) uses these objects;
never enabling the option produces no extra storage objects.

Churches moving from an existing Dial-a-Sermon server can import full-service MP3s
named exactly `YYYY-MM-DD.mp3`:

```sh
georg archive import-phone-services --output archive /path/to/mp3s
```

The importer skips differently named MP3s with a summary, uploads each valid file
content-addressed, and runs one archive rebuild. If published sermon states exist for
a date, the service audio is attached to them without changing sermon metadata or
sermon audio. If no sermon state exists for the date, Georg creates a service-only
publication state: it appears in `phone/manifest.json` with no sermon URL, but is
excluded from sermon HTML pages and listings, browse pages, search, `catalog.json`,
`latest.json`, and the podcast feed. If a sermon is later published for a service-only
date, the manifest attaches the imported service audio to the sermon item instead of
listing a duplicate service-only item. Re-running the import with the same files is
idempotent.

## Bulletin PDF publishing

The advanced **Include bulletin PDF** option is disabled by default, and disabled
archives never upload or link bulletins. When enabled and a publication carries a
`bulletin_pdf` artifact — for example a Marq-exported bulletin or a companion `.pdf`
document catalogued with the service — the archive uploads it immutably and content-addressed as
`assets/bulletins/<sha256>.pdf` with `Content-Type: application/pdf`, records its
URL, digest, and byte size in the sermon's publication state, and renders a
**Download Bulletin (PDF)** link on the sermon page. `latest.json` then carries a
nullable `bulletin_url` field. Publications without a bulletin artifact publish
unchanged, with no link; previously published bulletin metadata survives rebuilds
and republishes that carry no replacement artifact. Changing the option is part of
the output's publication fingerprint: rebuilds can show or hide an already recorded
bulletin, and publication re-entry after enabling the option can upload a catalogued
artifact that was not previously published.

## Permanent sermon video

The advanced **Include sermon video** option is disabled by default. A disabled
archive performs no video rendering, uploads no video object, renders no `<video>`
element, and remains an audio-first archive.

When enabled for a recording with a video stream, Georg renders the archive's
`archive_video` rendition according to the DEC-005 v4 permanent-archive profile:
`720p30` (`1280×720` at 30 fps), H.264 at about `1000` kbps (`1.0 Mbps`), and `128k` AAC.
The MP4 uses `-movflags +faststart`, so browsers and ordinary HTTP/CDN serving can
begin playback before the whole file downloads. Advanced settings can choose
`sermon_only` or `sermon_and_readings`, bounded even-numbered width and height (required
by the 4:2:0 H.264 output), bitrate, badge, fade, and optional managed intro/outro video
assets. `full_service` video is intentionally
unavailable. The `archive_video` default is deliberately different from YouTube's
`sermon_video` rendition, so both outputs can publish at once — for example YouTube
1080p and archive 720p — without renditions colliding.

The output hashes the rendered MP4 while streaming it from disk and uploads it
content-addressed as `assets/video/<sha256>.mp4` with `Content-Type: video/mp4` and
`Cache-Control: public, max-age=31536000, immutable`. It never buffers the whole MP4
in memory, and an unchanged SHA-256 key is not uploaded again. At the DEC-005 v4
bitrate, one hour of archive video is roughly 450 MB before container overhead and
therefore remains below Cloudflare's `<512 MB` Smart Tiered Cache object-size ceiling;
churches should not raise duration or bitrate beyond that boundary without checking
their CDN's object limits. Publication state records the video key, SHA-256, size,
and MIME type. The sermon page shows a responsive `<video controls preload="metadata"
playsinline>` player above the existing audio player; audio listeners keep the same
MP3 player. `latest.json` carries nullable `video_url` plus a `video` metadata object,
and the lightweight embed shows a **Watch video** link to the sermon page rather than
embedding a heavyweight player. Georg's existing archive activity tracker recognizes
the same `data-georg-*` attributes on the video element, so plays and milestones are
recorded consistently with audio.

Audio-only source recordings still publish normally: video rendering is skipped
when the source has no video stream, no video object is uploaded, and the sermon page
keeps its audio-only presentation. A multipart recording mixing video and audio-only
parts skips the video rendition when such a part is used in the selected video clips,
rather than failing sermon processing or inventing placeholder video; audio-only parts
outside those clips do not prevent video rendering. If a reliable decoded-audio
timeline cannot be established for a multipart recording, the video rendition is also
skipped rather than risking an inaccurate cut. In these cases the audio rendition and
review revision are still produced. Video
metadata already recorded in an archive state
is retained across rebuilds. A republish without a replacement video artifact clears the
video reference so an audio-only replacement recording cannot inherit stale video, while
disabling the option hides video links and players.

## Test connection

**Test connection** checks bucket access, writes one small temporary write-probe object
under the archive prefix's `_meta/` directory, reads its metadata, and deletes it. For
public serving it creates a separate temporary `index.html` probe inside a uniquely
named probe directory, requests the directory-style URL through **Base URL** when
possible, performs a byte-range request, and deletes the probe. It also verifies that
the `_meta/` write probe is not anonymously readable. That checks the same `index.html`
rewrite behavior used by sermon pages rather than accidentally exposing or depending on
`_meta/`. A missing `206 Partial Content` range response or a missing
directory rewrite is a warning rather than a failure: the archive still stores content,
but audio seeking, podcast-client resume, or sermon-page URLs may be degraded.
Before the first Georg build, pre-existing `index.html` or `feed.xml` objects at the
same archive boundary are reported as collision warnings so you can choose an empty
bucket or prefix rather than overwriting legacy content accidentally.

The feed object is cached for five minutes (`Cache-Control: public, max-age=300`), so
new episodes propagate promptly while avoiding unnecessary feed revalidation traffic.



## Generated titles and metadata links

A sermon with no title — or a legacy redundant title that merely repeats its occasion —
is shown with a descriptive generated heading such as `Sermon for Third Sunday in
Advent`. When no occasion exists, Georg falls back to the first Scripture reference,
then the service date. The occasion remains separately clickable in the metadata line
so visitors can browse every sermon for that occasion.

## Occasion browsing

Occasion links group closely related services without changing the sermon's public
metadata. Rows, sermon pages, `catalog.json`, and `latest.json` continue to display
the full original occasion (for example `Christmas Eve (early)`), while the link
targets the folded base occasion page (for example `/occasions/christmas-eve/`).
Folding removes trailing parenthetical service modifiers, folds named sub-parts such
as Good Friday Tenebrae or Tre Ore into `Good Friday`, folds `Midweek Lenten Service`
time-of-day variants together, normalizes `Trinity Sunday` to `The Holy Trinity`, and
folds a recognized liturgical day combined with a special event (after a comma,
semicolon, or spaced dash) under the liturgical day. When a previously exact
variant browse path folds into a base occasion, the archive writes a noindex static
redirect page at the variant path so saved links continue to the merged page.

The occasions index orders recognized observances liturgically in a **Church Year**
section from Advent through the Last Sunday of the Church Year. Fixed observances
within a season use their calendar position where deterministic (for example, the
Circumcision and Name of Jesus before the Second Sunday after Christmas, and the
Ascension before the Seventh Sunday of Easter). Fixed-date feasts,
festivals, and commemorations follow in calendar order beginning with St. Andrew;
unrecognized saint or feast days sort alphabetically at the end of that section.
Other occasions and custom series are alphabetical under **Special Services**, and
funerals and memorial services form a final alphabetical section. Section headings
appear only when at least two sections are populated; an archive with only custom
series remains one flat list.

## Searching Scripture references

The archive has no separate Scripture index page. Scripture references on sermon pages
and listings link directly to the main search page. Search accepts ordinary words as
well as a Bible book, chapter, verse, or range — for example `Romans`, `Matthew 11`,
or `Isaiah 40:5-10`. Recognized Scripture queries match overlapping citations rather
than only exact strings, so `Isaiah 40:5-10` finds sermons citing either
`Isaiah 40:1-11` or `Isaiah 40:10-30`. Combined metadata such as
`Isaiah 40:1-11, Matthew 11:2-11` is displayed as individually clickable references;
same-book verse lists such as `John 3:16, 18` remain one reference.

## Inline Scripture readings (World English Bible)

Sermon detail pages show the actual Scripture text for each citation in collapsible
reading sections directly above the audio player. Each reference renders as an
expandable block — for example `Isaiah 40:1-11 (WEB)` — with verse numbers and the
passage text, so visitors can follow the readings without leaving the archive. Whole
chapters (`Psalm 23`), single verses, verse ranges, comma lists (same-book comma lists
such as `John 3:16, 18`), cross-chapter ranges (`Genesis 1:26-2:3`),
and single-chapter books (`Jude 1-5`) all resolve. Bare whole-book references (such
as `Genesis` or `Romans`) and spans longer than 150 verses (such as `Psalm 119`)
are not expanded inline, keeping sermon pages compact; their search links continue
to work as before. Listing rows stay compact: the readings appear only on sermon
detail pages. `latest.json` carries the same passages under `scripture_passages` as
`{reference, translation, verses, text}` objects so main-site embeds can display
the readings too.

The text is the **World English Bible (WEB)**, a modern-English translation in the
**Public Domain** — no license fees, attribution requirements, or usage restrictions
apply to the text itself. Georg bundles the 66 canonical Protestant books as a
compressed, deterministic data file inside the application package, converted offline
at development time from the USFM source published at
[eBible.org](https://ebible.org/web/) (`eng-web`, the WEB with the Protestant canon).
The bundle ships inside the Python wheel, so passage lookup is local, deterministic,
and never touches the network at build time or runtime. Inline Scripture text is on
by default; set the output option `scripture_text` to `none` in the output
configuration to disable it.

## Embedding the latest sermon on your main website

### The two-line embed snippet

Every build publishes a ready-made widget at `embed/latest.js`. Add these two lines
to any page on your main website — WordPress, Squarespace, Wix, Webflow, Framer, or
plain HTML:

```html
<div data-georg-latest></div>
<script src="https://sermons.example.org/embed/latest.js" defer></script>
```

The widget fetches the public `latest.json` at view time and renders the newest
sermon: title (linked to the sermon page), date, preacher, occasion and Scripture
references, an inline audio player, an optional bulletin PDF link, and a
"More sermons →" link.

The widget is **style-adaptive**: it inherits the host page's font family, text color,
and line height (`font-family: inherit`, `color: inherit`), sits on a transparent
background, and derives its subtle border and card shading from the host text color
with `color-mix(in srgb, currentColor 14%, transparent)`. It blends into light and
dark sites and serif or sans-serif designs without any configuration. If the page has
no `[data-georg-latest]` container, the widget inserts itself right after its own
`<script>` tag.

Options on the container element:

- `data-variant="card"` (default) renders a subtle bordered card;
  `data-variant="minimal"` renders a borderless inline layout.
- `data-src="https://sermons.example.org/latest.json"` overrides the JSON URL baked
  in at build time (rarely needed).

Themes can tune the widget without fighting `!important` by setting CSS custom
properties anywhere above it:

```css
.georg-latest {
  --georg-accent: #7a1f2b;     /* links and hover accents */
  --georg-surface: #f7f3ea;    /* card background */
  --georg-border: #ddd5c3;     /* card border */
  --georg-radius: 12px;        /* card corner radius */
}
```

### The iframe fallback

Some site builders strip or sandbox `<script>` tags. For those, embed the
self-contained iframe page instead:

```html
<iframe src="https://sermons.example.org/embed/latest.html"
        style="width:100%;max-width:36rem;border:0" height="220"
        title="Latest sermon"></iframe>
```

The iframe shell uses the archive's own discovered theme. Append query parameters to
adapt it: `?variant=minimal` for the borderless layout and `&bg=transparent` for a
transparent background over the host page.

### Playback and download analytics (optional)

The archive ships **zero** analytics by default: no cookies, no beacons, no third
parties. Three optional privacy-first providers can be enabled in the output's
settings; all of them only count aggregate playback milestones, never identify
visitors:

- **Umami** — enter your Umami website UUID as the site id. Self-hosted instances
  set the endpoint URL to their Umami host; empty uses Umami Cloud.
- **Plausible** — enter the registered domain as the site id; empty endpoint uses
  plausible.io, or set it to a self-hosted Plausible host.
- **Beacon** — posts events as JSON to your own HTTPS collector endpoint with
  `navigator.sendBeacon` (falling back to `fetch` with `keepalive`). A `page_view`
  event fires on load.

When configured, sermon pages and the embed widget emit `sermon_play` (first play of
a sermon per page view), `sermon_engaged` (30 cumulative seconds of active listening,
measured from actual playback time so seeking ahead never counts), and
`sermon_milestone` at 25%, 50%, 75%, and 100% (playback finished). Each event carries
only the sermon key, title, date, and whether playback happened on the archive itself
or inside the embed.

For podcast download measurement, enable **OP3 prefix** to route feed enclosure URLs
through [OP3](https://op3.dev), the open podcast analytics prefix
(`https://op3.dev/e/<host>/<path>`). OP3 is privacy-first by design and requires the
feed to be public. Leave it disabled unless you use OP3.

### What `latest.json` carries

Every build writes `latest.json` at the archive root with the newest published sermon:

```json
{
  "schema": 1,
  "sermon": {
    "title": "Great Expectations",
    "date": "2026-11-01",
    "preacher": "Jane Doe",
    "preacher_url": "https://sermons.example.org/preachers/jane-doe/",
    "series": null,
    "occasion": null,
    "occasion_url": null,
    "year_url": "https://sermons.example.org/years/2025-2026/",
    "scripture": ["John 3:16-17"],
    "scripture_passages": [
      {
        "reference": "John 3:16-17",
        "translation": "WEB",
        "verses": [{"chapter": 3, "verse": 16, "text": "..."}],
        "text": "For God so loved the world..."
      }
    ],
    "scripture_links": [
      {
        "label": "John 3:16-17",
        "url": "https://sermons.example.org/search/?q=John%203%3A16-17"
      }
    ],
    "summary": "...",
    "audio_url": "https://sermons.example.org/assets/media/<sha256>.mp3",
    "duration_seconds": 2173,
    "transcript": "...",
    "sermon_url": "https://sermons.example.org/sermons/2026/2026-11-01-great-expectations-a1b2c3/"
  },
  "archive_url": "https://sermons.example.org"
}
```

### CloudFront CORS for `latest.json`

A browser page on `www.example.org` can only `fetch` the JSON from
`sermons.example.org` when CloudFront sends CORS headers. In the distribution's
behavior for `/latest.json` (or the default behavior):

1. Attach a **Response Headers Policy** with a CORS configuration that allows your
   main site's origin, e.g. `https://www.example.org`, for `GET`. Do not use `*` with
   credentials; a plain `*` is fine for this public read-only file.
2. Include the `Origin` header in the cache key (the simple way: use the AWS-managed
   **CORS-CustomOrigin** origin request policy) so responses are cached per origin.

No other archive object needs CORS: audio plays through a plain `<audio>` element,
and pages are navigated to, not fetched.

### Framer Code Component

In Framer, add a Code Component and paste this React/TypeScript component, then place
it on your home page:

```tsx
import { useEffect, useState } from "react"

const LATEST_URL = "https://sermons.example.org/latest.json" // your archive URL

type LatestSermon = {
    title: string | null
    date: string | null
    preacher: string | null
    preacher_url: string | null
    occasion: string | null
    occasion_url: string | null
    year_url: string | null
    scripture: string[]
    scripture_links: { label: string; url: string }[]
    summary: string | null
    audio_url: string | null
    transcript: string | null
    sermon_url: string | null
}

export default function LatestSermonCard() {
    const [data, setData] = useState<{ sermon: LatestSermon | null; archive_url: string } | null>(null)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        fetch(LATEST_URL)
            .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
            .then(setData)
            .catch(() => setFailed(true))
    }, [])

    if (failed) return null
    if (!data) return <p>Loading the latest sermon…</p>
    if (!data.sermon) return null

    const { sermon } = data
    return (
        <section style={{ maxWidth: 640, fontFamily: "inherit" }}>
            <h2>{sermon.title ?? "Latest sermon"}</h2>
            <p>
                {sermon.date}
                {sermon.preacher ? ` · ${sermon.preacher}` : ""}
                {sermon.scripture.length ? ` · ${sermon.scripture.join(", ")}` : ""}
            </p>
            {sermon.summary ? <p>{sermon.summary}</p> : null}
            {sermon.audio_url ? (
                <audio controls preload="none" src={sermon.audio_url} style={{ width: "100%" }} />
            ) : null}
            {sermon.transcript ? (
                <details>
                    <summary>Read the transcript</summary>
                    <p style={{ whiteSpace: "pre-wrap" }}>{sermon.transcript}</p>
                </details>
            ) : null}
            <p>
                {sermon.sermon_url ? <a href={sermon.sermon_url}>Sermon page</a> : null}
                {" · "}
                <a href={data.archive_url}>View all sermons</a>
            </p>
        </section>
    )
}
```

The component fetches only the small public `latest.json` at page view time; the audio
itself streams from the archive's immutable, content-addressed media URL when a visitor
presses play. Nothing about the embed requires Georg to be running.

## Importing legacy sermons

When your church already has years of sermon audio — in the same bucket under a legacy
prefix, or hosted on another site entirely — the **Import legacy sermons** wizard
publishes them into the archive **without copying or re-uploading any audio**. Georg
verifies each audio URL with a HEAD request, records its byte length and type, and
renders archive pages and podcast feed entries that point at the original public
location. The wizard is linked from the output's row under **Admin → Inputs & Outputs**
and from the output's edit page. Everything below is done in the browser; there is no
SSH and no hand-edited configuration at any step.

### Walkthrough: legacy audio in the same R2 bucket

This is the end-to-end path for a church whose existing sermon audio already lives in
the same Cloudflare R2 bucket the archive will use, served by a legacy public site.

1. **Configure the output** as in *Cloudflare R2* above: provider preset R2, a scoped
   R2 API token, endpoint `https://<account_id>.r2.cloudflarestorage.com`, region
   `auto`, a unique prefix such as `georg/` (required when the bucket already holds
   legacy content), and the custom domain as **Base URL** with the Cloudflare rewrite
   and `_meta/` block rules in place. Run **Test connection** and confirm it passes.
2. **Set Legacy base URL** on the same form: the public HTTPS address the legacy audio
   is served from, e.g. `https://podcast-files.example.org`. Georg never guesses this
   from the archive's own base URL because legacy audio is often a different hostname.
   Save; this does not rebuild or change anything public by itself.
3. Open **Import legacy sermons**. Under *Browse a legacy prefix in this bucket*, enter
   the legacy key prefix the audio lives under, e.g. `audio/`, and press
   **List audio objects**. Georg performs a read-only listing — objects inside the
   archive's own prefix never appear, and nothing is written or deleted outside the
   archive boundary at any point. Large legacy trees are paginated fifty at a time.
4. Each object becomes an editable row with its public URL already resolved. Fill in
   the **service date** (required, `YYYY-MM-DD`) and **title** (required) for every row,
   plus optional preacher, series, scripture, summary, and duration (`MM:SS`,
   `HH:MM:SS`, or seconds). Duration is optional: when it is unknown, leave it blank
   and the podcast feed simply omits the duration for that episode.
5. Press **Verify & import selected rows**. Georg HEAD-verifies every selected URL —
   it must answer HTTP 200 or 206 with a positive size and an audio content type.
   Rows that fail are reported in place with their error, and **nothing is written for
   any row** until every selected row verifies; fix or uncheck the failures and submit
   again.
6. A background job publishes the sermons and rebuilds the archive once. Imported
   sermons appear on the archive browse pages, in search, and in `feed.xml` like any
   other sermon — except their audio URLs still point at the legacy location, and the
   audio bytes are never copied, read, or deleted.
7. **Corrections**: the wizard lists already-imported sermons at the bottom of the same
   page. Edit the metadata, check the row, and import again — the sermon is updated in
   place (same page address, same feed entry), never duplicated, and the audio is never
   touched.

### Importing from another host with a CSV

For audio served by a different host — for example a list exported from
`podcast-files.example.org` — paste or upload a small CSV instead of browsing:

```
url,date,title,preacher,series,scripture,summary,duration
https://podcast-files.example.org/audio/2015-03-01.mp3,2015-03-01,The Word Became Flesh,Rev. Smith,Lent,John 1:1-14,,32:45
```

`url`, `date`, and `title` are required; the rest are optional. Press **Preview rows**,
edit anything in place, then verify and import exactly as above. Re-importing the same
CSV later updates the same sermons rather than duplicating them.

### Bulk import with JSONL and redirect export

For large migrations, use the command-line importer instead of the browser wizard:

```sh
georg import-legacy --output archive --file legacy-sermons.jsonl \
  --redirects-out redirects.csv \
  --legacy-index-path /sermons/ --legacy-feed-path /feed.xml
```

`--output` names the configured `static_archive` output and `--file` is newline-delimited
JSON: one JSON object per line. There is no 256 KiB input cap, so files with more than a
thousand sermons and long transcripts are supported. `--dry-run` performs the same local
validation without writing archive storage. Audio rows missing `size` or `mime` are
HEAD-verified automatically; `--verify-audio` HEAD-verifies every audio row.

Required fields are `date` (`YYYY-MM-DD`) and `title`. `legacy_id` is optional; when
omitted Georg derives a deterministic id from `url`, or from `date` and `title` for a
text-only sermon. Re-importing the same id updates the existing sermon in place.

Optional audio fields are `url`, `size`, `mime`, `duration` (seconds, `MM:SS`, or
`HH:MM:SS`) or `duration_ms`, and `key`. A sermon may omit all three of `url`, `size`,
and `mime`; that is a valid text-only legacy sermon. It renders on sermon, browse, and
search pages and appears in `catalog.json` and `latest.json` with no audio URL, but is
omitted from `feed.xml` because podcast entries require an enclosure. Supplying only
part of the audio triple is invalid.

Optional metadata fields are `preacher`, `series`, `occasion`, `scripture` (a string or
list of strings), `summary`, `transcript_markdown`, `published_at` (ISO-8601), and
`feed_guid`. Multi-line transcripts are represented with JSON `\n` escapes inside the
single JSONL line. `published_at` preserves the historical first-publication timestamp
used for the RSS `<pubDate>` on initial import; re-import never overwrites the first
timestamp. `feed_guid` preserves the legacy RSS GUID. GUIDs beginning with `http://` or
`https://` are emitted as permalink GUIDs; all others are non-permalink GUIDs. When
`preacher` is present the feed also emits `<itunes:author>`.

Redirect provenance is optional: `source_path` accepts one legacy URL path and
`source_paths` a list. Paths must be site-relative absolute paths such as
`/sermons/my-sermon/`. With `--redirects-out`, Georg writes a deterministic CSV sorted
by source path:

```csv
source_path,target_url
/sermons/my-sermon/,https://sermons.example.org/sermons/2015/2015-03-01-my-sermon/
```

`--legacy-index-path` additionally maps one legacy archive index path to the archive
root, and `--legacy-feed-path` maps one legacy feed path to `{base_url}/feed.xml`.
The CSV is only a mapping; configure the actual permanent redirects in the legacy
site's web server or CDN.

### Backfilling curated topics with an LLM

Imported and previously published sermons can be tagged for the archive's **Topics**
browse pages and search index with the offline-resumable command:

```sh
OPENAI_API_KEY=... georg backfill-topics --output archive --config /etc/georg/georg.toml
```

The command scans the output's stored sermon state objects (`_meta/sermons/*.json`,
with legacy `_meta/publications/*.json` archives read for migration compatibility) and
sends each untagged sermon's title, occasion, scripture, summary, and at most the first
6,000 transcript characters to an OpenAI-compatible chat endpoint. The model must choose
one to four labels from Georg's closed curated taxonomy; invented labels are discarded
and a response with no valid taxonomy label is counted as that sermon's failure rather
than written. Each successful state-object update is written immediately,
so stopping or interrupting a large run leaves completed sermons tagged and re-running
the command resumes after them. When at least one sermon is newly tagged, the archive is
rebuilt once at the end so topic pages, listings, and `search-index.json` are updated.

Useful options:

- `--model` and `--base-url` select the chat model and OpenAI-compatible endpoint
  (defaults: `gpt-4o-mini` and `https://api.openai.com/v1`). Endpoints must use HTTPS;
  plain HTTP is accepted only for a loopback server such as a local LLM runtime.
- `--api-key-env` names the environment variable containing the API key (default
  `OPENAI_API_KEY`). The key is never written to the archive or configuration.
- `--taxonomy-file` replaces the built-in taxonomy with either a newline-separated
  file or a JSON list of strings. Matching is case-insensitive, but stored topics use
  the file's canonical spelling.
- `--limit N` classifies at most `N` eligible sermons, useful for a small first batch.
- `--force` reclassifies sermons that already have topics.
- `--dry-run` reports what would be tagged without writing states or rebuilding.
- `--no-rebuild` writes state updates without regenerating the public archive.
- `--concurrency N` runs up to `N` classification requests in parallel (default 4).

The final summary reports scanned, already-tagged, empty, tagged, failed, and rebuilt
counts. Sermons with neither transcript nor summary text are skipped. Individual LLM or
malformed-response failures do not stop the batch; fix the cause and re-run the command.

### Exporting WordPress ChurchThemes sermons

`contrib/export_wp_ctc_sermons.php` is a generic, read-only PHP CLI exporter for
WordPress sites using the ChurchThemes `ctc_sermon` post type. Run it against a
disposable copy or carefully on the host with WP-CLI/PHP available:

```sh
php contrib/export_wp_ctc_sermons.php \
  --wp-load=/path/to/wp-load.php \
  --out=legacy-sermons.jsonl \
  --audio-base-url=https://podcast-files.example.org \
  --audio-dir=/path/to/local/audio \
  --skip-georg-published --exclude-podcast-excluded
```

Only `--wp-load` is required. By default JSONL goes to standard output. The exporter
reads published `ctc_sermon` posts; converts post HTML paragraphs, headings, lists,
line breaks, emphasis, and entities to conservative transcript Markdown; reads speaker,
series, and book/scripture terms; uses `_ctc_sermon_audio` with an `enclosure` fallback;
uses a local `--audio-dir` file stat for exact byte size and MIME when available;
preserves `post_date_gmt` as `published_at`, the permalink as `feed_guid`, and the
permalink path plus `_wp_old_slug` paths as `source_paths`. `--audio-base-url` rewrites
each audio filename onto a public prefix. `--skip-georg-published` omits posts carrying
`_georg_publication_key`, and `--exclude-podcast-excluded` omits posts marked excluded
from the legacy podcast. A concise count summary is printed to stderr. The exporter
never writes to WordPress or the database and contains no site-specific configuration.

## Migrating podcast subscribers from a legacy feed

When the archive is populated — including the imported legacy sermons — move existing
podcast subscribers to the new feed without losing them:

1. On the output's edit page, enable **Podcast feed migration mode** and save. The
   archive feed at `{base_url}/feed.xml` now carries an `<itunes:new-feed-url>` element
   pointing at itself. It can be left enabled harmlessly; some churches remove it after
   migration settles.
2. At the **legacy** feed address, serve an HTTP 301 redirect to the new feed URL.
   Apple Podcasts and most major clients honor the 301 by updating subscriptions in
   place; the `itunes:new-feed-url` tag covers clients that re-fetch the old URL
   through intermediaries. Because legacy sermon audio keeps its original URLs in the
   new feed, episodes subscribers already downloaded remain valid throughout.
3. For a legacy site hosted behind Cloudflare (the common case for R2-adjacent sites):
   in the Cloudflare dashboard for the legacy domain, create a **Redirect Rule** (Rules
   → Redirect Rules) matching the legacy feed path, e.g.
   `http.request.uri.path eq "/feed.xml"` (or `eq "/feed"` / `/rss` as appropriate) on
   the legacy hostname, with a **static** redirect to the new feed URL,
   e.g. `https://sermons.example.org/feed.xml`, status code **301**, preserving no
   query string. Deploy the rule and verify with
   `curl -I https://podcast-files.example.org/feed.xml` that the response is
   `301 Moved Permanently` with a `Location` header pointing at the new feed.
4. For a legacy site hosted on a conventional web server, configure the equivalent
   permanent redirect in the server or site configuration (e.g. an Apache `Redirect 301`
   or nginx `return 301`) from the legacy feed path to the new feed URL.
5. Leave the redirect in place indefinitely — podcast clients check the old feed
   address on their own schedules, some for months.
