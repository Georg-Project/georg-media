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
