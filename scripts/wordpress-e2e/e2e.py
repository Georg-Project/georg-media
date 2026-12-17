# SPDX-License-Identifier: AGPL-3.0-only
"""End-to-end check of georg-bridge and the `wordpress` output against the docker site.

Run `scripts/wordpress-e2e/setup.sh` first, then `uv run python scripts/wordpress-e2e/e2e.py`.
Exits non-zero if any check fails. See docs/wordpress-testing.md.
"""

import hashlib
import html
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx

from georg.core.config import OutputConfig
from georg.core.errors import ModuleError, PublicationConflictError
from georg.core.types import ArtifactRef, ExternalRef, PublicationRequest, SermonMetadata
from georg.modules.outputs.wordpress import WordPressOutput
from georg.modules.outputs.wordpress_signing import decode_secret, sign

HERE = Path(__file__).resolve().parent
RUN = str(int(time.time()))
SAFE_NAME = re.compile(r"sermons/[A-Za-z0-9._-]+\.mp3")
failures: list[str] = []


def check(ok: bool, what: str, detail: object = "") -> None:
    print(("PASS " if ok else "FAIL ") + what + (f": {detail}" if detail != "" and not ok else ""))
    if not ok:
        failures.append(what)


def env() -> dict[str, str]:
    values = dict(os.environ)
    for line in (HERE / ".env.e2e").read_text().splitlines():
        name, _, value = line.partition("=")
        values.setdefault(name, value)
    return values


ENV = env()
BASE = ENV["GEORG_WP_URL"]
API = f"{BASE}/wp-json/georg/v1"
KEY_ID = ENV["GEORG_WP_KEY_ID"]
KEY_TEXT = ENV["GEORG_WP_KEY"]
SECRET = decode_secret(KEY_TEXT)
KEY2_TEXT = ENV["GEORG_WP_KEY2"]


def compose(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["docker", "compose", "--progress", "quiet", *args],
        cwd=HERE,
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def php(code: str) -> Any:
    """Evaluate PHP in WordPress (via wp-cli) and decode what it echoes as JSON."""
    return json.loads(compose("run", "--rm", "-T", "cli", "wp", "eval", code))


def wp_config(name: str, raw_php: str) -> None:
    compose("run", "--rm", "-T", "cli", "wp", "config", "set", name, raw_php, "--raw",
            "--type=constant")  # fmt: skip


def wp_keys(**keys: str) -> None:
    entries = ", ".join(f"'{key_id.replace('_', '-')}' => '{v}'" for key_id, v in keys.items())
    wp_config("GEORG_BRIDGE_KEYS", f"array( {entries} )")


def delete_wp_config(name: str) -> None:
    subprocess.run(
        [
            "docker",
            "compose",
            "--progress",
            "quiet",
            "run",
            "--rm",
            "-T",
            "cli",
            "wp",
            "config",
            "delete",
            name,
            "--type=constant",
        ],
        cwd=HERE,
        capture_output=True,
        text=True,
        check=False,
    )


def restore_config() -> None:
    wp_keys(e2e_1=KEY_TEXT)
    delete_wp_config("GEORG_BRIDGE_USER")
    wp_config("GEORG_BRIDGE_ALLOW_HTTP", "true")


def signed_headers(
    method: str,
    route: str,
    query: dict[str, str],
    body: bytes,
    *,
    key_id: str = KEY_ID,
    secret: bytes = SECRET,
    now: int | None = None,
) -> dict[str, str]:
    return sign(
        method,
        route,
        query,
        hashlib.sha256(body).hexdigest(),
        key_id,
        secret,
        now=int(time.time()) if now is None else now,
        nonce=secrets.token_hex(16),
    )


def send(
    method: str,
    route: str,
    headers: dict[str, str],
    *,
    query: dict[str, str] | None = None,
    body: bytes = b"",
    **kwargs: Any,
) -> httpx.Response:
    return httpx.request(
        method,
        f"{BASE}/wp-json{route}",
        params=query or {},
        content=body,
        headers=headers,
        timeout=120,
        **kwargs,
    )


def bridge(
    method: str,
    route: str,
    *,
    query: dict[str, str] | None = None,
    body: bytes = b"",
    content_type: str | None = None,
    **sign_kwargs: Any,
) -> httpx.Response:
    headers = signed_headers(method, route, query or {}, body, **sign_kwargs)
    if content_type:
        headers["Content-Type"] = content_type
    return send(method, route, headers, query=query, body=body)


def code(r: httpx.Response) -> tuple[int, str]:
    try:
        return r.status_code, str(r.json().get("code", ""))
    except ValueError:
        return r.status_code, r.text[:200]


class LoseFirstResponse(httpx.BaseTransport):
    """Delivers each request, but drops the response the first time each route is called."""

    def __init__(self) -> None:
        self.inner = httpx.HTTPTransport()
        self.seen: set[tuple[str, str]] = set()
        self.nonces: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.nonces.append(request.headers["x-georg-nonce"])
        response = self.inner.handle_request(request)
        route = (request.method, request.url.path)
        if route in self.seen:
            return response
        self.seen.add(route)
        response.read()
        response.close()
        raise httpx.ReadTimeout("simulated lost response", request=request)


def debug_log() -> str:
    return compose("exec", "-T", "wordpress", "sh", "-c", "cat wp-content/debug.log 2>/dev/null")


def clear_debug_log() -> None:
    compose("exec", "-T", "wordpress", "sh", "-c", ": > wp-content/debug.log")


def mp3(path: Path, seconds: float, freq: int = 440, bitrate: str = "64k") -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={seconds}",
            "-ac",
            "1",
            "-b:a",
            bitrate,
            str(path),
        ],
        check=True,
    )
    return path


def artifact(path: Path, seconds: float) -> ArtifactRef:
    data = path.read_bytes()
    return ArtifactRef(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        mime="audio/mpeg",
        duration_ms=int(seconds * 1000),
    )


def output(
    status: str = "draft", *, attempts: int = 1, http_client: httpx.Client | None = None
) -> WordPressOutput:
    os.environ["GEORG_WP_KEY"] = KEY_TEXT
    return WordPressOutput(
        OutputConfig(
            name="website",
            type="wordpress",
            renditions=("sermon",),
            transcript=True,
            options={
                "base_url": BASE,
                "key_id": KEY_ID,
                "key": "env:GEORG_WP_KEY",
                "allow_insecure_http": True,
                "status": status,
                "timezone": "America/Chicago",
                "service_time": "10:30",
                "content_prefix": "[Machine transcription]",
                "attempts": attempts,
            },
        ),
        http_client=http_client,
        sleep=lambda _: None,
    )


