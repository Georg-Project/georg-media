# Georg

Georg is an open-source, self-hosted application that turns recordings of Christian worship services into publishable sermons: it finds the sermon in a service recording, extracts the audio, transcribes and formats it, proposes metadata, lets a person review and correct everything, and then publishes the approved result through output modules (the first one targets WordPress sites using ChurchThemes' Church Content plugin).

> **Status:** Georg Media is an operable self-hosted application under active development. See [docs/architecture.md](docs/architecture.md) for what is shipped today and [docs/deploy-aws.md](docs/deploy-aws.md) for the reference deployment.

## Why "Georg"?

The project is named for **Georg Rörer (1492–1557)**, who recorded and preserved many of Martin Luther's sermons. Georg does a modern version of his work: capturing sermons so they can be kept and shared.

## Design in brief

- One Python application (FastAPI web UI + background worker), one container image.
- SQLite database and a local or S3-compatible artifact store.
- Interchangeable modules for **inputs** (e.g. Google Drive, uploads), **processors** (audio classification, sermon detection, transcription, formatting, metadata) and **outputs** (e.g. WordPress).
- Every processing stage keeps its intermediate results; a person approves a specific version before anything is published.

Georg was first built for one Lutheran congregation, but it avoids denomination-specific assumptions so other congregations can deploy and extend it.

## Installation

For a production deployment, follow the AWS reference deployment in [docs/deploy-aws.md](docs/deploy-aws.md). Development setup:

```sh
uv sync
uv run pytest
```

Requires Python 3.12+ and FFmpeg.

To try the processing stages on a recording without the database, copy
`georg.example.toml` to `georg.toml` and run:

```sh
uv sync --extra classify --extra whisper --extra llm
uv run georg run part1.mp4 part2.mp4 --out out/ --date 2026-11-01 --no-format
```

This writes the three MP3 renditions, the sermon transcript, and `report.json`
with the detected boundaries (the first run downloads the local detection model).
It also encodes a low-quality `preview` of the whole recording (cached by source
under the cache directory) for the review page's player. Classification and
transcription are cached, so re-running with
`--boundaries 0:02:10,0:31:20,0:52:05,1:14:30` only re-cuts the audio.

With the database: `uv run georg discover` records new recordings from the
configured inputs and queues them, and `uv run georg worker` processes the queue,
storing the renditions and a proposed sermon revision for review. A
`local_folder` input (one subfolder per service) works without Google Drive.

Reviewers work in the web UI: add an account with
`uv run georg user add alice --role reviewer` (prompts for a password), then start
it with `GEORG_SECRET_KEY=<random string> uv run georg web` and open
<http://127.0.0.1:8000>. There a reviewer listens to the whole recording (the `preview` player, in
recording time like the boundary fields) and low-quality previews of the sermon and
service as cut (with download links for the full-quality renditions), corrects the
boundaries, metadata, and transcript (each save is a new revision; moved boundaries
re-render the audio), and approves a revision for publishing. `georg web --dev`
uses a throwaway key and allows session cookies over plain HTTP; otherwise serve
it behind HTTPS.

Roles: `admin`, `reviewer` and `viewer`. Viewers see everything but can't save,
approve, publish, reprocess or run jobs. The Dashboard (`/`) shows summary cards,
recent services, what is processing, and — for admins — health: disk space, jobs, and
the version (commit from `$GEORG_GIT_COMMIT` if set). The Activity page (`/activity`)
is one chronological, filterable log of what Georg did — discoveries, processing,
approvals, publishes, failures, retries, retention cleanups, and settings or user
changes (the audit log) — plus the queued and running jobs and the "Check for new
recordings" button. Admins also get `/admin/users` (hidden with WordPress sign-in,
where users are managed on the website): add users, change roles, reset passwords
(typed, or generated and shown once), and disable or enable accounts. `/admin/settings`
has the effective settings, editable where allowed, with secrets masked, plus
connection tests for the inputs, outputs and SMTP.

Everyone can change their own password and email address at `/account`. With WordPress
sign-in there is no Account page: the email address comes from the website profile.

The Services list shows services fetched in the last 30 days, plus older ones that need
attention: needing review, edited since approval, publish failed, edited on the
website, or processing failed. A review is not counted as needing attention if the
website already has a sermon for that date published outside Georg. "All services"
shows the rest. Georg is not an archive: `[retention] days` (default 60) after the last
publication through Georg, or after discovery if never published, a daily worker job
deletes the service's stored files and keeps its database rows. `georg cleanup
--dry-run` lists what would be deleted and how many bytes.

## License

Georg is licensed under the **GNU Affero General Public License, version 3 only** (`AGPL-3.0-only`); see [LICENSE](LICENSE). If you run a modified version of Georg as a network service, the AGPL requires you to offer its source code to that service's users.

The WordPress plugin in `wordpress/georg-bridge` is licensed separately under **GPL-2.0-or-later**, the same as WordPress, so it can be distributed through WordPress.org; see its [LICENSE](wordpress/georg-bridge/LICENSE). It talks to Georg only over HTTP.

### Trademarks

"Georg", "Georg Cloud", and the Georg logo are trademarks. Self-hosting under the Georg name is welcome; see [TRADEMARKS.md](TRADEMARKS.md) for hosting services and modified versions.

### Copyright and AI-generated code

Much of Georg's source code is written by AI coding agents under human direction. Under current U.S. copyright law, material generated by AI without sufficient human authorship may not be protected by copyright. The AGPL applies to the copyrightable material in this project to the extent applicable rights exist; it does not create copyright where none exists. Human-authored contributions, creative human modifications, and the selection and arrangement of material may be protected. This explanation describes the project's understanding and does not modify the license.

The Git history and pull-request records document how the project was developed.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Coding agents should also read [AGENTS.md](AGENTS.md).
