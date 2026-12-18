# 0005. UI-managed WordPress single sign-on (SSO)

**Status:** Proposed

## Context

Today `[wordpress_auth]` (`enabled`, `site_url`, `key_id`, `key`, `allow_insecure_http` in `src/georg/core/config.py`) is configured only in `georg.toml`. ADR 0004 explicitly left `wordpress_auth` server-only because of lockout risk, and `/admin/settings` renders it as a read-only deployment switch (`src/georg/web/settings_view.py`).

In practice, configuring which WordPress site provides SSO, rotating its bridge key, or enabling/disabling WordPress sign-in requires SSH/SSM access to edit `georg.toml` and restart the web container. That creates recurring operator support work whenever a church enables SSO, changes site URLs, or troubleshoots sign-in.

This ADR proposes making `[wordpress_auth]` safely UI-managed while keeping Georg Media fully self-hosted (one instance per church, ADR 0003) with no dependency on any central authentication or billing service.

## Decision

### 1. Data model and secrets

#### Why a dedicated singleton table pair (not `module_configs`)

`module_configs` / `module_config_versions` (ADR 0004) model an ordered, multi-instance, soft-deletable list of pipeline inputs and outputs (`position`, `deleted_at`, `renditions`, `transcript`, `name` unique per `kind`, `kind IN ('input', 'output')`) consumed by both web and worker. WordPress SSO is a singleton web-layer authentication setting with distinct lockout-prevention rules and no worker or pipeline involvement. Reusing `module_configs` would require loosening its `kind` check constraint and filtering `'auth'` out of every input/output query, UI view, and TOML-diff check.

Instead, add two dedicated SQLite tables via Alembic migration:

- **`wordpress_auth_config`** — singleton row (`CheckConstraint("id = 1", name="single_row")`, matching `instance_identity`):
  - `id` (PK, `= 1`)
  - `current_version_id` (nullable FK → `wordpress_auth_versions.id`, `use_alter=True`)
  - `seeded_at` (`datetime | None` — one-time TOML import guard, analogous to `instance_identity.modules_seeded_at`)
  - `updated_at` (`datetime`)

- **`wordpress_auth_versions`** — append-only, immutable snapshots:
  - `id` (PK)
  - `number` (`int`, 1-based, `UNIQUE`, `CheckConstraint("number >= 1")`)
  - `enabled` (`bool`, default `false`)
  - `site_url` (`str | None`)
  - `key_id` (`str | None`)
  - `key_ref` (`str | None` — `"env:NAME"`, `"dbsecret:"` placeholder when stored in `secrets_ciphertext`, or `None`)
  - `allow_insecure_http` (`bool`, default `false`)
  - `secrets_ciphertext` (`LargeBinary | None` — encrypted JSON `{"key": "<plaintext>"}` when DB-stored)
  - `source` (`'toml_import'` | `'ui'` | `'restore'` | `'cli'`)
  - `restored_from_version_id` (nullable FK → `wordpress_auth_versions.id`)
  - `created_at` (`datetime`)
  - `created_by` (nullable FK → `users.id` — `NULL` for `toml_import` and `cli`)
  - `last_worked_at` (`datetime | None`)

Immutability follows `module_config_versions`: SQLite triggers forbid `DELETE` on `wordpress_auth_versions` and forbid `UPDATE` on every column except advancing `last_worked_at` (and `georg export` clearing `secrets_ciphertext`). Restoring an older version inserts a new current version with `source = 'restore'`, `restored_from_version_id` set, and `secrets_ciphertext` re-encrypted under the new version's AAD, subject to the same lockout guards as saving (§3).

#### Secrets encryption and runtime tokens

