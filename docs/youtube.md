# YouTube video output

The optional `youtube` output uploads rendered service videos to the church's **own**
YouTube channel using bring-your-own (BYO) OAuth 2.0 credentials. Georg never operates
a shared Google app or channel: every deployment uses credentials the church creates
in its own Google Cloud project, and quota consumption is entirely the church's own.

The output publishes the video rendition named by `video_rendition` (default
`sermon_video`), rendered by the pipeline video engine in the mode given by
`video_mode` (`sermon_only` or `sermon_and_readings`; `full_service` is deliberately
not enabled yet). New uploads default to **unlisted** privacy — never public by
accident — and to category 27 (Education).

## Google Cloud setup (one time, per church)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project for
   the church and enable the **YouTube Data API v3**.
2. Configure the OAuth consent screen (external is fine) and add the scopes
   `https://www.googleapis.com/auth/youtube.upload` and
   `https://www.googleapis.com/auth/youtube.readonly`; these suffice for uploading
   videos and for Georg's connection check. If you plan to set `playlist_id`, adding
   uploaded videos to a playlist requires the broader
   `https://www.googleapis.com/auth/youtube` scope (or
   `https://www.googleapis.com/auth/youtube.force-ssl`) instead. Because
   the app is in testing mode unless verified, add the channel's Google account as a
   test user. Refresh tokens for unverified apps in testing mode expire after 7 days — either verify the
   app or re-authorize weekly; see the quota notes below before deciding.
3. Create an **OAuth client ID** (type *Web application* or *Desktop app*).
4. Complete one consent flow as the channel owner, e.g. with the
   [OAuth 2.0 Playground](https://developers.google.com/oauthplayground/) (using your
   own client id/secret in its settings) authorized for the scopes above, and
   exchange the resulting authorization code for tokens. Copy the **refresh token**.
5. In Georg under **Admin → Inputs & Outputs → Add output → YouTube channel**, enter
   the client id, client secret, and refresh token. The secret fields are stored
   encrypted; `env:NAME` references also work from server-seeded configuration.
6. Use the connection check on the settings page: it refreshes the token and reads
   the channel title (`channels?part=snippet&mine=true`), confirming the right
   channel is connected.

## How publishing works

- Uploads use the resumable upload protocol: Georg initiates a session with the video
  metadata (`POST /upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`),
  then streams the MP4 in 8 MiB chunks with `Content-Range` headers, so even large
  service videos never sit in memory.
- Transient failures (HTTP 429, 5xx, network errors, daily-quota exhaustion) are
  retried by the job queue; authentication and configuration failures are not.
- When a sermon is re-published, Georg already holds the video id in its publication
  record (`ExternalRef`), so it **updates** the video's metadata
  (`PUT /youtube/v3/videos?part=snippet,status`) instead of uploading a duplicate.
- If `playlist_id` is set, each uploaded video is inserted into that playlist; this
  API call is not covered by `youtube.upload` and needs the broader `youtube` (or
  `youtube.force-ssl`) OAuth scope noted above.
- If the publication metadata carries `video_chapters` (copied from the video
  rendition artifact at publish time) and `include_chapters` is on, chapter
  timestamps (`0:00 Reading`, `12:34 Sermon`, …) are formatted into the
  description, which YouTube turns into clickable chapters.

## Copying the rendered MP4 elsewhere

Rendered videos are output-specific artifacts rather than configured MP3
`RenditionSpec`s. An SFTP or Google Drive archive output can copy the same MP4 by
setting its `rendition` option to the producing output's `video_rendition`
(`sermon_video` by default). Leave the shared **Renditions** checkboxes empty for
that file-drop output; they refer to statically configured MP3 renditions. For a
Google Drive archive, also set `mime` to `video/mp4` and use an `.mp4` filename.
The producing video output must be enabled when the file-drop output is saved.

## Quota notes

The YouTube Data API v3 default quota is **10,000 units per day**. Relevant costs:

| Operation | Units |
| --- | --- |
| `videos.insert` (one upload) | 1,600 |
| `videos.update` (metadata) | 50 |
| `playlistItems.insert` | 50 |
| `channels.list` (connection check) | 1 |
| `search.list` | 100 |

A typical Sunday is one or two uploads (~3,200 units), leaving comfortable headroom.
Because `search.list` costs 100 units per call and the API offers no way to query
videos by a custom key, `find_existing` does **not** scan the channel: Georg relies on
its own publication records for idempotency. If a video is deleted on YouTube but not
in Georg, re-publish by clearing the publication record rather than relying on
discovery.

## Description and metadata

The description is assembled from the approved metadata: summary, preacher, scripture
references, liturgical occasion, service date, optional chapters, and the optional
`description_footer` (a good place for the church website link). `tags` apply to every
upload. Title falls back to `<date> service` when the sermon has no title.
