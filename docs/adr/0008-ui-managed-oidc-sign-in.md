# 0008. UI-managed OIDC sign-in (Georg Platform & custom IdPs)

**Status:** Accepted

## Context

ADR 0005 made WordPress SSO UI-managed, but many churches do not run — or do not want to depend on — a WordPress identity integration for everyday sign-in. Georg Platform `DEC-002` (standalone-first) requires every Georg product to remain fully functional self-hosted with local accounts, and `DEC-003` v2 ratifies that any Platform org (`gratis` or `paid`) may register OIDC clients for self-hosted Georg services so staff have one everyday login across hosted and self-hosted services. Churches may also already operate their own standard OIDC identity provider (Google Workspace, Microsoft 365/Entra ID, Pocket ID, Authentik, Keycloak) and want Georg Media sign-in federated to it.

Today there is no OIDC sign-in path in Georg Media at all: sign-in is either local usernames/passwords (`src/georg/web/auth.py`) or the `georg-bridge` HMAC assertion flow of ADR 0005. Adding OIDC must not weaken standalone operation, must not break WordPress SSO or local break-glass recovery, and must be 100% UI-managed — no SSH/manual `georg.toml` edits — mirroring the rigor of ADR 0005 (append-only version history, encrypted secrets, live-verification lockout guards, CLI break-glass).

This ADR proposes optional OIDC Authorization Code + PKCE sign-in, configured entirely from `/admin/sign-in`, with a simple IdP selector (`Disabled` / `Georg` preset / `Custom OIDC URL`).

## Decision

### 1. Data model and secrets

Mirror ADR 0005's dedicated singleton table pair (same rationale: OIDC sign-in is a singleton web-layer authentication setting with distinct lockout-prevention rules, not a pipeline module). Add two dedicated SQLite tables via Alembic migration:

- **`oidc_auth_config`** — singleton row (`CheckConstraint("id = 1", name="single_row")`):
  - `id` (PK, `= 1`)
  - `current_version_id` (nullable FK → `oidc_auth_versions.id`, `use_alter=True`)
  - `seeded_at` (`datetime | None` — one-time TOML import guard)
  - `updated_at` (`datetime`)

- **`oidc_auth_versions`** — append-only, immutable snapshots:
  - `id` (PK)
  - `number` (`int`, 1-based, `UNIQUE`, `CheckConstraint("number >= 1")`)
  - `enabled` (`bool`, default `false`)
  - `provider` (`'georg'` | `'custom'` — meaningless when `enabled = false`)
  - `issuer_url` (`str | None` — the exact `iss` string; no trailing-slash drift)
  - `client_id` (`str | None`)
  - `client_secret_ref` (`str | None` — `"env:NAME"`, `"dbsecret:"` placeholder when DB-stored, or `None` for public clients)
  - `org_id` (`str | None` — pinned org UUID; mandatory for `provider = 'georg'`, optional for custom IdPs that emit `org_id`)
  - `secrets_ciphertext` (`LargeBinary | None` — encrypted JSON `{"client_secret": "<plaintext>"}` when DB-stored)
  - `source` (`'toml_import'` | `'ui'` | `'restore'` | `'cli'`)
  - `restored_from_version_id` (nullable FK → `oidc_auth_versions.id`)
  - `created_at` (`datetime`)
  - `created_by` (nullable FK → `users.id` — `NULL` for `toml_import` and `cli`)
  - `last_worked_at` (`datetime | None`)

Immutability follows ADR 0005 exactly: SQLite triggers forbid `DELETE` and `UPDATE` on every column except advancing `last_worked_at` (and `georg export` clearing `secrets_ciphertext`). Restoring an older version inserts a new row with `source = 'restore'`, `restored_from_version_id` set, and ciphertext re-encrypted under the new version's AAD, subject to the same lockout guards as saving (§4).

#### Secrets encryption and runtime tokens