- **Encryption:** Reuse ADR 0004's `SecretBox` (`src/georg/core/secrets.py` — `AESGCM`, 256-bit key from `$GEORG_SECRETS_KEY` / `$GEORG_SECRETS_KEY_FILE`, comma-separated key rotation, random 96-bit nonce, format version `0x01`). Use domain-separated AAD `f"georg:wordpress_auth:v{version_number}".encode()` so ciphertexts cannot be transplanted between `wordpress_auth_versions` and `module_config_versions` or across versions.
- **When `$GEORG_SECRETS_KEY` is unset:** `env:NAME` references continue working normally. Saving a literal key in the UI is rejected with a plain message explaining that `GEORG_SECRETS_KEY` must be configured.
- **Opaque runtime token:** Add `version_id: int | None = None` to `WordPressAuthConfig` (matching `NamedModuleConfig.version_id`). When assembled from the database with a DB-stored key, `WordPressAuthConfig.key` holds `dbsecret:wp_auth:<version_id>:key`. Extend `parse_db_secret_ref()` and `make_secret_resolver()` to resolve both `dbsecret:<version_id>:<field>` (modules) and `dbsecret:wp_auth:<version_id>:key` (SSO). Because the token starts with `DB_SECRET_PREFIX` (`"dbsecret:"`), `settings_view.mask()` and `secret_values()` automatically mask and redact it everywhere — plaintext never appears in `GeorgConfig.model_dump()`, templates, `audit_log`, or check output.

#### Stamping `last_worked_at`

- **Stamped only on real verified SSO sign-ins:** In `wordpress_login_callback()` (`src/georg/web/app.py`), inside the same transaction that records `ConsumedAssertion` and runs `UserRepository.sync_external()`, stamp `last_worked_at` on the exact `auth.version_id` that verified the assertion.
- **Why not on connection checks:** Server-to-server checks prove key validity and plugin reachability, not the full browser redirect loop, session cookie `SameSite=Lax` return, or exact `GEORG_BRIDGE_GEORG_URL` match. Stamping only on real sign-ins guarantees every version with a "Last worked" date actually signed a user in end-to-end.
- **Exact-version pinning:** Capture `auth.version_id` before verifying the assertion so a concurrent admin edit cannot mis-stamp a newer version.

### 2. One-time migration from `georg.toml`

Mirrors ADR 0004 §5 (`seed_modules_from_toml` in `src/georg/db/module_store.py`):

- **One-time import:** On first startup after the migration (when `wordpress_auth_config.seeded_at` is `NULL`, guarded by an immediate write transaction so concurrent starts cannot race):
  - If `[wordpress_auth]` is present in `georg.toml`, insert version 1 (`source = 'toml_import'`), preserving `env:NAME` references verbatim in `key_ref`. If `key` is a literal string, encrypt it into `secrets_ciphertext` when `GEORG_SECRETS_KEY` is set; otherwise store it with a startup warning naming the field (never its value), matching `_prepare_toml_module()`.
  - If `[wordpress_auth]` is absent, mark `seeded_at` with `current_version_id = NULL` (disabled, local password sign-in).
- **Zero-downtime upgrade:** Existing deployments using `[wordpress_auth]` with `env:NAME` upgrade with zero changes to `georg.toml`, environment variables, or AWS SSM.
- **Precedence and drift warning:** Once `seeded_at` is set, the database is the sole source of truth for `web` and DB-backed CLI commands; `[wordpress_auth]` in `georg.toml` is ignored. On subsequent startups, if `[wordpress_auth]` in `georg.toml` differs from the active DB version (comparing `enabled`, `site_url`, `key_id`, `allow_insecure_http`, and `env:` reference name — never logging secrets), log a `WARNING` noting that TOML `[wordpress_auth]` is ignored after initial import and changes belong in `/admin/sign-in` or `georg auth`.

### 3. Lockout prevention and recovery

#### Guard 1: Live handshake before enabling or changing an enabled config

Saving a version with `enabled = true` (via **Save** or **Restore**) requires a passing live server-side verification against the candidate config (merging the kept key from the current version when the write-only key field is left blank):