def request(
    key: str, audio: ArtifactRef, title: str, transcript: str, *, approver: str | None = None
) -> PublicationRequest:
    return PublicationRequest(
        publication_key=key,
        service_date=date(2026, 11, 1),
        metadata=SermonMetadata(
            title=title,
            preacher="Rev. Jane O'Neil & Guest",
            scripture=("Matthew 5:1-12",),
            occasion="All Saints' Day",
            service_date=date(2026, 11, 1),
        ),
        transcript_markdown=transcript,
        files={"sermon": audio},
        approver=approver,
    )


def sermon_state(post_id: int) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        php(f"""
        $p = get_post({post_id});
        $audio = get_post_meta($p->ID, '_ctc_sermon_audio', true);
        $att = attachment_url_to_postid($audio);
        $terms = array();
        foreach (array('ctc_sermon_speaker','ctc_sermon_book','ctc_sermon_series') as $t)
            $terms[$t] = wp_get_object_terms($p->ID, $t, array('fields' => 'names'));
        $a = get_post($att);
        echo wp_json_encode(array(
            'type' => $p->post_type, 'status' => $p->post_status, 'title' => $p->post_title,
            'content' => $p->post_content, 'date' => $p->post_date, 'date_gmt' => $p->post_date_gmt,
            'key' => get_post_meta($p->ID, '_georg_publication_key', true), 'terms' => $terms,
            'full_text' => get_post_meta($p->ID, '_ctc_sermon_has_full_text', true),
            'author' => (int) $p->post_author,
            'edit_last' => (int) get_post_meta($p->ID, '_edit_last', true),
            'approver' => get_post_meta($p->ID, '_georg_approver', true),
            'approver_history' => get_post_meta($p->ID, '_georg_approver_history', true),
            'audio' => $audio, 'att' => $att,
            'att_type' => $a ? $a->post_type : null, 'att_mime' => $a ? $a->post_mime_type : null,
            'att_parent' => $a ? $a->post_parent : null, 'att_guid' => $a ? $a->guid : null,
            'att_status' => $a ? $a->post_status : null, 'att_title' => $a ? $a->post_title : null,
            'att_author' => $a ? (int) $a->post_author : null,
            'att_key' => get_post_meta($att, '_georg_publication_key', true),
            'att_file' => get_post_meta($att, '_wp_attached_file', true),
            'att_path' => get_attached_file($att),
            'att_exists' => file_exists(get_attached_file($att)),
            'att_meta' => wp_get_attachment_metadata($att),
            'upload_url' => wp_upload_dir()['baseurl'],
            'upload_dir' => wp_upload_dir()['basedir'],
        ));
    """),
    )


def count_with_key(key: str) -> dict[str, int]:
    return cast(
        dict[str, int],
        php(f"""
        $q = function ($type) {{ return count(get_posts(array('post_type' => $type,
            'post_status' => 'any', 'posts_per_page' => -1, 'fields' => 'ids',
            'meta_key' => '_georg_publication_key', 'meta_value' => {json.dumps(key)}))); }};
        echo wp_json_encode(array('sermons' => $q('ctc_sermon'),
            'attachments' => $q('attachment')));
    """),
    )


def managed_user() -> dict[str, Any]:
    return cast(
        dict[str, Any],
        php("""
        $u = georg_bridge_find_managed_user();
        echo wp_json_encode(array(
            'id' => $u ? (int) $u->ID : 0,
            'login' => $u ? $u->user_login : null,
            'display' => $u ? $u->display_name : null,
            'email' => $u ? $u->user_email : null,
            'roles' => $u ? array_values($u->roles) : null,
            'empty_pass' => $u ? '' === $u->user_pass : null,
            'can_edit' => $u ? user_can($u, 'edit_others_posts') : null,
            'app_passwords' => $u ? wp_is_application_passwords_available_for_user($u) : null,
            'password_reset' => $u ? apply_filters('allow_password_reset', true, $u->ID) : null,
        ));
        """),
    )


def check_sermon(
    state: dict[str, Any], *, key: str, title: str, words: str, seconds: int, status: str = "draft"
) -> None:
    check(state["type"] == "ctc_sermon", "post type is ctc_sermon", state["type"])
    check(state["status"] == status, f"post status is {status}", state["status"])
    check(state["title"] == title, "post title", state["title"])
    check(state["content"].startswith("<p>[Machine transcription]</p>"), "content prefix")
    check(words in state["content"], "transcript in content", state["content"][:200])
    check(state["date"] == "2026-11-01 10:30:00", "post_date is local service time", state["date"])
    check(
        state["date_gmt"] == "2026-11-01 16:30:00", "post_date_gmt is UTC (CST)", state["date_gmt"]
    )
    check(state["key"] == key, "sermon _georg_publication_key", state["key"])
    check(state["full_text"] == "1", "_ctc_sermon_has_full_text is 1", state["full_text"])
    expected_terms = {
        "ctc_sermon_speaker": ["Rev. Jane O'Neil & Guest"],
        "ctc_sermon_book": ["Matthew 5:1-12"],
        "ctc_sermon_series": ["All Saints' Day"],
    }
    decoded = {t: [html.unescape(n) for n in names] for t, names in state["terms"].items()}
    check(decoded == expected_terms, "terms", state["terms"])
    url_re = re.escape(state["upload_url"]) + r"/sermons/[^/]+\.mp3"
    check(
        re.fullmatch(url_re, state["audio"] or "") is not None,
        "_ctc_sermon_audio under uploads/sermons/",
        state["audio"],
    )
    check(
        state["att"] > 0 and state["att_type"] == "attachment",
        "audio URL resolves to an attachment",
        state["att"],
    )
    check(state["att_mime"] == "audio/mpeg", "attachment mime", state["att_mime"])
    check(state["att_status"] == "inherit", "attachment status inherit", state["att_status"])
    check(
        state["att_guid"] == state["audio"], "attachment guid equals audio URL", state["att_guid"]
    )
    check(
        state["att_parent"] == int(state["att_parent"] or 0) and state["att_parent"] > 0,
        "attachment parented to sermon",
        state["att_parent"],
    )
    check(state["att_key"] == key, "attachment _georg_publication_key", state["att_key"])
    check(
        re.fullmatch(r"sermons/[^/]+\.mp3", state["att_file"] or "") is not None,
        "_wp_attached_file is sermons/<file>",
        state["att_file"],
    )
    check(
        state["att_exists"] and state["att_path"].startswith(state["upload_dir"] + "/sermons/"),
        "file exists in uploads/sermons/",
        state["att_path"],
    )
    meta = state["att_meta"] or {}
    check(abs(int(meta.get("length", -1)) - seconds) <= 1, "metadata length", meta.get("length"))
    check(
        meta.get("length_formatted") == f"0:{seconds:02d}",
        "metadata length_formatted",
        meta.get("length_formatted"),
    )
    check(meta.get("mime_type") == "audio/mpeg", "metadata mime_type", meta.get("mime_type"))
    check(meta.get("dataformat") == "mp3", "metadata dataformat mp3", meta.get("dataformat"))
    check(
        isinstance(meta.get("filesize"), int) and meta["filesize"] > 0,
        "metadata filesize",
        meta.get("filesize"),
    )


