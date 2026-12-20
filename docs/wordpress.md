# WordPress output and georg-bridge

Georg publishes sermons to WordPress through the `georg-bridge` plugin
(`wordpress/georg-bridge/`) and the `wordpress` output
(`src/georg/modules/outputs/wordpress.py`). The plugin's endpoints are listed in
`wordpress/georg-bridge/readme.txt`; local testing is in `docs/wordpress-testing.md`.

Every request to the plugin's `georg/v1` routes is signed with a per-installation shared
secret (HMAC-SHA256). That is the only authentication those routes accept: Application
Passwords, Basic auth and logged-in cookies are refused there. The signature does not log
anyone in to WordPress; it is checked only by the `georg/v1` permission callbacks, so the
key cannot be used against any other endpoint.

## Setup

1. Generate a key (32 random bytes, base64url) on a trusted machine:

   ```sh
   python -c "import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode())"
   ```

2. Add it to the site's `wp-config.php` (above "That's all, stop editing"), never to a
   repository:

   ```php
   define( 'GEORG_BRIDGE_KEYS', array( '2026-11' => '<the key>' ) ); // key id => key
   ```

   The key id is any label matching `[A-Za-z0-9._-]{1,64}`; a date makes rotation easy.
   If the constant is missing or a key is not valid base64url of at least 32 bytes, every
   `georg/v1` request fails with 503 "georg-bridge is not configured".

3. Give Georg the same key through its environment and reference it in the output:

   ```toml
   options = { base_url = "https://www.example.org", key_id = "2026-11", key = "env:GEORG_WP_KEY" }
   ```

   `base_url` must be `https://`. `allow_insecure_http = true` permits `http://`, and the
   plugin likewise accepts plain HTTP only with `define( 'GEORG_BRIDGE_ALLOW_HTTP', true );`;
   both are for local testing only.

## The WordPress user Georg writes as

georg-bridge 0.7.0 creates and manages a real WordPress user named **Georg**. WordPress
needs a real users row for post authors, but this account is not for people: it has no
role, no usable password, and no email address. It is found by the stable user meta
`_georg_bridge_managed_user`, not by its login name, so renaming the account does not
make a duplicate. The plugin creates it on activation and lazily if it is missing later
(for example after the plugin files were replaced while active). Every login as it is
refused, application passwords are unavailable for it, and it cannot reset its password.

The account has no capabilities of its own. Only after a `georg/v1` request's HMAC
signature has verified does the bridge grant it the write capabilities the bridge needs
(`edit_others_posts`, `upload_files`, and the sermon type's edit and publish
capabilities) for the rest of that PHP request. They do not exist in any other
request, and the account still cannot sign in. New sermons and attachments are authored
by Georg. The Users screen labels it "Georg (managed by georg-bridge)".

`GEORG_BRIDGE_USER` is optional back-compatibility. When it is defined and names an
existing user, signed requests act as that user exactly as before (it needs
`edit_others_posts` and `upload_files`, plus the sermon type's publish capability for
`status = "publish"`). Otherwise they act as the managed Georg user; a constant naming
a missing user does not break publishing.

### Moving existing content to Georg

Sites removing `GEORG_BRIDGE_USER` can leave old sermons and attachments on the old
account; nothing breaks. To attribute them to Georg instead, remove the constant, then
either use **Users → Delete** for the old account and attribute its content to Georg, or
run WP-CLI:

```sh
GEORG_ID=$(wp eval 'echo georg_bridge_find_managed_user()->ID;')
wp user delete <old-login> --reassign="$GEORG_ID" --yes
```

## Post status and full text

The `wordpress` output creates drafts unless `status = "publish"` (or `"private"`) is set.
With `full_text = true` (the default), a sermon whose post content is a non-empty
transcript also gets Church Content's "Full sermon text provided" box ticked (post meta
`_ctc_sermon_has_full_text` = `1`, georg-bridge 0.3.0 or later). With `full_text = false`,
Georg leaves that box alone.

## Rotating the key

1. Generate a new key and add it next to the old one:
   `array( '2026-11' => '<old>', '2027-05' => '<new>' )`. Both are accepted.
