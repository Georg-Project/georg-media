# Releasing and upgrading Georg

## Releasing a version

Georg's version lives in two places that must agree: `pyproject.toml`
(`[project] version`) and `src/georg/__init__.py` (`__version__`).

> **Irreversible-commitment pre-gate (Architect Charter v1.4.0).** Before tagging `vX.Y.Z` and before any forward-only database migration on a host, confirm:
>
> - **Who decides:** the project owner (Xan) — a release or tag requires explicit owner approval.
> - **Point of no return:** pushing the tag publishes moving GHCR tags (`:X.Y`, `:X`) that hosts pulling by major/minor will consume; a database migrated forward cannot be read by older code.
> - **Prerequisites:** version agreement in `pyproject.toml` and `src/georg/__init__.py`; CI green on `main`.
> - **Alternatives:** an exact-pin host upgrades only by explicit decision, so unpinned majors absorb the release immediately.
> - **Consequences:** published tags are effectively permanent (deleting a tag does not unpublish pulled images); migrations are forward-only.
> - **Recovery limits:** rollback restores the pre-migration database backup and previous image — data written post-migration is lost on rollback.
> - **Required approvals:** explicit owner approval for the release; upgrades on production hosts are owner-run.
> - **Safe pre-gate check:** dry-run `georg check-config` against the new image and confirm `<data_dir>/backups/` is writable before restarting containers — neither crosses a one-way gate.

1. Bump both to `X.Y.Z` on `main`.
2. `git tag vX.Y.Z && git push origin vX.Y.Z` — never tag anything else.
3. The `Release` workflow checks the tag matches the version, builds
   `deploy/Dockerfile` with the same extras `deploy/compose.yaml` uses, and pushes
   `ghcr.io/georg-project/georg-media:X.Y.Z`, `:X.Y` and `:X` to GHCR.

Releasing only publishes an image; nothing updates by itself.

## Upgrading a host

Hosts that build from a checkout keep working unchanged (`image` defaults to
`georg:local`). Hosts that want published images run, on the host:

```sh
sudo /opt/georg/deploy/upgrade.sh 0.2.0   # exact version
sudo /opt/georg/deploy/upgrade.sh 0       # newest image within major 0
```

The script first reclaims root-disk space: it removes older tagged Georg images from
both the current registry and the legacy `ghcr.io/xanc/georg` repository, then prunes
dangling images, while retaining every image used by the running `georg-web` and
`georg-worker` containers so rollback remains possible. It pulls
`ghcr.io/georg-project/georg-media:<version>` (`$GEORG_REGISTRY` overrides the
repository for private registries, testing, or hosts whose `/opt/georg` checkout
predates the repository rename), validates the host configuration against that image
with `georg check-config`, waits until no job is running (`georg db wait-idle`,
`$GEORG_UPGRADE_TIMEOUT` seconds, default 600), recreates `georg-web` and
`georg-worker`, and runs the same health check compose uses. A configuration failure
stops before any container restarts. On a later failure the script switches back to
the previous image and points at the pre-migration database backup.

The published image itself is smaller because `deploy/Dockerfile` sets
`UV_NO_CACHE=1` while installing dependencies: uv does not retain its package cache
inside the image layers. That does not change runtime behavior.

To make a pin survive a plain `docker compose up` (e.g. systemd restart), put
`GEORG_IMAGE=ghcr.io/georg-project/georg-media:0` in the compose env file. On
AWS that file, `/run/georg/host.env`, is rewritten at every boot, so put the
line in `/etc/georg/boot.env` instead; `georg-boot` copies it into `host.env`.
Images published before `0.1.10` remain at `ghcr.io/xanc/georg` for rollback.

**Pinning:** pin to a major (`0`, `1`) to take every release in that major — the
`X` tag moves to each new `X.Y.Z` — or pin an exact `X.Y.Z` to upgrade only by
an explicit decision. Skipping releases within a major is safe: migrations run
in order, so `0.1.0` → `0.4.0` applies the intermediate revisions. Migrations
run automatically when the new containers start; just before they run, Georg
writes a consistent copy of the database to `<data_dir>/backups/` (newest 5
kept) — on AWS this sits beside the database Litestream replicates and does not
interfere with it.

**Downgrades:** a database migrated by a newer Georg is refused — the newer
revision is unknown to older code and Georg will not start. Roll forward
instead.

## Rollback

The script already rolls the image back on a failed health check. To roll back
by hand, or when the migration itself ran but the new version is broken:

```sh
sudo systemctl stop georg
sudo mv /srv/georg/data/georg.sqlite3 /srv/georg/data/georg.sqlite3.failed
sudo cp /srv/georg/data/backups/<newest georg-*.sqlite> /srv/georg/data/georg.sqlite3
# Update GEORG_IMAGE=<previous image> in /etc/georg/boot.env (and /run/georg/host.env)
# so georg.service and future boots stay on the rolled-back release:
sudo sed -i 's|^GEORG_IMAGE=.*|GEORG_IMAGE=<previous image>|' /etc/georg/boot.env /run/georg/host.env
sudo systemctl start georg
```

On AWS, Litestream's continuous S3 replica is a second, older fallback (see
"Backups and restore" in `deploy-aws.md`) — restore it only if the local backups
are gone, since it also contains post-upgrade writes.