1. **Signed bridge check (`GET <site_url>/wp-json/georg/v1/users`):** Signed with `GeorgSigner(key_id, secret, rest_path=...)` over HTTPS (or HTTP only when `allow_insecure_http = true`):
   - `404` with `code == "rest_no_route"` → reject: `georg-bridge` is missing or older than 0.5.0 (`/georg/v1/users` was introduced in 0.5.0 alongside WordPress sign-in).
   - `401` / `403` / `503` → reject with a plain message distinguishing invalid key/`key_id`, clock drift (>300 s), HTTPS requirement, or unconfigured `GEORG_BRIDGE_KEYS`.
   - `200 OK` → parse `users` and verify **at least one WordPress user has `georg_role == "admin"`**; reject if none do.
2. **Browser sign-in endpoint readiness (`GET <site_url>/wp-admin/admin-post.php?action=georg_sign_in`, `follow_redirects=False`):**
   - `503` → reject: `GEORG_BRIDGE_GEORG_URL` is not defined in `wp-config.php` (`georg_bridge_sign_in()` returns 503 before checking login state when `GEORG_BRIDGE_GEORG_URL` is unset).
   - `302` (redirect to `wp-login.php`) → pass.
3. **Optional bridge version advisory:** A signed `GET <site_url>/wp-json/georg/v1/sermons/georg:check:probe/status` returns `version` (even on `404 georg_not_found` in `georg-bridge` 0.4.0+). If `version < 0.6.0`, display a non-blocking warning that combined sign-out (`georg_sign_out`) requires `georg-bridge` 0.6.0+.

Because `current_user()` (`src/georg/web/app.py`) invalidates non-break-glass local password sessions once `wordpress_auth.enabled` is true, the UI warns local admins before enabling that saving will sign them out and redirect them to WordPress to sign back in.

#### Guard 2: Disabling SSO requires an active local password admin

In `src/georg/db/repositories.py`, `UserRepository.sync_external()` sets `password_hash = ""` on every WordPress-linked user (including accounts previously matched by email), while `UserRepository.active_admin_count()` checks only `role == "admin"` and `disabled_at IS NULL`. Disabling SSO when no active admin has a usable password hash would lock everyone out.

- Add `UserRepository.active_local_admin_count()` counting users with `role == 'admin'`, `disabled_at IS NULL`, and `password_hash != ''`.
- **When `active_local_admin_count() >= 1`:** Allow disabling SSO (showing a confirmation noting that local password sign-in will take effect and naming at least one local admin account).
- **When `active_local_admin_count() == 0`:** Refuse bare disable and present an inline **"Set a local password for your account to disable WordPress sign-in"** form on `/admin/sign-in`. Submitting a valid password (`>= MIN_PASSWORD_LENGTH` characters) hashes it with Argon2 onto the current admin's `users` row and saves the new `enabled = false` version in a single transaction, then redirects to `/admin/sign-in` with a flash pointing to `/admin/users` to set passwords for any other accounts. (In local mode, `/login` checks only `password_hash` and `disabled_at`, so keeping `external_id` on the row does not interfere with local login and preserves account linkage if SSO is re-enabled later.)

#### Guard 3: CLI break-glass recovery

- **Existing tools:** `georg auth local-admin-link <username>` (`src/georg/cli.py`, `src/georg/web/app.py`) prints a one-time 10-minute login link (`/login/local/<token>`) that sets `SESSION_BREAK_GLASS = True`, bypassing WordPress mode and hourly role re-checks; `georg user add <username> --role admin` creates a local password admin.
- **Gap closed by this ADR:** `docs/wordpress.md` currently instructs operators to disable SSO by removing `[wordpress_auth]` from `georg.toml` and restarting Georg. Once `[wordpress_auth]` is DB-managed, editing `georg.toml` has no effect.
- **New CLI commands:**
  - `georg auth disable-wordpress`: appends a new `wordpress_auth_versions` row copying the current settings with `enabled = False`, `source = 'cli'`, `created_by = None`, updates `wordpress_auth_config.current_version_id`, and writes an `audit_log` row. If `active_local_admin_count() == 0`, it still disables SSO (the operator has shell access and may be recovering from an outage) and prints a clear stderr notice to run `georg user add <username> --role admin` or `georg auth local-admin-link <username>`. Takes effect in the running web process without restart via fingerprint reload (§4).
  - `georg auth status`: prints current enabled state, `site_url`, `key_id`, version number, `last_worked_at`, and count of local password-capable admins (never prints keys).