2. Set Georg's `GEORG_WP_KEY` to the new key and `key_id` to `2027-05`, and restart it.
3. Remove `'2026-11'` from `GEORG_BRIDGE_KEYS`. Requests signed with it now get 401.

If a key may have leaked, skip the overlap: replace it in `wp-config.php` first, then
update Georg.

## Signing protocol

Each request carries five headers:

| Header | Value |
| --- | --- |
| `X-Georg-Key-Id` | key id, `[A-Za-z0-9._-]{1,64}` |
| `X-Georg-Timestamp` | Unix time in seconds, decimal |
| `X-Georg-Nonce` | a fresh random value per request; Georg sends `secrets.token_hex(16)`, the server accepts `[A-Za-z0-9_-]{22,128}` |
| `X-Georg-Content-SHA256` | lowercase hex SHA-256 of the exact raw body (empty body: the hash of the empty string) |
| `X-Georg-Signature` | lowercase hex HMAC-SHA256 of the canonical string, keyed with the decoded key bytes |

The canonical string is these lines joined by `\n` (no trailing newline):

```
GEORG-HMAC-SHA256
<key id>
<timestamp>
<nonce>
<HTTP method, uppercase>
<REST route, e.g. /georg/v1/sermons/georg:stpaul:sermon-1:wordpress>
<canonical query>
<content sha256>
```

- The route is the path after the REST prefix (`/wp-json`), percent-decoded; the server
  uses `WP_REST_Request::get_route()`.
- The canonical query is every query parameter except `rest_route`, sorted by name and
  then value (byte order), each written `rawurlencode(name)=rawurlencode(value)` (Python:
  `quote(x, safe="")`) and joined by `&`; empty if there are none. Array parameters are
  rejected with 400.

The server checks, in order, and stops at the first failure:

1. HTTPS (`is_ssl()`), unless `GEORG_BRIDGE_ALLOW_HTTP`: else 403.
2. All headers present and well formed, key id configured: else 401 "invalid signature".
3. Timestamp within 300 seconds of the server clock, either way: else 401 "request expired".
4. The body's SHA-256 equals `X-Georg-Content-SHA256`: else 401 "invalid signature".
5. The signature equals the expected HMAC (`hash_equals`): else 401 "invalid signature".
6. The nonce has not been used with this key: it is recorded atomically
   (`INSERT IGNORE` of `_georg_nonce_<sha256(key id:nonce)>` into the options table), and
   a nonce already present gets 401 "replayed request". Records older than 600 seconds are
   purged on later successful requests; by then their timestamps are rejected anyway.
7. The actor becomes the current user: the existing user named by `GEORG_BRIDGE_USER`
   when there is one, otherwise the managed Georg user (created if missing). The managed
   user is then granted the bridge's write capabilities for this request only; a
   configured user must already have them. The operation's capabilities are checked:
   `edit_others_posts` for the sermon routes, plus `upload_files` for audio (else 403).
   The `georg_bridge_permission` filter runs after this check.

Signature errors are deliberately generic, and neither side logs headers, keys or
signatures. `wordpress/georg-bridge/tests/vectors.json` has worked examples that both
the PHP and the Python implementations are tested against.

Audio is uploaded as a raw body (`Content-Type: audio/mpeg`) with `publication_key`,
`filename` and `title` as query parameters, so all of it is signed. (PHP does not expose
a multipart body, so it could not be hashed.)

## Recording who approved an update

Georg sends optional `approver` in the JSON body of the sermon `PUT`: the display name of
the person who approved or started the publish, qualified by their unique username
(`Jane Example (jane)`) when those differ. Because it is in the raw JSON
body, the body's SHA-256 in the signed canonical string covers it; changing it invalidates
the signature. A retried job keeps the payload's original approver while signing each HTTP
attempt afresh.

georg-bridge 0.7.0 stores the latest name in `_georg_approver` and a bounded history
(newest 20) in `_georg_approver_history`. The sermon edit screen shows them in a **Georg**
box; this is more visible than protected post meta and does not depend on WordPress having
created a revision for that write. A repeated request with the same signed body and
approver does not append a duplicate history entry. The sermon response also includes
the latest `approver`.

