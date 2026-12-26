# 0002. AGPL-3.0-only, with an explicit note on AI-generated code

**Status:** Accepted

## Context

The project owner wants Georg to stay free software, including when modified versions are offered as network services. Much of the code is AI-generated and may not be copyrightable under current U.S. law.

## Decision

- License: unmodified AGPL-3.0 text in `LICENSE`; SPDX identifier `AGPL-3.0-only` at the top of each source file; no generated copyright lines.
- The README explains that the license applies to copyrightable material to the extent rights exist, without modifying the license.
- Contributions are accepted under AGPL-3.0-only to the extent contributors hold rights; no copyright assignment.
- CI checks SPDX headers and that runtime dependencies use AGPL-compatible licenses.
- The web UI links to the corresponding source (AGPL section 13).

## Consequences

Commercial use remains permitted. Files are not classified as copyrightable or not. Git and PR history serve as provenance records.

## Addendum (2026-12-26): exact running source tarball — owner-approved

**Status:** Accepted (owner-approved, Xan, 2026-12-26)

The section 13 "corresponding source" offer is implemented by serving the exact running source tree rather than linking to a repository host:

- The Docker image build archives the exact build context into `/app/source.tar.gz` (see `deploy/Dockerfile`); `.dockerignore` keeps `.git`, secrets, `.env` files, caches, and untracked local files out of the context, and the tar excludes repeat them as belt-and-braces.
- `GET /source.tar.gz` is unauthenticated — AGPL-3.0 section 13 requires access for network users, so it must not redirect to sign-in even when WordPress SSO or OIDC is enabled — and responds `application/gzip` with `Content-Disposition: attachment; filename="georg-media-<version>-source.tar.gz"`.
- Outside Docker the file does not exist; the endpoint then answers `404` with a plain-text explanation and no path disclosure. The `GEORG_SOURCE_TARBALL` environment variable (or the `source_tarball` argument to `create_app()`) points the endpoint at an archive in development or non-Docker deployments.
- The UI footer "Source code" link defaults to `/source.tar.gz`; `GEORG_SOURCE_URL` remains an explicit override for forks.

Alternative considered and rejected: linking to the public GitHub repository — a repository host link does not guarantee the exact running source (unreleased or modified deployments), while the tarball is built from the same context as the image itself.