def bridge_post_audio(
    *, key: str, path: Path, filename: str, content_type: str = "audio/mpeg"
) -> httpx.Response:
    return bridge(
        "POST",
        "/georg/v1/audio",
        query={"publication_key": key, "filename": filename},
        body=path.read_bytes(),
        content_type=content_type,
    )


def nonce_rows() -> int:
    return int(
        php(
            'global $wpdb; echo wp_json_encode((int) $wpdb->get_var("SELECT COUNT(*) FROM '
            "{$wpdb->options} WHERE option_name LIKE '\\\\_georg\\\\_nonce\\\\_%'\"));"
        )
    )


def check_managed_account(state: dict[str, Any]) -> dict[str, Any]:
    user = managed_user()
    check(user["id"] > 0, "activation creates the managed user", user)
    check(user["display"] == "Georg", "managed user is named Georg", user["display"])
    check(user["email"] == "", "managed user has no email", user["email"])
    check(user["roles"] == [], "managed user has no role", user["roles"])
    check(user["empty_pass"] is True, "managed user has no usable password", user["empty_pass"])
    check(
        user["can_edit"] is False,
        "managed user has no edit capability outside bridge requests",
        user["can_edit"],
    )
    check(
        user["app_passwords"] is False,
        "application passwords are unavailable for the managed user",
        user["app_passwords"],
    )
    check(
        user["password_reset"] is False,
        "password reset is refused for the managed user",
        user["password_reset"],
    )
    access = php("""
        $u = georg_bridge_find_managed_user();
        update_user_meta($u->ID, GEORG_BRIDGE_ACCESS_META, 'admin');
        $admin = get_user_by('login', 'admin');
        $result = array(
            'role' => georg_bridge_effective_role($u),
            'admins_without_human' => georg_bridge_admin_count_after($admin->ID, 'none'),
        );
        delete_user_meta($u->ID, GEORG_BRIDGE_ACCESS_META);
        echo wp_json_encode($result);
        """)
    check(
        access == {"role": "none", "admins_without_human": 0},
        "the managed user cannot count as a Georg admin",
        access,
    )
    stripped = php("""
        $u = georg_bridge_find_managed_user();
        $u->set_role('editor');
        $outside = user_can($u, 'edit_others_posts');
        $u->set_role('');
        echo wp_json_encode($outside);
        """)
    check(stripped is False, "a mistakenly assigned role grants no outside capability", stripped)
    check(state["author"] == user["id"], "sermon is authored by the managed user", state["author"])
    check(
        state["att_author"] == user["id"],
        "audio attachment is authored by the managed user",
        state["att_author"],
    )
    check(
        state["edit_last"] == user["id"],
        "_edit_last is the managed user",
        state["edit_last"],
    )
    marked = php(
        "echo wp_json_encode(count(get_users(array('meta_key' => '_georg_bridge_managed_user',"
        " 'meta_value' => '1'))));"
    )
    check(marked == 1, "exactly one user carries the managed-user marker", marked)
    response = httpx.post(
        f"{BASE}/wp-login.php",
        data={"log": user["login"], "pwd": "anything", "testcookie": "1"},
        cookies={"wordpress_test_cookie": "WP Cookie check"},
        follow_redirects=False,
    )
    check(
        response.status_code == 200
        and not any(name.startswith("wordpress_logged_in") for name in response.cookies),
        "logging in as the managed user is refused",
        response.status_code,
    )
    password = compose(
        "run",
        "--rm",
        "-T",
        "cli",
        "wp",
        "user",
        "application-password",
        "create",
        user["login"],
        "managed-probe",
        "--porcelain",
    ).strip()
    response = httpx.get(f"{BASE}/wp-json/wp/v2/users/me", auth=(user["login"], password))
    check(
        response.status_code == 401,
        "an application password does not authenticate the managed user",
        response.status_code,
    )
    return user


def check_approver_box(post_id: int) -> None:
    with httpx.Client(base_url=BASE, follow_redirects=True, timeout=60) as admin:
        admin.post(
            "/wp-login.php",
            data={"log": "admin", "pwd": "admin", "testcookie": "1"},
            cookies={"wordpress_test_cookie": "WP Cookie check"},
        )
        response = admin.get(f"/wp-admin/post.php?post={post_id}&action=edit")
    text = html.unescape(response.text)
    check(response.status_code == 200, "sermon edit screen loads", response.status_code)
    check(
        "Approved by" in text and "Sam Publisher" in text,
        "Georg box shows the approver",
    )
    check(
        "Earlier Georg updates" in text and "Jane Reviewer" in text,
        "Georg box shows earlier approvers",
    )


