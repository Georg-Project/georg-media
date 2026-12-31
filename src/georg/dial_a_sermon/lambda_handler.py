# SPDX-License-Identifier: AGPL-3.0-only
"""AWS Lambda Function URL entrypoint for the stateless phone webhook."""

import base64
import os
import urllib.parse
from typing import Any, cast

from .manifest import ManifestCache
from .signatures import verify_request
from .webhook import Provider, handle_webhook

XML_CONTENT_TYPE = "application/xml; charset=utf-8"
_caches: dict[str, ManifestCache] = {}


def _cache(manifest_url: str) -> ManifestCache:
    cache = _caches.get(manifest_url)
    if cache is None:
        cache = ManifestCache(manifest_url)
        _caches[manifest_url] = cache
    return cache


def _response(status: int, body: str, content_type: str = XML_CONTENT_TYPE) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": content_type},
        "body": body,
        "isBase64Encoded": False,
    }


def _header(headers: dict[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def request_url(event: dict[str, Any]) -> str:
    headers = event.get("headers") or {}
    request_context = event.get("requestContext") or {}
    host = _header(headers, "host") or request_context.get("domainName") or "localhost"
    raw_path = str(event.get("rawPath") or "/")
    raw_query = str(event.get("rawQueryString") or "")
    return urllib.parse.urlunsplit(("https", str(host), raw_path, raw_query, ""))


def provider_for(event: dict[str, Any]) -> Provider:
    path = str(event.get("rawPath") or "").lower()
    provider = os.environ.get("PROVIDER", "twilio").lower()
    if provider == "telnyx":
        return "telnyx"
    if path == "/plivo" or path.startswith("/plivo/"):
        return "plivo"
    if path == "/twilio" or path.startswith("/twilio/"):
        return "twilio"
    if path == "/telnyx" or path.startswith("/telnyx/"):
        return "telnyx"
    return cast(Provider, provider) if provider in {"twilio", "plivo", "telnyx"} else "twilio"


def parse_form(body: str) -> dict[str, str]:
    return {key: value for key, value in urllib.parse.parse_qsl(body, keep_blank_values=True)}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    request_context = event.get("requestContext") or {}
    http = request_context.get("http") or {}
    method = str(http.get("method") or "GET").upper()
    if method not in {"GET", "POST"}:
        return _response(405, "Method Not Allowed", "text/plain; charset=utf-8")

    provider = provider_for(event)
    full_url = request_url(event)
    raw_body = str(event.get("body") or "")
    if event.get("isBase64Encoded") and raw_body:
        try:
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return _response(403, "Forbidden", "text/plain; charset=utf-8")
    form_params = parse_form(raw_body) if method == "POST" else {}
    auth_token = os.environ.get("AUTH_TOKEN", "")
    headers = event.get("headers") or {}
    if not verify_request(provider, auth_token, full_url, form_params, headers, method, raw_body):
        return _response(403, "Forbidden", "text/plain; charset=utf-8")

    query_params = parse_form(str(event.get("rawQueryString") or ""))
    params = query_params | form_params
    manifest_url = os.environ.get("MANIFEST_URL", "")
    manifest = _cache(manifest_url).get() if manifest_url.startswith("https://") else None
    base_url = urllib.parse.urlunsplit(
        urllib.parse.urlsplit(full_url)._replace(query="", fragment="")
    )
    xml = handle_webhook(provider, base_url, manifest, params)
    return _response(200, xml)


handler = lambda_handler