- **Encryption:** reuse `SecretBox` (`src/georg/core/secrets.py`) with a new domain-separated AAD `f"georg:oidc_auth:v{version_number}".encode()` and `encrypt_oidc_auth()` / `decrypt_oidc_auth()` methods, so ciphertexts cannot be transplanted across secret domains or versions.
- **Opaque runtime token:** `dbsecret:oidc_auth:<version_id>:client_secret`, with a new `OIDC_AUTH_DB_SECRET_PREFIX`. Extend `parse_db_secret_ref()` and `make_secret_resolver()` to resolve it. Because the token starts with `DB_SECRET_PREFIX` (`"dbsecret:"`), `settings_view.mask()` and `secret_values()` automatically mask and redact it everywhere; plaintext never appears in `GeorgConfig.model_dump()`, templates, `audit_log`, or check output.
- **Public clients:** when no `client_secret` is configured, the client is a pure PKCE public client (`DEC-003` v2 permits both types); token exchange sends no `client_secret`. The UI defaults to confidential (secret-bearing) for Georg Media because it is a server-rendered app that can hold a secret.
- **When `$GEORG_SECRETS_KEY` is unset:** `env:NAME` references continue working; saving a literal secret in the UI is rejected with a plain message explaining that `GEORG_SECRETS_KEY` must be configured (same as ADR 0005).

#### Stamping `last_worked_at`

Stamped only on real verified OIDC sign-ins: in the `/login/oidc/callback` handler, inside the same transaction that upserts the user, stamp `last_worked_at` on the exact `version_id` that was active when the sign-in flow *started* (pinned in the state cookie, §2), so a concurrent admin edit cannot mis-stamp a newer version. Discovery/connection checks never stamp it — they prove endpoint reachability, not the full browser round-trip.

### 2. OIDC protocol and security contract

#### Flow

- **Authorization Code + PKCE (S256)** only. No implicit, hybrid, or password flows. Georg Media generates a fresh `code_verifier` (≥ 43 chars, RFC 7636) per attempt and sends `code_challenge = BASE64URL(SHA256(verifier))` with `code_challenge_method=S256`.
- **State and nonce:** fresh random `state` and `nonce` (≥ 128 bits each) per attempt, stored — together with the `code_verifier`, the initiating `version_id`, and the post-login `next` path (validated through `safe_next`) — in a dedicated signed, `HttpOnly`, `Secure`, `SameSite=Lax` cookie (`georg_oidc_state`), separate from the session cookie. `SameSite=Lax` is required because the IdP redirects back with a top-level GET.
- **State TTL 10 minutes.** Self-hosted EC2 instances can idle-stop (idle watchdog); a user may begin sign-in, the instance may be mid-cold-start when the IdP redirects back, and the user may also simply take minutes at the IdP (password reset, MFA enrollment). 10 minutes is cold-start-tolerant while bounding the attack window; expired state fails closed with a plain "sign-in attempt expired, try again" error.
- **Callback validation:** exact constant-time `state` match, `nonce` equality inside the ID token, then one-time consumption — the state cookie is cleared on success *and* on failure. Replayed callbacks fail closed.
- **`scope` = `openid profile email`**, nothing else. Georg Media never calls Google/Microsoft/etc. APIs with these tokens.
- **Access tokens and refresh tokens are never persisted.** Identity comes from the ID token (or `/userinfo` when the IdP omits claims); the Georg session cookie is the only artifact kept. Refresh tokens are never requested (`offline_access` is not in scope).

#### Token validation

