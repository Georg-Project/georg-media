# Static sermon archive

The optional `static_archive` output publishes approved sermons as a static website in
your own S3 bucket behind a CDN such as CloudFront (ADR 0006). Everything it publishes
is **public**: sermon audio, transcripts, and metadata are visible to anyone on the
internet. The archive keeps serving while Georg itself is stopped, and it is unaffected
by retention cleanup of Georg's working files.

## Configuring the output

Add it under **Admin → Inputs & Outputs → Add output → Static sermon archive**.

- **Bucket / region / prefix**: the private S3 bucket (and optional key prefix) the
  archive lives in. The bucket itself never needs public access; the CDN reads it
  through origin access control.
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
