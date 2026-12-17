# 0004. Configurable inputs and outputs with known-good configuration history

**Status:** Proposed

## Context

Today `[[inputs]]` and `[[outputs]]` live in `georg.toml`, with secrets referenced via `env:NAME` or host file paths. Admin phase 2 added `setting_overrides` and `audit_log` for a small set of scalar overrides on existing TOML modules, but admins still cannot add, remove, enable/disable, or fully reconfigure inputs and outputs in the web UI.

The owner requires that inputs and outputs be fully configurable in Georg's web UI, and that every configuration that has ever succeeded be saved with its creation date and last-worked date so an admin can restore a known-good state in one click if someone misconfigures a connection.

## Decision

### 1. Data model

Add two tables in SQLite (via Alembic migration):

- **`module_configs`** — one row per configured input or output:
  - `id` (PK)
  - `kind` (`'input'` | `'output'`)
  - `name` (`^[a-z][a-z0-9_-]*$`, unique per `kind`, immutable after creation so `publications.target_name`, `publication_key`, and `services.hints["input"]` stay stable)
  - `module_type` (e.g. `google_drive`, `s3`, `wordpress`, `sftp`, `google_drive_upload`; immutable per module so version history stays type-consistent)
  - `enabled` (`bool`, default `true`)
  - `current_version_id` (FK → `module_config_versions.id`, `use_alter=True`, matching `sermons.current_revision_id`)
  - `position` (`int`, preserves display, discovery, and publish order)
  - `created_at`, `updated_at`
  - `deleted_at` (`datetime | None` — soft-delete so removed modules keep their full history and can be restored)

- **`module_config_versions`** — append-only, immutable snapshots:
  - `id` (PK)
  - `module_config_id` (FK → `module_configs.id`, `ON DELETE RESTRICT`)
  - `number` (`int`, 1-based per module, `UNIQUE(module_config_id, number)`)
  - `renditions` (JSON `list[str]`, empty for inputs)
  - `transcript` (`bool`, `false` for inputs)
  - `options_json` (JSON `dict[str, Any]` — non-secret options plus any `env:NAME` references)
  - `secrets_ciphertext` (`LargeBinary | None` — encrypted JSON map of `{field: plaintext}` for DB-stored secrets)
  - `source` (`'toml_import'` | `'ui'` | `'restore'`)
  - `restored_from_version_id` (nullable FK → `module_config_versions.id`)
  - `created_at`
  - `created_by` (nullable FK → `users.id`)
  - `last_worked_at` (`datetime | None`)

Immutability follows the `sermon_revisions` pattern: SQLite triggers forbid `DELETE` on `module_config_versions` and forbid `UPDATE` on every column except advancing `last_worked_at`. Versions are never deleted automatically, whether or not they have worked. Restoring an older version inserts a new current version copying its `renditions`, `transcript`, `options_json`, and `secrets_ciphertext`, with `source = 'restore'` and `restored_from_version_id` set, and writes an `audit_log` row.

### 2. Secrets storage, encryption, and key provisioning

- **Storage:** DB-stored secrets live in `module_config_versions.secrets_ciphertext`, encrypted with `cryptography.fernet.MultiFernet` (authenticated AES-128-CBC + HMAC-SHA256) — or `AESGCM` with version byte and AAD `(module_config_id, number)`. `cryptography` is already a transitive dependency of `paramiko` and is dual-licensed Apache-2.0 / BSD-3-Clause (AGPL-3.0-compatible); we add it explicitly to `pyproject.toml` and `docs/dependencies.md`.
- **Why encrypted in SQLite rather than per-version AWS SSM parameters:**
  1. Every historical version retains its own credentials, so one-click restore still works after keys or passwords are rotated.
  2. One code path works identically on Docker and AWS, with no AWS API calls during web requests or worker jobs.
  3. The EC2 IAM role keeps least-privilege read-only SSM access (no `ssm:PutParameter` needed).
  4. Litestream's S3 SQLite backups hold only ciphertext, unreadable without the master key.
- **Key provisioning:** A dedicated key `GEORG_SECRETS_KEY` (separate from `GEORG_SECRET_KEY` so rotating web session cookies does not invalidate stored module secrets), or `GEORG_SECRETS_KEY_FILE` for mounted secret files. Accepts a comma-separated list of keys for manual rotation (first encrypts, all decrypt). A CLI helper `georg secrets generate-key` generates a key.
  - **Docker:** set `GEORG_SECRETS_KEY` in `georg.env` (mode `0600`) or mount a Docker secret file and set `GEORG_SECRETS_KEY_FILE`.
  - **AWS:** store `/georg/GEORG_SECRETS_KEY` as an SSM `SecureString` alongside `/georg/GEORG_SECRET_KEY` (`docs/deploy-aws.md`). `deploy/aws/boot/georg_boot.py` already loads every `/georg/NAME` parameter into `/run/georg/georg.env` on tmpfs at boot, so no boot-script or IAM changes are needed.
  - **When unset:** Georg still runs normally using `env:NAME` references (including TOML-imported modules). Saving a literal secret in the UI is rejected with a plain message explaining that `GEORG_SECRETS_KEY` must be set.