- Update `docs/wordpress.md` to document `georg auth disable-wordpress` alongside `georg auth local-admin-link`.

#### Guard 4: Audit logging

Every state change writes an `audit_log` entry (visible on `/activity`) with zero plaintext secrets:

- `wordpress_auth.save` — `target = site_url`, `detail = {version, enabled, site_url, key_id, allow_insecure_http, key_changed, key_source}`
- `wordpress_auth.disable` — `target = site_url`, `detail = {version, via: "ui" | "cli", local_password_set}`
- `wordpress_auth.restore` — `target = site_url`, `detail = {version, restored_from, enabled}`
- `wordpress_auth.check` — `target = site_url`, `detail = {ok, bridge_version}`

All check and error messages pass through `redact(..., secret_values(...))`.

### 4. Runtime reload, CSP, export, and UX

#### Live reload and secret resolution in `web`

- Extend `assemble_config()` (`src/georg/core/settings.py`) with an optional `wordpress_auth: WordPressAuthSnapshot | None = None` parameter so the DB snapshot replaces `config.wordpress_auth` once `seeded_at` is set.
- Extend `config_fingerprint()` (`src/georg/db/module_store.py`) with a `UNION ALL` branch for `wordpress_auth_config` (`seeded_at`, `current_version_id`).
- Call `apply_database_settings()` immediately after every UI save/disable/restore, **and** check `load_effective_config_if_changed()` in `web` on incoming requests (e.g. lightweight fingerprint check in middleware or before auth/admin routes, throttled to at most once every few seconds or per request since it is one small SQLite read) so an out-of-process `georg auth disable-wordpress` takes effect immediately without restarting the web container.
- Update all four runtime `auth.key` call sites (`refresh_wordpress_role`, `wordpress_login_callback`, `logout` in `src/georg/web/app.py`, and `wordpress_user_flags` in `src/georg/web/admin.py`) to resolve `auth.key` through `make_secret_resolver(readers)` instead of bare `resolve_secret()`.
- The worker process does not read `wordpress_auth` and needs no behavioral changes.

#### Dynamic CSP `form-action`

Today `src/georg/web/app.py` builds `content_security_headers` once inside `create_app()` — before `apply_database_settings()` even runs in `admin.register()`. Change the `security_headers` middleware to derive `Content-Security-Policy` dynamically from the current `config.wordpress_auth` (memoized by `(enabled, site_url)`): when enabled, allow `form-action 'self' <origin>` via `_csp_origin(auth.site_url)`; when disabled, emit `form-action 'self'`.

#### `georg export` / `georg import` scrubbing

Extend `_scrub_secrets()` in `src/georg/transfer.py` to scrub `wordpress_auth_versions` alongside `module_config_versions`:

- Clear `secrets_ciphertext = NULL`.
- Replace any literal (non-`env:`, non-`dbsecret:`) `key_ref` with `"dbsecret:"` (dropping/recreating triggers around the update), then `VACUUM`.
- Non-secret fields and version history travel with the `.georg` bundle. On `georg import`, if the imported DB has `wordpress_auth` enabled with `key_ref == "dbsecret:"` and `secrets_ciphertext IS NULL`, print an explicit warning instructing the operator to either run `georg auth local-admin-link` to re-enter the key in `/admin/sign-in` or run `georg auth disable-wordpress` before signing in.

#### Web UI (`/admin/sign-in`)