def check_users_screen() -> None:
    with httpx.Client(base_url=BASE, follow_redirects=True, timeout=60) as admin:
        admin.post(
            "/wp-login.php",
            data={"log": "admin", "pwd": "admin", "testcookie": "1"},
            cookies={"wordpress_test_cookie": "WP Cookie check"},
        )
        response = admin.get("/wp-admin/users.php")
    check(response.status_code == 200, "Users screen loads", response.status_code)
    text = html.unescape(response.text)
    check(
        "Georg (managed by georg-bridge)" in text,
        "Users screen labels the managed user",
    )
    check(
        "Editor, Georg reviewer" in text,
        "Users screen combines the Georg role into the Role cell",
    )
    check("Administrator, Georg admin" in text, "Users screen labels Georg admins")


def check_auth(key: str, tmp: Path) -> None:
    route = f"/georg/v1/sermons/{key}"
    ok = bridge("GET", route)
    check(ok.status_code == 200, "signed GET is 200", code(ok))

    headers = signed_headers("GET", route, {}, b"")
    first, again = send("GET", route, headers), send("GET", route, headers)
    check(first.status_code == 200, "first use of a nonce is accepted", code(first))
    check(code(again) == (401, "georg_replayed"), "replayed request is 401", code(again))

    for name, skew in (("expired", -301), ("future", 301)):
        r = bridge("GET", route, now=int(time.time()) + skew)
        check(code(r) == (401, "georg_expired"), f"{name} timestamp is 401", code(r))
    r = bridge("GET", route, now=int(time.time()) - 240)
    check(r.status_code == 200, "timestamp inside the window is accepted", code(r))

    before = sermon_state(int(ok.json()["id"]))
    body = json.dumps({"title": "Tampered"}).encode()
    headers = signed_headers("PUT", route, {}, json.dumps({"title": "Signed"}).encode())
    headers["Content-Type"] = "application/json"
    r = send("PUT", route, headers, body=body)
    check(code(r) == (401, "georg_invalid_signature"), "tampered body is 401", code(r))
    headers = signed_headers("PUT", route, {}, body)
    headers["Content-Type"] = "application/json"
    headers["X-Georg-Content-SHA256"] = hashlib.sha256(b"x").hexdigest()
    r = send("PUT", route, headers, body=body)
    check(code(r) == (401, "georg_invalid_signature"), "re-hashed tampered body is 401", code(r))
    check(
        sermon_state(int(ok.json()["id"]))["title"] == before["title"],
        "tampered PUT changed nothing",
    )

    query = {"publication_key": f"georg:e2e{RUN}:tamper:website", "filename": "a.mp3"}
    headers = signed_headers("POST", "/georg/v1/audio", query, b"ID3")
    r = send("POST", "/georg/v1/audio", headers, query={**query, "filename": "b.mp3"}, body=b"ID3")
    check(code(r) == (401, "georg_invalid_signature"), "tampered query is 401", code(r))
    headers = signed_headers("GET", route, {}, b"")
    r = send("DELETE", route, headers)
    check(r.status_code in (401, 404), "tampered method is rejected", code(r))
    r = send("GET", f"/georg/v1/sermons/georg:e2e{RUN}:other:website", headers)
    check(code(r) == (401, "georg_invalid_signature"), "tampered path is 401", code(r))

    headers = signed_headers("GET", route, {}, b"")
    sig = headers["X-Georg-Signature"]
    headers["X-Georg-Signature"] = sig[:-1] + ("0" if sig[-1] != "0" else "1")
    r = send("GET", route, headers)
    check(code(r) == (401, "georg_invalid_signature"), "bad signature is 401", code(r))
    r = bridge("GET", route, secret=decode_secret(KEY2_TEXT))
    check(code(r) == (401, "georg_invalid_signature"), "wrong key is 401", code(r))
    r = bridge("GET", route, key_id="nope")
    check(code(r) == (401, "georg_invalid_signature"), "unknown key id is 401", code(r))

    r = httpx.get(f"{API}/sermons/{key}")
    check(code(r)[0] == 401, "unsigned GET is 401", code(r))
    for name in signed_headers("GET", route, {}, b""):
        headers = signed_headers("GET", route, {}, b"")
        del headers[name]
        r = send("GET", route, headers)
        check(code(r)[0] == 401, f"missing {name} is 401", code(r))
    check(sig not in r.text and KEY_TEXT not in r.text, "errors echo no signature or key")

    r = httpx.get(f"{API}/sermons/{key}", auth=("georg-editor", ENV["GEORG_WP_EDITOR_PASSWORD"]))
    check(code(r)[0] == 401, "application password is refused on georg routes", code(r))
    with httpx.Client() as c:
        c.post(
            f"{BASE}/wp-login.php",
            data={"log": "admin", "pwd": "admin"},
            cookies={"wordpress_test_cookie": "WP Cookie check"},
        )
        wp_nonce = c.get(f"{BASE}/wp-admin/admin-ajax.php?action=rest-nonce").text
        r = c.get(f"{API}/sermons/{key}", headers={"X-WP-Nonce": wp_nonce})
        check(code(r)[0] == 401, "cookie-authenticated admin is refused on georg routes", code(r))
    r = bridge("GET", "/wp/v2/users/me")
    check(r.status_code == 401, "signed headers do not authenticate /wp/v2/users/me", code(r))
    r = bridge("GET", "/wp/v2/posts", query={"status": "draft"})
    check(r.status_code in (400, 401), "signed headers do not unlock draft posts", code(r))

    php(
        "global $wpdb; $wpdb->insert($wpdb->options, array('option_name' => "
        "'_georg_nonce_e2e_stale', 'option_value' => '1', 'autoload' => 'off'));"
        " echo wp_json_encode(true);"
    )
    bridge("GET", route)
    stale = php("echo wp_json_encode(get_option('_georg_nonce_e2e_stale', null));")
    check(stale is None, "stale nonces are purged", stale)
    check(nonce_rows() > 0, "nonces are recorded")

    try:
        wp_keys(e2e_1=KEY_TEXT, e2e_2=KEY2_TEXT)
        r1, r2 = (
            bridge("GET", route),
            bridge("GET", route, key_id="e2e-2", secret=decode_secret(KEY2_TEXT)),
        )
        check(
            r1.status_code == r2.status_code == 200,
            "rotation: both keys accepted",
            (code(r1), code(r2)),
        )
        wp_keys(e2e_2=KEY2_TEXT)
        r1, r2 = (
            bridge("GET", route),
            bridge("GET", route, key_id="e2e-2", secret=decode_secret(KEY2_TEXT)),
        )
        check(
            code(r1) == (401, "georg_invalid_signature"), "rotation: removed key refused", code(r1)
        )
        check(r2.status_code == 200, "rotation: new key accepted", code(r2))

        wp_config("GEORG_BRIDGE_KEYS", "array( 'e2e-1' => 'c2hvcnQ' )")
        r = bridge("GET", route)
        check(
            code(r) == (503, "georg_not_configured") and "c2hvcnQ" not in r.text,
            "short secret makes the bridge unconfigured (503)",
            code(r),
        )
        restore_config()
        wp_config("GEORG_BRIDGE_ALLOW_HTTP", "false")
        r = bridge("GET", route)
        check(code(r) == (403, "georg_https_required"), "plain http is refused", code(r))
        restore_config()

        wp_config("GEORG_BRIDGE_USER", "'georg-editor'")
        configured_key = f"georg:e2e{RUN}:configured:website"
        configured_ref = output().publish(
            request(
                configured_key,
                artifact(mp3(tmp / "configured.mp3", 2), 2),
                "Configured",
                "configured user words",
                approver="Legacy Editor",
            )
        )
        configured_state = sermon_state(int(configured_ref.external_id))
        configured_id = php("echo wp_json_encode(get_user_by('login', 'georg-editor')->ID);")
        check(
            configured_state["author"] == configured_id
            and configured_state["edit_last"] == configured_id
            and configured_state["att_author"] == configured_id,
            "an existing GEORG_BRIDGE_USER keeps writing as that user",
            configured_state["author"],
        )
        check(
            configured_state["approver"] == "Legacy Editor",
            "approver is recorded for a configured-user write",
            configured_state["approver"],
        )
        configured_post = int(configured_ref.external_id)
        configured_written = modified_gmt(configured_post)
        make_legacy(configured_post)
        configured_status = output().site_status(configured_key, configured_written)
        check(
            configured_status is not None and configured_status["edited"] == [],
            "legacy edit detection knows the configured bridge user",
            configured_status,
        )

        for user in ("author1", "subscriber1"):
            wp_config("GEORG_BRIDGE_USER", f"'{user}'")
            try:
                output().publish(
                    request(
                        f"georg:e2e{RUN}:{user}:website",
                        artifact(mp3(tmp / "u.mp3", 2), 2),
                        "X",
                        "x",
                    )
                )
                check(False, f"configured {user} rejected")
            except ModuleError as exc:
                check(
                    "HTTP 403" in str(exc) and not exc.retryable, f"configured {user} is 403", exc
                )
            r = bridge("GET", route)
            check(code(r) == (403, "georg_forbidden"), f"configured {user} GET is 403", code(r))
        wp_config("GEORG_BRIDGE_USER", "'no-such-user'")
        r = bridge("GET", route)
        check(
            r.status_code == 200,
            "unknown configured user falls back to the managed user",
            code(r),
        )
        fallback_key = f"georg:e2e{RUN}:fallback:website"
        fallback_ref = output().publish(
            request(
                fallback_key,
                artifact(mp3(tmp / "fallback.mp3", 2), 2),
                "Fallback",
                "managed fallback words",
                approver="Fallback Reviewer",
            )
        )
        fallback_state = sermon_state(int(fallback_ref.external_id))
        managed_id = managed_user()["id"]
        check(
            fallback_state["author"] == managed_id
            and fallback_state["edit_last"] == managed_id
            and fallback_state["att_author"] == managed_id,
            "missing GEORG_BRIDGE_USER writes as the managed user",
            fallback_state["author"],
        )
        check(
            fallback_state["approver"] == "Fallback Reviewer",
            "approver is recorded for a managed-user write",
            fallback_state["approver"],
        )
    finally:
        restore_config()
    r = bridge("GET", route)
    check(r.status_code == 200, "config restored", code(r))


