# Static sermon archive

The optional `static_archive` output publishes approved sermons as a static website in
your own AWS S3 or S3-compatible bucket (Cloudflare R2, Backblaze B2, or MinIO),
normally behind a CDN or custom domain (ADR 0006). Everything it publishes
is **public**: sermon audio, transcripts, and metadata are visible to anyone on the
internet. The archive keeps serving while Georg itself is stopped, and it is unaffected
by retention cleanup of Georg's working files.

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
- **Branding**: logo (PNG or WebP, at most 256 KiB), optional favicon (PNG or ICO, at
  most 64 KiB), accent color and optional color overrides, a curated font preset, church
  name, archive title, and a link back to your main website. SVG logos are not
  supported: SVG can carry active content, so uploads are validated as raster images
  only. Text colors are checked for WCAG contrast; impossible combinations are rejected
  and borderline ones produce a warning.

Saving branding, theme, or church metadata queues a lightweight **archive rebuild**:
pages, the theme stylesheet, the feed, and search indexes are regenerated without
re-uploading or reprocessing any sermon audio. You can also press **Rebuild archive**
on the output's edit page at any time.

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

## Embedding the latest sermon on your main website

Every build writes `latest.json` at the archive root with the newest published sermon:

```json
{
  "schema": 1,
  "sermon": {
    "title": "Great Expectations",
    "date": "2026-11-01",
    "preacher": "Jane Doe",
    "series": null,
    "scripture": ["John 3:16-17"],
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
    scripture: string[]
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

### St. Paul walkthrough: legacy audio in the same R2 bucket

This is the end-to-end path for a church whose existing sermon audio already lives in
the same Cloudflare R2 bucket the archive will use, served by a legacy site such as
`podcast.stpaulaustin.org`.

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
`podcast.stpaulaustin.org` — paste or upload a small CSV instead of browsing:

```
url,date,title,preacher,series,scripture,summary,duration
https://podcast.stpaulaustin.org/audio/2015-03-01.mp3,2015-03-01,The Word Became Flesh,Rev. Smith,Lent,John 1:1-14,,32:45
```

`url`, `date`, and `title` are required; the rest are optional. Press **Preview rows**,
edit anything in place, then verify and import exactly as above. Re-importing the same
CSV later updates the same sermons rather than duplicating them.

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
   `curl -I https://podcast.stpaulaustin.org/feed.xml` that the response is
   `301 Moved Permanently` with a `Location` header pointing at the new feed.
4. For a legacy site hosted on a conventional web server, configure the equivalent
   permanent redirect in the server or site configuration (e.g. an Apache `Redirect 301`
   or nginx `return 301`) from the legacy feed path to the new feed URL.
5. Leave the redirect in place indefinitely — podcast clients check the old feed
   address on their own schedules, some for months.
