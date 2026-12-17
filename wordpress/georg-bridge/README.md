# georg-bridge

WordPress companion plugin for Georg's `wordpress` output
(`src/georg/modules/outputs/wordpress.py`). See `readme.txt` for the endpoints and
`docs/wordpress.md` for setup, key rotation and the signing protocol.

## Install

1. Copy this directory to `wp-content/plugins/georg-bridge/` (no build step) and activate
   *Georg Bridge* under Plugins. Church Content must be active.
2. Generate a key and add it to `wp-config.php` (never to a repository). Activation
   creates the plugin-managed user Georg: no role, no password, and no sign-in.

   ```sh
   python -c "import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode())"
   ```

   ```php
   define( 'GEORG_BRIDGE_KEYS', array( '2026-11' => '<key>' ) );
   ```
3. Put the key in Georg's environment as `GEORG_WP_KEY` and configure the output, e.g.

   ```toml
   [[outputs]]
   name = "website"
   type = "wordpress"
   renditions = ["sermon"]
   transcript = true
   options = { base_url = "https://www.example.org", key_id = "2026-11", key = "env:GEORG_WP_KEY" }
   ```

   New sermons are created as drafts unless `status` is set to `private` or `publish`.

`GEORG_BRIDGE_USER` is optional. Define it as the login of an existing Editor-level user
only when Georg should keep acting as that account. After removing the constant, old
sermons and attachments can be reassigned to Georg in the WordPress Users screen or with
WP-CLI:

```sh
GEORG_ID=$(wp eval 'echo georg_bridge_find_managed_user()->ID;')
wp user delete <old-login> --reassign="$GEORG_ID" --yes
```

The Users screen's Role cell includes the effective Georg role (for example "Editor,
Georg reviewer"); the managed account is labeled "Georg (managed by georg-bridge)".

## Test

`php tests/signing-test.php` checks the signing code against `tests/vectors.json` (also
used by Georg's Python tests) and replay, expiry, tampering and rotation cases.
`docs/wordpress-testing.md` runs the plugin and Georg's output against a local Docker
WordPress with Church Content.

## Lint

`php -l georg-bridge.php` (CI runs it on every `.php` file under `wordpress/`). For
WordPress coding standards, run `phpcs --standard=WordPress` if you have WPCS installed.