def check_lost_responses(tmp: Path) -> None:
    key = f"georg:e2e{RUN}:retry:website"
    transport = LoseFirstResponse()
    with httpx.Client(transport=transport, timeout=120) as client:
        audio = artifact(mp3(tmp / "retry.mp3", 5), 5)
        ref = output(attempts=2, http_client=client).publish(
            request(key, audio, "Retry", "Once.", approver="Retry \\ Reviewer")
        )
    check(len(transport.nonces) == 4, "each lost response was retried", transport.nonces)
    check(len(set(transport.nonces)) == 4, "every retry is re-signed with a fresh nonce")
    check(
        count_with_key(key) == {"sermons": 1, "attachments": 1},
        "retries after lost responses create no duplicates",
        count_with_key(key),
    )
    retried = sermon_state(int(ref.external_id))
    check(retried["att"] is not None, "retried sermon has its audio")
    check(
        retried["approver"] == "Retry \\ Reviewer"
        and isinstance(retried["approver_history"], list)
        and len(retried["approver_history"]) == 1,
        "retrying one job records the original approver once",
        retried["approver_history"],
    )


def post_ids(post_type: str) -> list[int]:
    query = f"array('post_type' => '{post_type}', 'post_status' => 'any', 'fields' => 'ids',"
    return list(php(f"echo wp_json_encode(get_posts({query} 'posts_per_page' => -1)));"))


def page_loads() -> None:
    with httpx.Client(base_url=BASE, follow_redirects=True, timeout=60) as admin:
        admin.post(
            "/wp-login.php",
            data={"log": "admin", "pwd": "admin", "testcookie": "1"},
            cookies={"wordpress_test_cookie": "WP Cookie check"},
        )
        sermon_ids = post_ids("ctc_sermon")
        attachment_ids = post_ids("attachment")
        paths = [
            "/wp-admin/",
            "/wp-admin/plugins.php",
            "/wp-admin/edit.php?post_type=ctc_sermon",
            "/wp-admin/upload.php",
            "/wp-admin/upload.php?mode=list",
            "/wp-admin/edit-tags.php?taxonomy=ctc_sermon_speaker&post_type=ctc_sermon",
        ]
        paths += [f"/wp-admin/post.php?post={i}&action=edit" for i in sermon_ids + attachment_ids]
        previews = php(
            f"echo wp_json_encode(array_map('get_preview_post_link', {sermon_ids!r}));".replace(
                "[", "array("
            ).replace("]", ")")
        )
        paths += [url.removeprefix(BASE) for url in previews]
        for path in paths:
            r = admin.get(path)
            check(
                r.status_code == 200 and "wp-login.php" not in str(r.url),
                f"admin GET {path}",
                r.status_code,
            )
    with httpx.Client(base_url=BASE, follow_redirects=True, timeout=60) as anon:
        for path in ["/", "/sermons/", "/feed/", "/?feed=rss2&post_type=ctc_sermon", "/wp-json/"]:
            r = anon.get(path)
            check(r.status_code == 200, f"front GET {path}", r.status_code)