Follow ADR 0004's pattern of a dedicated admin route linked from `/admin/settings` (next to **Manage Inputs & Outputs**), keeping `/admin/settings` concise:

- **`/admin/settings`:** Update the **WordPress sign-in** section (`src/georg/web/settings_view.py`, `admin_settings.html`) to remove the stale `"server-only sign-in deployment switch"` copy and show a read-only summary plus a **Manage WordPress sign-in** button for admins.
- **`/admin/sign-in`:**
  1. **Status summary:** Current sign-in mode (*WordPress* vs *Georg passwords*), active `site_url`, current version number, and **Last verified sign-in** (`last_worked_at` or *Never*).
  2. **Quick-fill from WordPress output:** When one or more enabled `wordpress` outputs exist, offer **"Fill from WordPress output `<name>`"** to populate `site_url` (from `base_url`), `key_id`, and `env:NAME` reference (or optional server-side key reuse if approved — see Open Questions).
  3. **Configuration form:** Plain-language labels ("WordPress website address", "Key ID", "Bridge signing key"), write-only key input with status badge (`Saved in Georg`, `From server (env:NAME — set/missing)`, `Not set`), `allow_insecure_http` behind an **Advanced** toggle, inline htmx **Test connection** button, and **Save & enable** / **Save changes** button.
  4. **Explicit impact summary:** Clearly state before enabling or disabling:
     - **When enabled:** `/login` redirects to WordPress; `/admin/users` is hidden from the main navigation (`base.html`) and becomes read-only (roles are managed in WordPress); `/account` is hidden (`404`) because passwords and email addresses come from WordPress.
     - **When disabled:** `/login` uses Georg usernames and passwords; `/admin/users` and `/account` return to local management; accounts that only ever signed in through WordPress have no local password until an admin sets one.
  5. **Disable panel** (when enabled): Enforces Guard 2, offering inline local-password creation when `active_local_admin_count() == 0`.
  6. **History table:** Newest-first list of `wordpress_auth_versions` with version number, state (`Enabled`/`Disabled`), `site_url`, `key_id`, key source, **Created**, **Last worked**, author, source (`Imported from config`, `Edited`, `Restored from vN`, `CLI`), and one-click **Restore** (subject to Guards 1 & 2).

### 5. Implementation breakdown and test plan

Three focused, independently mergeable PRs (plus one optional bridge enhancement):

1. **PR 1 — Schema, secrets, config assembly, and export scrubbing** (`db`, `core`, `transfer`):
   - Alembic migration for `wordpress_auth_config` + `wordpress_auth_versions` + immutability triggers.
   - `WordPressAuthConfig.version_id`, domain-separated AAD in `SecretBox`, `dbsecret:wp_auth:<version_id>:key` in `secrets.py` and `make_secret_resolver()`.
   - `WordPressAuthRepository`, one-time TOML seeding, startup drift warning, `assemble_config()` and `config_fingerprint()` integration.
   - `transfer._scrub_secrets()` support for `wordpress_auth_versions` + import warning.
   - **Tests:** Immutability triggers (forbid DELETE/UPDATE, allow `last_worked_at` advance), cross-table AAD rejection, TOML import preserving `env:NAME` and encrypting literals, idempotent seeding, drift warning without leaking keys, `georg export` scrubbing + `VACUUM`.
2. **PR 2 — Live reload, dynamic CSP, DB secret resolution in auth, and CLI break-glass** (`web/app.py`, `web/admin.py`, `cli.py`, `docs/wordpress.md`):
   - Dynamic CSP `form-action` in `security_headers` middleware.
   - Fingerprint-based config refresh in `web` so CLI changes take effect without restart.
   - Switch all four `auth.key` call sites to `make_secret_resolver(readers)`.
   - Stamp `last_worked_at` on `auth.version_id` in `/login/callback`.
   - `UserRepository.active_local_admin_count()`.
   - `georg auth disable-wordpress` and `georg auth status` CLI commands; update `docs/wordpress.md`.
   - **Tests:** Dynamic CSP header updates on enable/site-change/disable without app rebuild, sign-in/sign-out/role-refresh using DB-encrypted key, `last_worked_at` stamped only on verified sign-in with exact-version pinning, CLI `disable-wordpress` picked up live by `TestClient`, warning when 0 local password admins exist.