- **Offline JWT signature and claims validation against a cached JWKS**, mirroring Georg Platform ADR-0002 §4. Library choice: **`PyJWT` with the existing `cryptography` dependency** (`PyJWK` key handling behind Georg's small explicit JWKS TTL cache). Rationale: `cryptography` is already a runtime dependency (used by `SecretBox`), `PyJWT` is small, mature, permissively licensed (MIT — AGPL-3.0-compatible), and its JWK primitives provide exactly the key handling needed behind the explicit cache and single-rotation-refresh policy. `authlib` was considered and rejected for V1: it is a much larger framework (full OAuth client/server/provider stack) where Georg Media needs only JWKS-backed ID-token verification; the token-exchange HTTP calls are two simple `httpx` requests (already a dependency).
- Verification requirements: RS256/ES256 only (reject `none` and HS* algorithms), `kid` present in the header, exact `iss` equality with the configured `issuer_url` (character-for-character — mis-slashed issuers are the most common OIDC deployment failure), `aud` equality with `client_id`, `exp`/`iat`/`nbf` enforced with ≤ 60 s clock-skew leeway (self-hosted clocks drift).
- **JWKS cache:** fetched from the discovered `jwks_uri`, cached in-process with a 15-minute TTL, with a single forced refresh on unknown `kid` (key rotation) before failing. Never fetch JWKS per-token without cache.

#### Identity and org pinning

- **Immutable `sub`** (the IdP's stable subject identifier, UUID or opaque string) is the actor identity. It is stored on the Georg `users` row (`external_id`, namespaced by issuer so the same `sub` from a different IdP cannot collide — reuse the existing `external_id` linkage pattern from WordPress SSO, keyed as `oidc:<issuer_url>:<sub>`).
- **`name` and `email` claims** are used for display attribution (`display_name`, matching `CurrentUser.actor_name`) and notifications only — never for identity matching across issuers. Email-based first-sign-in account linking requires the standard boolean `email_verified` claim to be `true`; an absent or false claim creates/uses the OIDC-linked account without taking over a local account.
- **Single-`org_id` pinning:** when `org_id` is configured (mandatory for the `Georg` preset and for Georg-hosted Media instances), every sign-in must present a token whose `org_id` claim (flat or namespaced `https://georg.church/claims/org_id`, both emitted per DEC-003) exactly equals the configured value. A cryptographically valid token from any other org is rejected with a plain "this account belongs to a different organization" error. When `org_id` is unset (custom IdP without org claims), this check is skipped — that is the church's own IdP and per-user access is the IdP's concern.
- **Fail-closed role mapping:** the Georg Media role comes from the token's role claim (`org_role` / `https://georg.church/claims/org_role` for the Georg preset; custom IdPs use the documented fixed `georg_role` user attribute). V1 accepts only the exact values `admin`, `reviewer`, and `viewer`; aliases and configurable claim names are out of scope.
  - A user whose token carries **no recognized role is rejected at sign-in** — never defaulted upward, never silently granted `viewer` unless the IdP explicitly says so. Rejection message tells the user to ask their IdP administrator to assign a Georg role.
  - Role changes at the IdP take effect on next sign-in; existing sessions keep their role for the bounded session TTL (below), matching the hourly role re-check philosophy of WordPress SSO without requiring a per-request IdP round-trip.
- **At-least-one-admin safety:** sign-in rejection is per-user, but Guard 1 (§4) requires proof that at least one `admin`-roled account can sign in before OIDC can be enabled.

#### Session, logout, and CSP

- **Bounded session TTL:** OIDC-established sessions expire after **12 hours** (recorded in the session at login), after which the user signs in again. Local-password and break-glass sessions keep their existing semantics.
- **RP-Initiated Logout:** when the IdP discovery document advertises `end_session_endpoint`, Georg sign-out redirects the browser there with `post_logout_redirect_uri` = Georg's `/login` and `client_id`; `id_token_hint` is omitted in V1 because ID tokens are never persisted after validation, ending the IdP session too (users expect "sign out" to mean something on shared machines). When the endpoint is absent, Georg sign-out is local-only and the UI says so on the sign-in management page.
- **Dynamic CSP `form-action` and redirects:** extend ADR 0005's dynamic-CSP middleware (memoized by the active auth configuration) so that when OIDC is enabled, `form-action` includes the IdP's authorization/logout **origin** derived from the cached discovery document, in addition to the WordPress origin when WordPress SSO is also enabled. When both are disabled, `form-action 'self'`.
- **Exact redirect URI allowlisting:** the callback path is fixed at `/login/oidc/callback` and the post-logout path at `/login`; the UI displays both exact URLs for the operator to register at the IdP (the Georg `register_oidc_client.sh` tooling already enforces exact-URI allowlisting per `DEC-003` v2).

#### Discovery

- **Standard `.well-known/openid-configuration` discovery** for `Custom OIDC URL`: the operator pastes an issuer URL; Georg fetches `<issuer>/.well-known/openid-configuration` server-side and verifies the returned `issuer` matches character-for-character.
- **`Georg` preset:** pre-fills the Georg Platform issuer URL pattern (`https://id.georg.church` — the concrete hosted issuer is the `GEORG_PLATFORM_OIDC_ISSUER` constant with a UI-overridable default) and validates that discovery succeeds, `org_id` is configured, and the token endpoint requires PKCE S256. The preset is standalone-optional: a church can use any custom IdP or no OIDC at all; nothing in Georg Media requires the Georg Platform to function.

### 3. Coexistence and precedence with WordPress SSO and local passwords

Georg Media has exactly one active configuration per sign-in *method*, and methods compose:

- **Local passwords** are the permanent foundation (`DEC-002` standalone-first): they are never removed, and break-glass (`georg auth local-admin-link`) always works regardless of SSO state.
- **OIDC and WordPress SSO may both be enabled simultaneously.** Rationale: they serve different populations (e.g. staff in Google Workspace plus a legacy WordPress-linked volunteer base), and forbidding coexistence creates a migration cliff. When either or both are enabled:
  - `/login` presents the enabled federated options as clearly labeled buttons ("Sign in with Georg" for the Georg preset or "Sign in with SSO" for a custom IdP, and "Sign in with WordPress" for WordPress) above a collapsed local username/password form. When both SSO methods are disabled, `/login` is the plain local form as today.
  - `/admin/users` and `/account` rules follow the *union*: hidden/read-only only when an SSO method is enabled that manages those users (unchanged from ADR 0005 for WordPress; OIDC-linked accounts likewise have no local password unless one is set).
  - The hourly/adaptive WordPress role re-check (ADR 0005) applies only to WordPress-authenticated sessions; OIDC sessions rely on the 12-hour TTL.
- **No implicit precedence or silent fallback:** a user is whoever the method they used says they are; account linkage is by the existing email-matching rules of `UserRepository.sync_external()` on first sign-in, exactly as with WordPress SSO.
- **Mutual lockout guard:** Guard 2 (§4) is generalized — disabling *either* SSO method requires that at least one other working sign-in path exists (an active local-password admin, or the other SSO method enabled and verified).

### 4. Lockout prevention and recovery

#### Guard 1: Live verification before enabling or changing an enabled config

Saving a version with `enabled = true` (via **Save** or **Restore**) requires passing server-side verification against the candidate config (merging the kept secret from the current version when the write-only field is blank):

1. **Discovery check:** `GET <issuer>/.well-known/openid-configuration` returns 200 within 5 s, the `issuer` field matches the configured `issuer_url` character-for-character, and the document advertises `authorization_endpoint`, `token_endpoint`, `jwks_uri`, and `code` in `grant_types_supported` (or absent — `code` is mandatory by spec). If `end_session_endpoint` is absent, a non-blocking note records that logout will be local-only.
2. **S256 check:** if `code_challenge_methods_supported` is present it must include `S256`; if absent, proceed (most IdPs support it without advertising) but record an advisory.
3. **JWKS reachability:** `GET <jwks_uri>` returns at least one RS256/ES256 key.
4. **Client credential smoke check:** a token-endpoint probe with a deliberately-invalid authorization code must return `invalid_grant` (proving the `client_id`/`client_secret` and redirect URI are registered) rather than `invalid_client` (bad credentials — reject) or `unauthorized_client` (client not authorized for the code flow — reject). The distinction is exact because these IdP error codes are standardized.
5. **Admin-presence attestation:** the saving admin must confirm — and the UI requires ticking — that at least one Georg-`admin`-roled account exists at the IdP, informed by the org's IdP directory. For the Georg preset with `org_id` set, when a Platform directory API token is available this becomes a real check against `GET /v1/orgs/{org_id}/members` (optional integration; otherwise attestation-only). This is necessarily weaker than ADR 0005's live admin enumeration because OIDC itself exposes no directory; the escape hatch is that Guard 1 step 4 plus the break-glass CLI (Guard 3) bound the risk.

Because OIDC composes with local sign-in rather than replacing it (see §3 — local login remains reachable), the blast radius of a misconfigured OIDC setup is far smaller than in ADR 0005; nevertheless the UI warns before enabling and names what will change.

#### Guard 2: Disabling requires another working sign-in path

- When disabling OIDC: if WordPress SSO is enabled **or** `active_local_admin_count() >= 1` (the ADR 0005 repository method), allow with a confirmation naming the remaining sign-in path.
- Otherwise, refuse bare disable and present the same inline **"Set a local password for your account"** flow as ADR 0005, hashing the password and saving the `enabled = false` version atomically in one transaction.
- Symmetrically, once OIDC exists, disabling WordPress SSO counts an enabled-and-verified OIDC configuration as a valid remaining path alongside a local-password admin. (This relaxes ADR 0005's Guard 2 condition; implementation note for the ADR 0005 PR series.)

#### Guard 3: CLI break-glass recovery

- `georg auth disable-oidc`: appends a new `oidc_auth_versions` row copying current settings with `enabled = False`, `source = 'cli'`, updates `current_version_id`, writes an `audit_log` row, and prints the local-recovery notice when no other sign-in path exists. Takes effect without restart via fingerprint reload (§5).
- `georg auth status`: extended to print both sign-in methods — enabled state, issuer/site URL, version number, `last_worked_at`, and count of local password-capable admins (never prints secrets).
- Existing `georg auth local-admin-link <username>` and `georg user add --role admin` are unchanged and always work.

#### Guard 4: Audit logging

Every state change writes an `audit_log` entry with zero plaintext secrets: `oidc_auth.save`, `oidc_auth.disable` (`via: ui|cli`), `oidc_auth.restore`, `oidc_auth.check` (`detail` includes `ok`, issuer, discovered endpoints summary, never tokens or secrets). Sign-in events log `auth.oidc_sign_in` with the immutable `sub` and version id. All messages pass through `redact(..., secret_values(...))`.

### 5. Runtime reload, CSP, export, and UX

#### Live reload and config assembly

- Extend `assemble_config()` with an `oidc_auth` snapshot parameter; extend `config_fingerprint()` with a `UNION ALL` branch for `oidc_auth_config`; rely on the same fingerprint-based live reload ADR 0005 establishes so UI and CLI changes take effect in the running web process without restart.
- One-time TOML import mirrors ADR 0005 §2: `[oidc_auth]` in `georg.toml` (if ever used in early deployments) seeds version 1 with `env:NAME` preserved verbatim; afterwards the database is the sole source of truth, with a startup drift warning that never logs secrets. Absent any TOML config, the seeded state is `Disabled`.
- The worker process does not read OIDC settings.

#### `georg export` / `georg import` scrubbing

Extend `_scrub_secrets()` (`src/georg/transfer.py`) to cover `oidc_auth_versions` exactly as ADR 0005 does for WordPress: clear `secrets_ciphertext`, replace literal refs with the `"dbsecret:"` placeholder, `VACUUM`, and on import print an explicit warning that OIDC sign-in needs the client secret re-entered via `/admin/sign-in` (reached through a break-glass or local account) or `georg auth disable-oidc` before users can sign in.

#### Web UI (`/admin/sign-in`)

ADR 0005's `/admin/sign-in` page gains an **OIDC sign-in** section beside the WordPress section (or the page becomes the unified "Sign-in methods" admin surface — see Open Questions), 100% UI-managed:

1. **IdP selector** — three radio states: `Disabled` (default), `Georg` (preset), `Custom OIDC URL`. Selecting `Georg` pre-fills the Georg Platform issuer and displays the exact redirect URIs to hand to the Georg operator who runs `register_oidc_client.sh`; selecting `Custom OIDC URL` reveals the issuer URL field.
2. **Configuration form:** issuer URL, client ID, write-only client secret input with status badge (`Saved in Georg`, `From server (env:NAME — set/missing)`, `Not set — public PKCE client`), pinned `org_id` (pre-filled/mandatory for the Georg preset, optional otherwise), and a plain-language display of the exact callback and logout URLs to register at the IdP.
3. **Inline htmx Test connection** running Guard 1's checks live and rendering each step's pass/fail with redacted detail.
4. **Explicit impact summary** before enable/disable: what `/login` will look like, which sessions end, what happens to local passwords.
5. **History table** mirroring ADR 0005: newest-first versions with state, issuer, client ID, created/last-worked/author/source, and one-click **Restore** subject to Guards 1 & 2.

### 6. Implementation breakdown and test plan

Three small, independently deployable PRs:

1. **PR 1 — Schema, repository, encrypted secrets, config assembly, export scrubbing** (`db`, `core`, `transfer`):
   - Alembic migration for `oidc_auth_config` + `oidc_auth_versions` + immutability triggers.
   - `encrypt_oidc_auth()`/`decrypt_oidc_auth()` with domain-separated AAD, `dbsecret:oidc_auth:<version_id>:client_secret` in `secrets.py` and `make_secret_resolver()`.
   - `OidcAuthRepository`, one-time TOML seeding, drift warning, `assemble_config()` / `config_fingerprint()` integration.
   - `transfer._scrub_secrets()` support + import warning.
   - **Tests:** trigger immutability, cross-domain AAD rejection, TOML import preserving `env:` refs, idempotent seeding, export scrubbing, redaction of the opaque token everywhere ADR 0005 redacts the WordPress one.
2. **PR 2 — OIDC flow, JWKS validation, enforcement, logout, CSP, CLI break-glass** (`web`, `cli`):
   - `uv add pyjwt` (MIT — AGPL-compatible; justified in the PR as the minimal JWKS/JWT verifier over the existing `cryptography` dependency).
   - `/login/oidc` initiate + `/login/oidc/callback` handlers: PKCE S256 generation, state/nonce cookie with 10-minute TTL, constant-time state validation, one-time consumption, offline ID-token verification against cached JWKS (15-minute TTL, single forced refresh on unknown `kid`), `org_id` pinning, fail-closed role mapping, user upsert via `sync_external()`, exact-version `last_worked_at` stamping.
   - 12-hour session TTL for OIDC sessions; RP-Initiated Logout when `end_session_endpoint` exists; dynamic CSP `form-action` including the IdP origin.
   - `georg auth disable-oidc` and extended `georg auth status`; docs updates.
   - **Tests:** fake IdP (in-process AS endpoints + rotating RSA/EC keys) covering: happy path, state mismatch/expiry/replay, nonce mismatch, wrong `iss`/`aud`/`kid`, expired token with leeway boundary, valid token from wrong org rejected, missing/unrecognized role rejected (never defaulted upward), JWKS cache + rotation refresh, RP-Initiated Logout redirect construction, CSP updates live, CLI disable picked up without restart, no token/secret material in audit log or session.
3. **PR 3 — `/admin/sign-in` UI, discovery checks, history/restore, docs** (`web` templates/routes):
   - The `Disabled` / `Georg` preset / `Custom OIDC URL` selector, configuration form, inline live discovery/connection check (Guard 1 steps with redacted failures), Guard 2 disable + inline password flow, version history with one-click restore, impact summaries, `/admin/settings` linking copy.
   - **Tests:** every Guard 1 failure mode via fake transports (`invalid_client` vs `invalid_grant`, discovery/issuer mismatch, missing endpoints, timeout, redaction), Guard 2 refusal + atomic password-set/disable, restore enforcing both guards, selector switching preserving stored-but-disabled config, admin-only RBAC and CSRF enforcement.

### 7. Out of scope

- SAML, LDAP, or multiple simultaneous OIDC providers.
- SCIM/directory sync or group-based provisioning; roles come from per-user claims.
- Self-service OIDC client registration at the Georg Platform (operator-run in V1 per `DEC-003` v2).
- IdP-initiated logout (back-channel) and session revocation webhooks.
- Migrating WordPress SSO users to OIDC; both methods coexist indefinitely.
- Changing `GEORG_SECRET_KEY` / `GEORG_SECRETS_KEY` management.

## Resolved decisions

1. **Georg preset issuer configuration:** the Georg preset default is the compile-time constant `https://id.georg.church` (`GEORG_PLATFORM_OIDC_ISSUER`). It remains entirely optional and operator-overridable; a standalone deployment that disables OIDC has no runtime coupling to Georg Platform (`DEC-002`).
2. **Custom-IdP role claim:** V1 uses the fixed `georg_role` claim (with Georg's standard role claim accepted for the Georg preset). Only the exact values `admin`, `reviewer`, and `viewer` are accepted; missing or unrecognized roles fail closed.
3. **Unified sign-in admin page:** deferred to PR 3's UI design; PR 2 implements only the protocol/runtime and CLI surfaces.
4. **WordPress+OIDC simultaneous enable:** confirmed. Both methods may be enabled at once, and local passwords remain the permanent break-glass/fallback foundation.
5. **Session TTL:** fixed at 12 hours for V1, with no per-instance configurability.

## Consequences

- Churches can federate Georg Media sign-in to the Georg Platform or any standard OIDC IdP entirely from the web UI, with no SSH/SSM access, `georg.toml` edits, or restarts — while a church that wants neither keeps the exact standalone local-password experience (`DEC-002`).
- PKCE S256, exact issuer/audience/org pinning, fail-closed role mapping, offline JWKS validation, and never-persisted access/refresh tokens keep the security posture aligned with Georg Platform ADR-0002's contract enforcement duties for self-hosted consumers (`DEC-003` v2).
- WordPress SSO (ADR 0005) and local break-glass recovery are preserved and composed under explicit coexistence rules; the generalized Guard 2 means no UI path can strand an instance without a working admin sign-in, and `georg auth disable-oidc` keeps server-side recovery one command away.
- `georg export` bundles remain secret-free, with clear import-time guidance when the client secret was DB-stored.
- The single new runtime dependency (`PyJWT`, MIT) is minimal and builds on the already-present `cryptography` package.
