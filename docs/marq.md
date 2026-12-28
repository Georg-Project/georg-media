# Marq bulletin import

Georg Media can connect to a church's [Marq](https://www.marq.com/) workspace, find the bulletin project for a service date, export it as a PDF, and pass the PDF through the same companion-document text extraction path used for metadata generation. This is optional: an unconfigured, unauthorized, unreachable, or unmatched Marq workspace only logs a warning and never prevents audio processing.

## Create the Marq OAuth app

1. Sign in to the church's Marq workspace as an account allowed to manage developer applications.
2. In the Marq developer portal, create an OAuth app for Georg Media.
3. Add Georg's redirect URI exactly as shown at the bottom of **Settings → Marq bulletins**. It has the form:

   ```text
   https://<georg-host>/admin/marq/callback
   ```

   The host must be the public HTTPS address operators use for Georg Media. If the reverse proxy or port differs, the browser-visible redirect URI and the URI registered in Marq must match character-for-character.
4. Grant these scopes:

   ```text
   project.content:readonly project.content.export offline_access
   ```

5. Copy the app's client ID and client secret into **Settings → Marq bulletins**. Georg stores the whole Marq configuration encrypted with `GEORG_SECRETS_KEY`; secrets are write-only in the browser and must never be committed or pasted into documentation.

Choose **Account token** when the bulletin projects belong to the workspace account itself, or **User token** when access must be limited to the authorizing user's visible projects. If unsure, start with an account token for a church-owned integration.

## Storage

Georg stores the whole singleton Marq configuration — client credentials, OAuth tokens, expiry, folder choice, DPI, token mode, and enabled flag — as one AES-256-GCM-encrypted JSON blob in the existing `setting_overrides` row named `marq.config`, using a Marq-specific encryption domain. The row is reserved internal state and is filtered out of ordinary `georg.toml` override assembly. Keeping the token pair inside this single row lets a refresh replace the access token, refresh token, and expiry atomically. Exported bulletin PDFs are separate content artifacts, not part of this encrypted settings row.

## Connect and test

1. Save the client ID, client secret, token type, optional folder ID, PDF export DPI, and enabled toggle.
2. Choose **Connect Marq**. Marq opens its authorization page; approve access for the church workspace.
3. Georg exchanges the returned authorization code at Marq's token endpoint and stores the resulting access token, refresh token, and expiry.
4. Choose **Test connection**. Georg lists visible folders and recent projects without printing tokens or secrets.

An optional folder ID limits project discovery to one folder. Leave it empty only when the workspace's visible project list is small enough and does not contain unrelated documents with service-like dates.

## Refresh-token rotation

Marq rotates refresh tokens on every refresh and invalidates the previous access-token/refresh-token pair immediately. Georg therefore treats the token pair as one value: the replacement pair and expiry are written to the encrypted singleton settings row in one database update before the new access token is used. Do not copy access tokens or refresh tokens into files, logs, environment variables, or another Georg instance.

If Marq access is revoked or token persistence is lost, reconnect from **Settings → Marq bulletins**. **Disconnect** clears only the OAuth tokens; the encrypted client ID and client secret remain so reconnecting does not require re-entering them.

## Bulletin matching and processing

During service processing, Georg lists the configured folder (or visible projects), then matches project names containing the service date in common church-bulletin formats, including:

- `YYYY-MM-DD`
- `MM.DD.YY` and `MM.DD.YYYY`
- `MM-DD-YY` and `MM-DD-YYYY`
- `Month D, YYYY`
- `Mon D YYYY`

One- and two-digit month/day forms are accepted where Marq project names omit leading zeroes. When several projects contain the same date, the most recently modified project wins; the service title only breaks ties. Georg creates a PDF export job at the configured DPI, polls it with a bounded timeout, requires an HTTPS download URL, and rejects downloads larger than 25 MiB.

The downloaded file is named `marq-bulletin.pdf` in the service work directory and is passed to `documents.extract_text()`, so bulletin text participates in occasion and Scripture metadata generation like other companion documents. Georg also copies the PDF into its content-addressed artifact store and catalogues it as a `bulletin_pdf` artifact (`application/pdf`) on the service. When a sermon from that service is approved, publication requests carry the artifact to outputs. In particular, a `static_archive` output with **Include bulletin PDF** enabled publishes it as `assets/bulletins/<sha256>.pdf`, renders the sermon-page download link, and exposes `bulletin_url` in `latest.json`; see [docs/static-archive.md](static-archive.md#bulletin-pdf-publishing). If no Marq project matches, a companion `.pdf` document from the input is catalogued through the same artifact path instead; when several companion PDFs exist, Georg uses the first in name order. A successful reprocess replaces that selection, so removing the bulletin source removes the stale catalog entry rather than publishing the old PDF again.

## Privacy and Loss Test notes

- Bulletins often contain names, prayer requests, contact details, or family announcements. They are sensitive church documents even when the worship recording itself is public.
- Georg contacts only Marq's documented OAuth, REST API, and export download endpoints. Tokens and client secrets are encrypted at rest with the deployment's `GEORG_SECRETS_KEY` and are never rendered in the admin UI.
- The OAuth client belongs in the church's own Marq workspace. No church-specific client IDs, folder IDs, project IDs, redirect hostnames, or exported bulletins belong in this public repository.
- A competent successor can recreate the integration from this document plus access to the church's Marq workspace and the deployment secrets. Loss of `GEORG_SECRETS_KEY` makes the encrypted credentials unreadable; the recovery path is to create or reuse the Marq OAuth app credentials and connect again, not to bypass encryption.
- `georg export` removes the encrypted Marq settings row because instance bundles never carry secrets. After importing or moving an instance, save the client credentials and connect Marq again on the new host.