Compatibility: old Georg releases simply omit `approver`, and the new bridge accepts and
writes the sermon as before. New Georg releases can talk to an old bridge because the old
plugin ignores the extra JSON field; the approver is then not recorded. Install bridge
0.7.0 before deploying the Georg release that sends it.

## Georg roles on the Users screen

The wp-admin Users screen combines the effective Georg role into the normal Role cell,
using WordPress's `get_role_list` filter: for example "Editor, Georg reviewer",
"Subscriber, No Georg access", or "Georg (managed by georg-bridge)" for the managed
account. This is display-only; access is still controlled by the "Georg access" profile
field and the WordPress capabilities described below.

## Retries and idempotency

Georg signs every attempt afresh, retries included, with a new timestamp and nonce, so
a retry is never mistaken for a replay. Retries cannot duplicate anything: the audio
upload and the sermon `PUT` are both keyed by the publication key, so repeating either
updates the same attachment or post. A retry after a lost response therefore leaves
exactly one sermon and one attachment.

## Edits made on the website

georg-bridge 0.4.0 keeps edits made in WordPress from being overwritten by a republish.

- After every sermon write the bridge stores `_georg_written` post meta: a sha256 per
  field (`title`, `content`, `date`, and `terms:<taxonomy>` with sorted term IDs for each
  taxonomy Georg sets) of the values as WordPress saved them, read back from the saved
  post, plus `written_at`.