- **Write-only UI & redaction:** Each module declares its secret option fields explicitly (`wordpress.key`, `sftp.password`, `sftp.key_passphrase`, `sftp.private_key`, `google_drive.credentials_json`, `google_drive_upload.credentials_json`). The UI renders only status (`Saved in Georg`, `From server (env:NAME — set/missing)`, or `Not set`); leaving a secret blank on edit preserves the existing value. Plaintext secrets never appear in `GeorgConfig.model_dump()`, templates, `audit_log` (which records only which secret field names changed), or connection-check output (redacted with `redact()`).
- **File-backed secrets (Drive JSON & SSH keys):** Add optional in-memory secret fields to existing options models — `credentials_json: str | None = None` on `GoogleDriveInputOptions` and `GoogleDriveUploadOptions` (consumed by `GoogleTokens`), and `private_key: str | None = None` on `SftpOptions` (loaded via `io.StringIO` into `paramiko.PKey`) — while keeping `credentials_file` and `key_path` working for TOML/`env:NAME` configs. Modules stay pure and DB-free, and uploaded secrets never touch disk.
- **Host-path safety:** Browser forms never allow entering arbitrary server filesystem paths (`local_folder.root`, `credentials_file`, `key_path`, `known_hosts`). A `local_folder` input imported from TOML is shown read-only (may be enabled/disabled or removed, not created or repointed in the UI). For Drive/SFTP, admins can keep an imported server path or switch to an uploaded/pasted secret.
- **Instance export (`georg export`):** Scrubs `secrets_ciphertext` to `NULL` in the exported SQLite snapshot so `.georg` bundles remain secret-free (`docs/moving-an-instance.md`). Non-secret options and version history travel with the bundle; on the new host, admins re-enter any DB-stored secrets before `georg resume`.

### 3. Runtime config assembly and live reload

- A single core function `assemble_config(file_config, overrides, active_modules)` builds the effective `GeorgConfig`:
  1. Applies non-input/output `setting_overrides` onto `file_config`.
  2. Replaces `config.inputs` and `config.outputs` with the enabled, non-deleted `module_configs` (ordered by `position, id`).
  3. Places opaque tokens (`dbsecret:<version_id>:<field>`) in `options` rather than plaintext, and records `version_id: int | None = None` on `NamedModuleConfig` / `OutputConfig` (leaving `None` for DB-free CLI runs such as `georg run`).
  4. Relaxes `GeorgConfig.inputs` from `min_length=1` to `default=()` so admins can temporarily disable all inputs without breaking config validation.
- `build_input()` and `build_output()` accept a `SecretResolver` that resolves both `env:NAME` and `dbsecret:<version_id>:<field>` only when constructing the module instance.
- **No container restart required:**
  - **Web** calls `replace_config()` immediately after every save, toggle, remove, or restore, and refreshes if the DB fingerprint changes.
  - **Worker** already calls `refresh_settings()` before every poll tick and before every job (`Worker.run_once()`). Extending `fingerprint()` to include `(module_config.id, current_version_id, enabled, deleted_at)` makes the worker pick up changes automatically on the next job or poll cycle (≤30s).

### 4. Stamping `last_worked_at`

- **Stamped only on real operations, not on read-only connection checks:**
  - **Inputs:** when `discover()` finishes iterating that input without error, or when `fetch()` / `fetch_media()` succeeds for a service from that input.
  - **Outputs:** when `publish()` succeeds and returns an `ExternalRef`.
- **Why not `check()`:** `ConnectionCheck.check()` is read-only (`georg/core/checks.py`). It verifies network reachability and authentication, not write permissions, upload paths, or template rendering (for example, a read-only Drive credential or unwritable SFTP directory can pass `check()` and fail `publish()`). Restricting `last_worked_at` to real operations guarantees that any version carrying a "Last worked" date actually succeeded end-to-end.
- **Exact-version pinning:** The worker captures `version_id` when constructing the input or output for a job and stamps `last_worked_at` on that exact version row, so an admin edit made while a job is running cannot mis-stamp the newer version.

### 5. Migration from `georg.toml`

