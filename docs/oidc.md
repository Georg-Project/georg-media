<!-- SPDX-License-Identifier: AGPL-3.0-only -->

# OIDC sign-in

Georg Media can sign users in through an OIDC identity provider (Authorization Code + PKCE),
entirely managed from the web UI at **`/admin/sign-in`** — no `georg.toml` edits, no SSH, no
restarts. Local usernames and passwords always remain available as the fallback sign-in, and
OIDC can be enabled alongside WordPress SSO. See `docs/adr/0008-ui-managed-oidc-sign-in.md`
for the full design.

## Choosing a provider

The OIDC section of `/admin/sign-in` offers three modes:

- **Disabled** (default) — Georg usernames and passwords only.
- **Georg** — the Georg Platform preset. The issuer URL is pre-filled with
  `https://id.georg.church` and the organization ID (`org_id`) is required, so only members
  of your organization can sign in.
- **Custom OIDC URL** — any standard OIDC provider (Google Workspace, Microsoft 365/Entra ID,
  Pocket ID, Authentik, Keycloak, …). Paste the issuer URL; `org_id` is optional.

## Registering the client at the provider

Before enabling, register a client at the identity provider with exactly these URLs (both are
displayed on `/admin/sign-in` with the correct public base address for your instance):

- **Callback URL:** `<base_url>/login/oidc/callback`
- **Post-logout redirect URL:** `<base_url>/login`

For the **Georg preset**, hand both URLs to the Georg Platform operator who registers the
client (`register_oidc_client.sh` enforces exact-URL allowlisting). For a custom provider,
register a confidential client (client ID + secret) or a public PKCE client.

## Configuring in Georg

1. Enter the **issuer URL** (https, exactly as the provider publishes it — trailing slashes
   matter), the **client ID**, and optionally the **client secret**. The secret field is
   write-only: leaving it blank keeps the stored secret, ticking "clear the secret" switches
   to a public PKCE client. Saving a literal secret in Georg requires `GEORG_SECRETS_KEY` on
   the server (`georg secrets generate-key`). `env:NAME` references cannot be typed into the
   web UI — in hosted deployments they would expose server environment secrets — but a
   reference seeded from `georg.toml` keeps working: leaving the field blank preserves it,
   as long as the issuer URL is unchanged. The
   status badge shows where the secret lives (`Saved in Georg`, `From server (env:NAME — …)`,
   or `Not set — public PKCE client`).
2. Use **Test connection** to run the live verification: discovery document (exact issuer
   match, required https endpoints), PKCE S256 support, signing-key reachability, and a
   token-endpoint credential check. Each step is reported with secrets redacted.
3. Confirm that at least one account with the Georg **`admin`** role exists at the provider
   and tick the attestation checkbox, then save with **Enable OIDC sign-in** checked.
   Enabling always re-runs the live verification; a failing check saves nothing.

### Roles

The provider must emit a role claim for each user: `georg_role` for custom providers (a
per-user attribute with the exact value `admin`, `reviewer`, or `viewer`), or the Georg
organization role claim for the Georg preset. Users without a recognized role are rejected
at sign-in — roles are never defaulted upward. Role changes at the provider take effect on
the user's next sign-in; OIDC sessions last at most 12 hours.

## Disabling and lockout prevention

Disabling OIDC requires one other working sign-in path: WordPress SSO enabled, or at least
one local-password admin. If neither exists, the disable panel asks for a local password for
your account and sets it atomically in the same step. The same guard applies symmetrically
to WordPress SSO once OIDC is enabled with a verified sign-in.

Every saved version is kept in the history table with one-click **Restore** — restoring an
enabled version re-runs the live verification, and restoring a disabled version follows the
same lockout guard as disabling.

## Break-glass recovery

If the provider is misconfigured or unreachable, server-side recovery is always available:

```sh
georg auth disable-oidc        # appends a disabled version; takes effect without restart
georg auth status              # shows both sign-in methods and local admin counts
georg auth local-admin-link <username>   # one-time local sign-in link
```

## Export/import note

`georg export` bundles never contain client secrets. After importing a bundle on a fresh
host, re-enter the client secret at `/admin/sign-in` (sign in with a local or break-glass
account first) or run `georg auth disable-oidc` before users can sign in with OIDC again.