def edit_as_owner(post_id: int, title: str, *, revision: bool = True) -> None:
    """Save the post as another WordPress user, as an editor fixing it on the website would
    (the editor sets `_edit_last`). Without `revision`, as on the live site's post 8228:
    an autosave revision, then a save that leaves no revision."""
    php(f"""
        $u = get_user_by('login', 'owner-e2e');
        $id = $u ? $u->ID : wp_insert_user(array('user_login' => 'owner-e2e',
            'user_pass' => wp_generate_password(), 'role' => 'editor',
            'display_name' => 'Owner E2E'));
        wp_set_current_user($id);
        if (!{"true" if revision else "false"}) {{
            _wp_put_post_revision(get_post({post_id}), true);
            add_filter('wp_revisions_to_keep', '__return_zero');
        }}
        wp_update_post(array('ID' => {post_id}, 'post_title' => {json.dumps(title)}));
        update_post_meta({post_id}, '_edit_last', $id);
        echo wp_json_encode(true);
        """)


def modified_gmt(post_id: int) -> datetime:
    value = php(f"echo wp_json_encode(get_post({post_id})->post_modified_gmt);")
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def make_legacy(post_id: int, *, modified: datetime | None = None) -> None:
    """Make a sermon look written before georg-bridge 0.4.0, optionally modified at a time."""
    php(f"delete_post_meta({post_id}, '_georg_written'); echo wp_json_encode(true);")
    if modified is not None:
        php(f"""
            global $wpdb;
            $wpdb->update($wpdb->posts, array(
                'post_modified_gmt' => '{modified:%Y-%m-%d %H:%M:%S}',
                'post_modified' => get_date_from_gmt('{modified:%Y-%m-%d %H:%M:%S}')),
                array('ID' => {post_id}));
            clean_post_cache({post_id});
            echo wp_json_encode(true);
            """)