- **One-time import into the database as version 1** (rather than keeping TOML as a live base with DB overrides and tombstones).
  - Keeps a single source of truth after migration: add, edit, disable, remove, and restore all operate uniformly on `module_configs` / `module_config_versions` without three-way merge conflicts if `georg.toml` changes later.
  - On first startup after the Alembic migration (guarded by a one-time `modules_seeded_at` column on `instance_identity` so removing all modules later never re-imports TOML), Georg imports every `[[inputs]]` and `[[outputs]]` entry from `georg.toml` as version 1 (`source = 'toml_import'`), folding in any existing phase-2 `setting_overrides` rows under `inputs.<name>.*` and `outputs.<name>.*` and removing those migrated keys from `setting_overrides`.
  - Existing `env:NAME` references are imported verbatim, so existing deployments (such as St. Paul's Drive, S3, WordPress, SFTP, and Drive archive) continue working with zero changes to `georg.toml`, environment variables, or SSM.
  - After import, `[[inputs]]` and `[[outputs]]` in `georg.toml` are ignored by web and worker (startup logs a warning if they differ from the DB). `georg run` (DB-free local CLI) continues reading `georg.toml` directly.
  - Per-input/output rows in `settings_view.editable_settings()` are removed once the dedicated Inputs & Outputs UI ships, avoiding duplicate edit paths.

### 6. Web UI pages

To keep wording plain and minimize overlap with parallel work on Settings and navigation (`base.html`, `admin_settings.html`, `settings_view.py`), the new UI lives on dedicated routes reached from a link on `/admin/settings`:

1. **Inputs & Outputs** (`/admin/inputs-outputs`):
   - **Inputs** and **Outputs** sections. Each item shows its name, plain type label ("Google Drive", "S3", "WordPress", "SFTP", "Google Drive archive"), status (`Enabled` / `Disabled`), `Last worked` date (or `Never`), current version number, and actions: **Test connection** (inline htmx), **Edit**, **History**, **Disable / Enable**, **Remove**.
   - **Add input** and **Add output** buttons (choose type → typed form).
   - Collapsible **Removed** section listing soft-deleted modules so their history can still be inspected and restored.
2. **Add / Edit** (`/admin/inputs-outputs/{kind}/new`, `/admin/inputs-outputs/{kind}/{name}/edit`):
   - Typed form generated from the module's Pydantic options model (`GoogleDriveInputOptions`, `S3InputOptions`, `WordPressOptions`, `SftpOptions`, `GoogleDriveUploadOptions`), plus `renditions` checkboxes and `transcript` checkbox for outputs.
   - Everyday fields shown by default; technical fields (timeouts, retries, chunk size, patterns, taxonomy mappings) behind an **Advanced options** toggle.
   - Write-only secret inputs (text or file upload for Drive JSON / SSH private key) with current status badge.
   - Inline **Test connection** button that validates and tests the *unsaved* form candidate (merging kept secrets from the current version) before saving.
3. **History** (`/admin/inputs-outputs/{kind}/{name}/history`):
   - Versions newest-first: version number, **Created**, **Last worked**, who saved it, how it was created (`Imported from config`, `Edited`, `Restored from vN`), masked option summary, and one-click **Restore**.

### 7. Out of scope

- Machine-level and lockout-risk settings (`data_dir`, database path, `wordpress_auth`, `idle_shutdown_command`, AWS schedule/CloudFormation) stay TOML-only.
- Processors, rendition creation/deletion, and SMTP configuration.
- Renaming an existing input or output's `name`.
- Changes to `georg.core.contracts` (modules remain DB-free).
- Automatic secret rotation or AWS KMS envelope encryption.
- Multi-host config push (Georg is one instance per church, ADR 0003).

## Consequences

- Admins can manage all church inputs and outputs and roll back mistakes to any previously working configuration in one click, without SSH or container restarts.
- Existing TOML + `env:NAME` deployments upgrade with zero downtime and zero config changes; `GEORG_SECRETS_KEY` is only required once an admin stores a new secret through the UI.
- `cryptography` becomes a direct runtime dependency in `pyproject.toml` (already installed transitively via `paramiko`).
- `GoogleTokens` and `SftpOptions` gain additive in-memory secret fields (`credentials_json`, `private_key`) alongside existing file-path options.

## Open questions for review

1. **Encryption primitive:** `MultiFernet` (simple, standard key-rotation support out of the box) vs. `AESGCM` with per-row AAD `(module_config_id, number)`? Both use `cryptography`; `AESGCM` prevents cross-row ciphertext transplant, while `MultiFernet` is simpler. Recommendation: `AESGCM` with a 1-byte format version + key-list support (~40 lines) or `MultiFernet` — happy to use whichever the lead prefers.
2. **Everyday WordPress settings (`status`, `transcript`) on `/admin/settings`:** Once Inputs & Outputs has its own page, should `/admin/settings` link to Inputs & Outputs and drop the phase-2 WordPress rows, or keep a read-only summary/shortcut? Recommendation: drop the duplicate edit rows from `/admin/settings` and link prominently to Inputs & Outputs so there is only one place to edit outputs.