- The sermon `PUT` takes optional `fields` (which of those fields, plus `audio` and
  `full_text`, to write; all when absent) and `overwrite`. If a requested field's current
  fingerprint differs from `_georg_written` and the field isn't in `overwrite`, the bridge
  writes nothing and returns 409 `georg_edited_on_site` with `fields`, `modified_gmt` and
  `modified_by` (display name of `_edit_last` if that isn't the bridge user, else of the
  latest revision's author).
- Every sermon write sets `_edit_last` to the bridge user, so WordPress's own "last
  edited by" stays meaningful.
- Sermons written before 0.4.0 have no `_georg_written`. They count as edited in every
  field (nothing says which field changed) when `_edit_last` is a user other than the
  bridge user and `post_modified_gmt` is more than 10 seconds after `georg_written_at`.
  Georg sends `georg_written_at` (RFC 3339, from `publications.published_at`, the time
  the website last accepted a write) on the `PUT` and on `/status`. Without it, a
  non-bridge `_edit_last` alone counts as an edit. Revisions can't decide this: the
  editor's save need not leave a revision (post 8228 had only an autosave).
- Signed `GET /georg/v1/sermons/<key>/status` returns `id`, `link`, `status`, `edited`
  (fields edited on the website), `written_at`, `modified_gmt`, `modified_by` and the
  bridge `version`, without changing anything.

On Georg's side, a republish sends only the fields that differ between the revision the
website last accepted (`publications.published_revision_id`) and the one being published;
the audio is uploaded only when its artifact changed. A first publish sends everything.
A 409 puts the website publication in the `conflict` state with the fields and editor
("Website edited: needs decision" on the review page); it is not retried, and the other
outputs publish as usual.

Approving a revision publishes to every output, websites included. A website that already
holds the sermon gets only the changed fields, and no request at all when none changed
(the publication then keeps its last write time). Above Approve, the review page says
what it will send, e.g. "Approving will also update on the website: Speaker". Approve
never overwrites a field edited on the website: the bridge's 409 puts the website in the
`conflict` state while phone and archive still publish. "Update website…" then shows which
fields would be sent and "Content was edited on the website (date, by name)" with "Skip
these fields" (send the rest) or "Overwrite on website" (needs a confirming tick); it is
also how a failed website update is retried.

Install georg-bridge 0.4.0 before deploying a Georg that sends `fields`: an older bridge
ignores `fields` and would write every field. Georg also sends `georg_written_at`, which
0.4.0 ignores; install 0.4.1 for the pre-0.4.0 rule above.


## WordPress sign-in

With georg-bridge 0.5.0 a church whose site runs WordPress can drop local Georg
accounts entirely and sign in through the website. It is off by default. When enabled
in Georg's configuration (`[wordpress_auth]`, see georg.example.toml) it is the only
way into the review UI: `/login` redirects to the website, there are no Georg passwords
and no "Sign in with WordPress" button.

### Setup

1. In `wp-config.php`, next to the other constants:

   ```php
   define( 'GEORG_BRIDGE_GEORG_URL', 'https://georg.example.org' );
   ```

   The browser is only ever sent back under this URL; the bridge refuses anything else.
   With georg-bridge 0.8.0, the signed `GET /georg/v1/users` readiness response also
   carries additive `version` and `georg_url` fields (`georg_url` is the normalized
   configured value, or `null` when unset). Before enabling WordPress sign-in, Georg
   compares `georg_url` with its own public address using the scheme, host, optional
   non-default port, and path (which is significant), with no trailing slash. A missing
   field means an older bridge and is accepted for backward compatibility, but an empty
   or mismatched value fails the check with both URLs; correct `GEORG_BRIDGE_GEORG_URL`
   in `wp-config.php` and test again.

2. In `georg.toml`:

   ```toml
   [wordpress_auth]
   enabled = true
   site_url = "https://www.example.org"
   key_id = "2026-11"   # a key from GEORG_BRIDGE_KEYS
   key = "env:GEORG_WP_KEY"
   ```

   Normally the same site and key as the `wordpress` output. Run the database migrations
   (`georg db upgrade`) and restart Georg. Existing local accounts can no longer sign in
   (there is no password login in this mode); when a WordPress user first signs in, their
   assertion is matched to an existing account by email, so review history and audit names
   stay linked. The Users admin page becomes read-only: it lists users, roles, and last
   logins, and roles are changed only in WordPress.

### How it works

1. `/login` stores a random `state` in the browser session and redirects (a top-level
   GET, so the `SameSite=Lax` session cookie is sent on the way back) to
   `<site>/wp-admin/admin-post.php?action=georg_sign_in&state=…&return=…&key_id=…`.
2. Not logged in to WordPress, the browser is bounced through `wp-login.php` and back.
3. The bridge builds a signed assertion: audience `georg_sign_in`, the WordPress user
   id, login, display name, email, effective Georg role, issue/expiry times (60 s),
   the `state`, the validated return URL, and a unique id, HMAC-SHA256-signed with
   the shared key, and redirects the browser back to Georg with it.
4. Georg verifies the signature, expiry, `state` against the browser session (this binds
   the login to the browser that started it, preventing login CSRF), and that the
   assertion id has not been used (one-time). It creates or updates the local user row
   linked to the WordPress user id (`users.external_id`; the row has no usable password)
   and applies the role from the assertion. Role `none` is refused with an explanatory
   page.
5. While a session is older than about an hour, Georg asks the bridge (a signed
   server-to-server call, `GET /georg/v1/users/<id>/role`) for the user's current role
   on the next request: a changed role is applied, `none` or a missing user ends the
   session. `GET /georg/v1/users` lists every user's effective role for the read-only
   Users page.
6. Sign-out ends the Georg session and, for a session that came from WordPress
   sign-in, redirects the browser to `admin-post.php?action=georg_sign_out` with a
   short-lived Georg-signed assertion whose audience is `georg_sign_out`, whose
   WordPress user id is the user whose session began the sign-in, and whose return is
   `<georg base URL>/logged-out`. The bridge verifies the signature,
   expiry, audience, user and return URL; only then does it call `wp_logout()` and
   send the browser back to Georg. `/logged-out` is reachable without a session and says the
   browser is signed out of both Georg and the website. An invalid or expired
   sign-out assertion never ends the WordPress session; the bridge shows an error
   with a plain link to `wp-login.php?action=logout`.

   Combined sign-out requires georg-bridge 0.6.0. Older bridges do not know
   `georg_sign_out`: WordPress's `admin-post.php` answers the redirect with a blank
   400, although the Georg session has still ended. Break-glass and password
   sessions keep the old behavior: Georg renders its signed-out page with an "Also
   sign out of the website" link.

### Roles and the "Georg access" profile field

WordPress user profiles carry a "Georg access" field: unset (the default), none, viewer,
reviewer or admin. Only users who can `edit_users` (website administrators) can change it.
When unset, the effective role defaults from WordPress capabilities: administrators are
Georg admins, users who can publish `ctc_sermon` posts are reviewers, everyone else has
no access. Once set it is fully independent of the WordPress role: a website
administrator may be a Georg reviewer or have no access, and a non-administrator may be
a Georg admin. The bridge refuses to save a change that would leave no user with
effective Georg admin.

Because a website administrator can always grant themselves access, their Georg role is
not a security boundary: when it is below admin, their profile and Georg's Users page
say e.g. "Reviewer (website admin, can give themselves Georg admin)".

### Break-glass access

If the website or the bridge is broken, an administrator with shell access can print a
one-time login link valid for ten minutes:

```sh
georg auth local-admin-link <username>
```

The link logs in that local admin once; it is never reachable from the web UI (only the
CLI can create one). To inspect the database-backed sign-in state without exposing the
key, run:

```sh
georg auth status
```

It prints whether WordPress sign-in is enabled, the site URL, key id, configuration
version, last verified sign-in, and how many active admins can still use a local
password.

To turn WordPress sign-in off entirely, run:

```sh
georg auth disable-wordpress
```

This appends a disabled configuration version, writes an audit-log entry, and takes
effect in the running web process without a restart. After the initial import,
`[wordpress_auth]` in `georg.toml` is ignored, so removing it there does not disable
the mode. If no active admin has a local password, the command still disables SSO for
break-glass recovery but warns on stderr to run `georg user add <username> --role admin`
or `georg auth local-admin-link <username>` before signing in. Accounts that only ever
signed in through WordPress have no password — set one with the break-glass link and
the admin Users page.

### Security notes

- The assertion is signed but not encrypted; it travels in the browser's URL once, is
  valid for 60 seconds, and is single-use. HTTPS protects it in transit on both legs.
- The `state` binds the assertion to the browser session that started the login, so an
  attacker cannot log a victim in as themselves (login CSRF) or reuse a captured
  assertion in another browser.
- The signing key is the same as for publishing; an assertion proves only what the
  bridge signed — the user and role the website vouches for.
- Anyone who can edit users in WordPress controls Georg access entirely; that is the
  point of the mode.

## Threat notes

- **Clock sync.** The Georg host and the web server must keep time with NTP; more than
  five minutes of drift makes every request fail as expired.
- **HTTPS.** The signature protects integrity and authenticity, not confidentiality, and
  a request captured in transit could be replayed to a different site using the same key.
  HTTPS is therefore required. Use a different key for every site.
- **Replay window.** A captured request is refused after five minutes (timestamp) and
  before that (nonce). Nonces are stored per site, so the same key on two sites would let a
  request be replayed across them; another reason to use one key per site.
- **Key storage.** The key can use the bridge's write capabilities on `georg/v1` and
  nothing else; with the default managed user those capabilities do not exist outside a
  verified bridge request. Keep it only in `wp-config.php` and Georg's environment or
  secret store, never in a repository, ticket or log. Georg's error messages never
  include it.
- **Large bodies.** Audio is read into memory to hash it; WordPress's maximum upload size
  (the smaller of `upload_max_filesize` and `post_max_size`) caps it, with 413 above that.

## Same-date warning on the review page

When a `wordpress` output is configured, the sermon review page asks the site's core REST
API (`/wp-json/wp/v2/ctc_sermon?after=…&before=…`, public and unsigned, so published posts
only) for sermons dated on the service date. Any post that isn't this sermon's own
publication is shown above the Publish button ("Published outside Georg for this date:
…"). Publishing is not blocked. If the site can't be reached, the page still loads
with a note that the check couldn't be done.

The same warning appears on a service page before a sermon is proposed, and the Services
list shows a "Published outside Georg" badge linking to the existing post. The list makes one
paginated request for the date range of all listed services. Lookups, including failures,
are cached in the web process for 60 s. If the lookup fails, the list shows no badges.