def check_site_edits(audio: ArtifactRef) -> None:
    out = output("publish")
    key = f"georg:e2e{RUN}:edits:website"
    first = request(key, audio, "Lowercase title", "First words.")
    post_id = int(out.publish(first).external_id)
    status = out.site_status(key)
    check(status is not None and status["edited"] == [], "fresh sermon has no site edits", status)
    check(status is not None and status["version"] == "0.7.0", "status reports bridge version")
    unchanged = first.model_copy(update={"previous": first})
    check(out.fields_to_send(unchanged) == frozenset(), "unchanged republish sends nothing")

    edit_as_owner(post_id, "Fixed Title")
    status = out.site_status(key)
    check(status is not None and status["edited"] == ["title"], "site edit detected", status)
    check(status is not None and status["modified_by"] == "Owner E2E", "modified_by", status)
    changed = request(key, audio, "Georg title", "Second words.")
    changed = changed.model_copy(update={"previous": first})
    try:
        out.publish(changed)
        check(False, "republish over a site edit is refused")
    except PublicationConflictError as exc:
        check(exc.fields == ["title"], "409 names the edited field", exc.fields)
        check(exc.modified_by == "Owner E2E", "409 names the editor", exc.modified_by)
    state = sermon_state(post_id)
    check(state["title"] == "Fixed Title", "409 kept the site's title", state["title"])
    check("First words." in state["content"], "409 wrote nothing", state["content"][:100])

    out.publish(changed.model_copy(update={"skip": frozenset({"title"})}))
    state = sermon_state(post_id)
    check(state["title"] == "Fixed Title", "skip keeps the site's title", state["title"])
    check("Second words." in state["content"], "skip still sends the rest")
    out.publish(changed.model_copy(update={"overwrite": frozenset({"title"})}))
    check(sermon_state(post_id)["title"] == "Georg title", "overwrite replaces the site's title")
    status = out.site_status(key)
    check(status is not None and status["edited"] == [], "overwrite settles the edit", status)

    # Sermons written before 0.4.0 have no _georg_written: judged by _edit_last and the
    # modified time against when Georg last wrote them.
    every = {"title", "content", "date", "terms:ctc_sermon_book"}
    legacy = f"georg:e2e{RUN}:legacy:website"
    legacy_id = int(out.publish(request(legacy, audio, "Legacy", "Old words.")).external_id)
    bridge_user = php(
        f"echo wp_json_encode((int) get_post_meta({legacy_id}, '_edit_last', true)"
        " === georg_bridge_find_managed_user()->ID);"
    )
    check(bridge_user is True, "a Georg write sets _edit_last to the bridge user")
    written = modified_gmt(legacy_id)  # Georg records its time just after the bridge saves
    make_legacy(legacy_id)
    status = out.site_status(legacy, written)
    check(status is not None and status["edited"] == [], "legacy, Georg-only: not edited", status)

    # Live post 8228: the owner saves a minute after Georg; only an autosave revision.
    edit_as_owner(legacy_id, "Legacy Fixed", revision=False)
    make_legacy(legacy_id, modified=written + timedelta(minutes=1))
    revisions = php(
        f"echo wp_json_encode(array_map(function ($r) {{ return wp_is_post_autosave($r); }},"
        f" array_values(wp_get_post_revisions({legacy_id}))));"
    )
    check(all(revisions), "8228-like post has only an autosave revision", revisions)
    status = out.site_status(legacy, written)
    edited = set(status["edited"]) if status else set()
    check(every <= edited, "legacy 8228: saved by the owner after Georg: all edited", status)
    check(status is not None and status["modified_by"] == "Owner E2E", "8228 modified_by", status)
    ref = ExternalRef(target="website", external_id=str(legacy_id), written_at=written)
    try:
        out.publish(request(legacy, audio, "Legacy", "New words.").model_copy(
            update={"existing": ref}))  # fmt: skip
        check(False, "legacy 8228: republish is refused")
    except PublicationConflictError as exc:
        check(every <= set(exc.fields), "legacy 8228: 409 names every field", exc.fields)
    check(sermon_state(legacy_id)["title"] == "Legacy Fixed", "legacy 8228: 409 wrote nothing")

    # Live post 8212: _edit_last from an older owner edit, then Georg rewrote the post.
    rewritten = f"georg:e2e{RUN}:legacy-rewritten:website"
    rewritten_id = int(out.publish(request(rewritten, audio, "Old", "Old words.")).external_id)
    written = modified_gmt(rewritten_id)
    php(
        f"update_post_meta({rewritten_id}, '_edit_last', get_user_by('login', 'owner-e2e')->ID);"
        " echo wp_json_encode(true);"
    )
    make_legacy(rewritten_id)
    status = out.site_status(rewritten, written)
    check(status is not None and status["edited"] == [], "legacy 8212: not edited", status)
    status = out.site_status(rewritten)
    edited = set(status["edited"]) if status else set()
    check(every <= edited, "legacy, no Georg write time: a non-bridge _edit_last is an edit")
    ref = ExternalRef(target="website", external_id=str(rewritten_id), written_at=written)
    out.publish(request(rewritten, audio, "New", "New words.").model_copy(update={"existing": ref}))
    check(sermon_state(rewritten_id)["title"] == "New", "legacy 8212: republish writes")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="georg-wp-e2e-"))
    clear_debug_log()
    for action in ("deactivate", "activate"):
        compose("run", "--rm", "-T", "cli", "wp", "plugin", action, "georg-bridge")
    log = debug_log()
    check(log.strip() == "", "plugin activation logs nothing", log[-2000:])
    key = f"georg:e2e{RUN}:sermon-1:website"

    # First publication: draft sermon with audio.
    audio = artifact(mp3(tmp / "a.mp3", 30), 30)
    out = output()
    check(out.find_existing(key) is None, "find_existing before publish is None")
    ref = out.publish(
        request(
            key,
            audio,
            "Blessed Are",
            "Blessed are the poor in spirit.\n\nFor theirs is the kingdom.",
            approver="Jane Reviewer",
        )
    )
    post_id = int(ref.external_id)
    state = sermon_state(post_id)
    check_sermon(
        state, key=key, title="Blessed Are", words="<p>For theirs is the kingdom.</p>", seconds=30
    )
    check(state["approver"] == "Jane Reviewer", "initial approver recorded", state["approver"])
    history = state["approver_history"]
    check(
        isinstance(history, list)
        and len(history) == 1
        and history[0]["name"] == "Jane Reviewer"
        and bool(history[0]["write_hash"]),
        "initial approver history has one entry",
        history,
    )
    user = check_managed_account(state)
    php(f"""
        global $wpdb;
        $wpdb->update($wpdb->users, array('user_login' => 'georg-renamed-{RUN}'),
            array('ID' => {user["id"]}));
        clean_user_cache({user["id"]});
        echo wp_json_encode(true);
        """)
    renamed = managed_user()
    check(renamed["id"] == user["id"], "renaming keeps the same managed user", renamed)
    response = bridge("GET", f"/georg/v1/sermons/{key}")
    check(
        response.status_code == 200,
        "the renamed managed user still authenticates writes",
        code(response),
    )
    marked = php(
        "echo wp_json_encode(count(get_users(array('meta_key' => '_georg_bridge_managed_user',"
        " 'meta_value' => '1'))));"
    )
    check(marked == 1, "renaming does not create another managed user", marked)

    deleted = php("""
        require_once ABSPATH . 'wp-admin/includes/user.php';
        $u = georg_bridge_find_managed_user();
        $admin = get_user_by('login', 'admin');
        echo wp_json_encode(wp_delete_user($u->ID, $admin->ID));
        """)
    check(deleted is True, "the managed user can be deleted for the lazy-creation check", deleted)
    check(managed_user()["id"] == 0, "the managed user is missing before the next write")
    response = bridge("GET", f"/georg/v1/sermons/{key}")
    recreated = managed_user()
    check(
        response.status_code == 200 and recreated["id"] > 0 and recreated["id"] != user["id"],
        "a signed request lazily recreates a missing managed user",
        {"status": response.status_code, "user": recreated},
    )
    check(
        recreated["roles"] == [] and recreated["empty_pass"] is True,
        "the lazily recreated managed user has no role or usable password",
        recreated,
    )
    user = recreated
    first_att, first_file = state["att"], state["att_file"]
    found = out.find_existing(key)
    check(
        found is not None and found.external_id == ref.external_id,
        "find_existing returns the post",
        found,
    )
    check(found is not None and str(found.url).startswith(BASE), "find_existing has a link", found)
    response = bridge("GET", f"/georg/v1/sermons/{key}")
    check(
        response.status_code == 200 and response.json()["approver"] == "Jane Reviewer",
        "sermon response includes the latest approver",
        response.text[:300],
    )

    # Republish, same audio: same post and attachment, new title/transcript.
    ref2 = out.publish(
        request(
            key, audio, "Blessed Are the Meek", "Blessed are the meek.", approver="Sam Publisher"
        )
    )
    state2 = sermon_state(post_id)
    check(ref2.external_id == ref.external_id, "republish updates the same post", ref2)
    check_sermon(
        state2,
        key=key,
        title="Blessed Are the Meek",
        words="<p>Blessed are the meek.</p>",
        seconds=30,
    )
    check("kingdom" not in state2["content"], "old transcript replaced")
    check(
        state2["approver"] == "Sam Publisher",
        "republish updates the approver",
        state2["approver"],
    )
    check(
        isinstance(state2["approver_history"], list)
        and [entry["name"] for entry in state2["approver_history"]]
        == ["Sam Publisher", "Jane Reviewer"],
        "approver history is newest first",
        state2["approver_history"],
    )
    check(
        state2["att"] == first_att and state2["att_file"] == first_file,
        "same audio reuses attachment and file",
        (state2["att"], state2["att_file"]),
    )
    check(
        state2["att_title"] == "Blessed Are the Meek",
        "attachment title updated",
        state2["att_title"],
    )
    check(
        count_with_key(key) == {"sermons": 1, "attachments": 1},
        "no duplicates after republish",
        count_with_key(key),
    )

    # Republish with new audio: same attachment, new file, refreshed metadata.
    audio3 = artifact(mp3(tmp / "b.mp3", 20, freq=660), 20)
    ref3 = out.publish(request(key, audio3, "Blessed Are the Meek", "Blessed are the meek."))
    state3 = sermon_state(post_id)
    check(ref3.external_id == ref.external_id, "new audio keeps the same post", ref3)
    check(state3["att"] == first_att, "new audio keeps the same attachment", state3["att"])
    check(state3["att_file"] != first_file, "new audio stored as a new file", state3["att_file"])
    check_sermon(state3, key=key, title="Blessed Are the Meek", words="meek", seconds=20)
    check(
        count_with_key(key) == {"sermons": 1, "attachments": 1},
        "no duplicates after new audio",
        count_with_key(key),
    )

    # Private status.
    pkey = f"georg:e2e{RUN}:sermon-2:website"
    pref = output("private").publish(request(pkey, audio, "Private One", "Hidden."))
    check(
        sermon_state(int(pref.external_id))["status"] == "private",
        "status=private creates a private post",
    )

    # A sermon someone published after review stays published when Georg updates it as a draft.
    compose(
        "run", "--rm", "-T", "cli", "wp", "post", "update", str(post_id), "--post_status=publish"
    )
    out.publish(request(key, audio3, "Blessed Are the Meek", "Blessed are the meek, revised."))
    state4 = sermon_state(post_id)
    check(
        state4["status"] == "publish",
        "draft republish keeps a published sermon published",
        state4["status"],
    )
    check("revised" in state4["content"], "published sermon content updated")
    output("private").publish(request(key, audio3, "Blessed Are the Meek", "Blessed are the meek."))
    check(
        sermon_state(post_id)["status"] == "private", "explicit private status is applied on update"
    )

    # Only valid, fresh, untampered signatures for the configured user are accepted.
    check_auth(key, tmp)
    check_lost_responses(tmp)
    check_site_edits(audio)

    # Non-MP3 uploads are rejected.
    (tmp / "evil.php").write_text("<?php echo 'pwned';")
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            str(tmp / "tone.wav"),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            "-c:a",
            "libvorbis",
            str(tmp / "tone.ogg"),
        ],
        check=True,
    )
    for name, path, upload_as in (
        ("PHP as .mp3", tmp / "evil.php", "sermon.mp3"),
        ("PHP as .php", tmp / "evil.php", "evil.php"),
        ("WAV as .mp3", tmp / "tone.wav", "tone.mp3"),
        ("Ogg as .mp3", tmp / "tone.ogg", "tone.mp3"),
    ):
        r = bridge_post_audio(key=f"georg:e2e{RUN}:bad:website", path=path, filename=upload_as)
        check(r.status_code == 400, f"{name} rejected", (r.status_code, r.text[:200]))
    r = bridge_post_audio(
        key=f"georg:e2e{RUN}:bad:website",
        path=audio.path,
        filename="a.mp3",
        content_type="audio/wav",
    )
    check(r.status_code == 415, "non-audio/mpeg content type is 415", code(r))
    r = bridge(
        "POST",
        "/georg/v1/audio",
        query={"publication_key": f"georg:e2e{RUN}:bad:website"},
        content_type="audio/mpeg",
    )
    check(r.status_code == 400, "empty audio body is 400", code(r))
    check(
        count_with_key(f"georg:e2e{RUN}:bad:website")["attachments"] == 0,
        "rejected uploads leave no attachment",
    )

    # Path traversal in the file name stays inside uploads/sermons/.
    for i, evil in enumerate(
        (
            "../../../wp-config.php",
            "..%2F..%2Fevil.mp3",
            "/etc/passwd",
            "sub/dir/../x.php.mp3",
            ".htaccess",
        )
    ):
        r = bridge_post_audio(key=f"georg:e2e{RUN}:trav{i}:website", path=audio.path, filename=evil)
        body = r.json()
        stored = str(body.get("file", ""))
        check(
            r.status_code == 201 and SAFE_NAME.fullmatch(stored) is not None,
            f"traversal name {evil!r} stored as {stored}",
            (r.status_code, body),
        )
    check(
        compose(
            "exec", "-T", "wordpress", "sh", "-c", "find wp-content/uploads -name '*.php' | wc -l"
        ).strip()
        == "0",
        "no .php files in uploads",
    )

    # Oversized uploads get a clear error rather than a confusing one.
    big = mp3(tmp / "big.mp3", 240, bitrate="320k")  # ~9.6 MB > upload_max_filesize 8M
    r = bridge_post_audio(key=f"georg:e2e{RUN}:big:website", path=big, filename="big.mp3")
    check(
        r.status_code == 413 and "upload_max_filesize" in r.text,
        "upload_max_filesize exceeded is 413",
        (r.status_code, r.text[:300]),
    )
    huge = mp3(tmp / "huge.mp3", 340, bitrate="320k")  # ~13.6 MB > post_max_size 12M
    r = bridge_post_audio(key=f"georg:e2e{RUN}:huge:website", path=huge, filename="huge.mp3")
    check(
        r.status_code == 413 and "post_max_size" in r.text,
        "post_max_size exceeded is 413",
        (r.status_code, r.text[:300]),
    )
    clear_debug_log()  # PHP itself logs a startup warning when post_max_size is exceeded.

    # Publish status, then front-end and admin pages render without PHP notices.
    out_pub = output("publish")
    pubkey = f"georg:e2e{RUN}:sermon-3:website"
    pub = out_pub.publish(request(pubkey, audio, "Published One", "Public words."))
    pstate = sermon_state(int(pub.external_id))
    check(pstate["status"] == "publish", "status=publish publishes", pstate["status"])
    r = httpx.get(pub.url or "", follow_redirects=True)
    check(
        r.status_code == 200 and "Public words." in r.text,
        "published sermon page renders",
        r.status_code,
    )
    r = httpx.get(pstate["audio"])
    check(
        r.status_code == 200 and r.headers.get("content-type") == "audio/mpeg",
        "audio URL serves audio/mpeg",
        r.headers.get("content-type"),
    )
    page_loads()
    check_approver_box(post_id)
    check_users_screen()

    log = debug_log()
    check(log.strip() == "", "debug.log has no PHP warnings/notices", log[-2000:])
    print(f"\n{len(failures)} failure(s)" + (": " + "; ".join(failures) if failures else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