3. **PR 3 — Live handshake verification and `/admin/sign-in` UI** (`web/wordpress_auth_admin.py`, `web/settings_view.py`, templates):
   - Two-step live verification helper (`GET /georg/v1/users` + admin-role check + `GET /wp-admin/admin-post.php?action=georg_sign_in` 302 vs 503 + optional version advisory).
   - `/admin/sign-in` routes, write-only key handling, WordPress-output quick-fill, inline htmx **Test connection**, Guard 2 disable + inline local-password flow, history + one-click restore, audit logging.
   - Update `/admin/settings` and `settings_view.py`.
   - **Tests:** Fake `httpx` transport covering every handshake failure mode (`404 rest_no_route`, `401`, `503` missing `GEORG_BRIDGE_GEORG_URL`, zero WP admins, timeout, secret redaction), Guard 2 refusal + atomic password-set/disable, restore enforcing Guards 1 & 2, `/admin/users` and `/account` visibility toggling live, admin-only RBAC and CSRF enforcement, audit log never recording plaintext keys.
4. **Optional PR 4 — `georg-bridge` 0.8.0 readiness metadata** (`wordpress/georg-bridge/`):
   - Include `version` and `georg_url` in `GET /georg/v1/users` so Georg's handshake can also catch a mismatched `GEORG_BRIDGE_GEORG_URL` before enabling.

### 6. Out of scope

- Supporting multiple simultaneous SSO providers or OIDC/SAML.
- Changing the `georg-bridge` HMAC signing protocol or assertion format.
- Central/multi-tenant identity management (Georg Media remains standalone per church).
- Moving `GEORG_SECRET_KEY` or `GEORG_SECRETS_KEY` into the UI.

## Open questions for Xan

1. **`GEORG_BRIDGE_GEORG_URL` typo detection:** Existing `georg-bridge` 0.5.0–0.7.0 lets us verify that `GEORG_BRIDGE_GEORG_URL` is *defined* (via 302 vs 503 on `admin-post.php?action=georg_sign_in`), but not that its value matches Georg's `review.base_url`. Should PR 3 ship with this zero-plugin-upgrade check and add exact URL matching in an optional `georg-bridge` 0.8.0 PR, or should we also add a browser round-trip test step before enabling?
2. **Reusing a WordPress output's DB-stored key:** When quick-filling from a configured `wordpress` output whose key is encrypted in `module_config_versions`, should `/admin/sign-in` offer a *"Reuse this output's saved key"* checkbox (copied server-side into `wordpress_auth_versions`, never sent to the browser), or always require pasting the key?
3. **Inline local-password creation on disable:** When `active_local_admin_count() == 0`, is setting a local password on the current admin inline on `/admin/sign-in` (atomically with disabling SSO) the desired UX, or should disabling SSO stay blocked until a local admin is created via CLI?
4. **Route placement:** Confirm `/admin/sign-in` (linked from `/admin/settings`, mirroring `/admin/inputs-outputs`) vs. embedding the form directly inside `/admin/settings`.

## Consequences

- Church admins can configure, test, switch, disable, and roll back WordPress SSO from the web UI without SSH/SSM access or container restarts, reducing operator support load.
- Live handshake checks, local-admin password guards, and `georg auth disable-wordpress` prevent accidental lockouts while keeping server-side recovery one command away.
- Existing `georg.toml` + `env:NAME` deployments upgrade with zero downtime; `$GEORG_SECRETS_KEY` is only required when storing a new literal key in the UI.
- `georg export` bundles remain secret-free, with clear operator guidance when importing an instance whose SSO key was DB-stored.
