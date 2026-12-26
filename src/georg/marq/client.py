# SPDX-License-Identifier: AGPL-3.0-only
"""Small synchronous Marq OAuth and REST API client."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlencode, urljoin, urlsplit

import httpx

ACCOUNT_AUTHORIZE_URL: Final = "https://app.marq.com/oauth2/authorizeAccount"
USER_AUTHORIZE_URL: Final = "https://app.marq.com/oauth2/authorize"
TOKEN_URL: Final = "https://users.app.marq.com/oauth2/token"
API_BASE_URL: Final = "https://api.marq.com/v1"
DEFAULT_SCOPE: Final = "project.content:readonly project.content.export offline_access"
MAX_PDF_BYTES: Final = 25 * 1024 * 1024
TOKEN_REFRESH_MARGIN: Final = timedelta(seconds=60)

TokenPersisted = Callable[[str, str, datetime | None, str], None]
Sleep = Callable[[float], None]


class MarqError(Exception):
    """Base class for Marq integration failures."""


class MarqAuthError(MarqError):
    """OAuth exchange, refresh, or token persistence failed."""


class MarqApiError(MarqError):
    """The Marq REST API returned an error or unexpected response."""


class MarqExportError(MarqError):
    """A PDF export job or download failed."""


@dataclass(frozen=True)
class MarqTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime | None


def authorize_url(
    *,
    token_mode: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    scope: str = DEFAULT_SCOPE,
) -> str:
    """Build the Marq authorization URL for an account or user token."""
    base = USER_AUTHORIZE_URL if token_mode == "user" else ACCOUNT_AUTHORIZE_URL
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "scope": scope,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return base + "?" + query


def _expiry(data: dict[str, Any], *, now: datetime | None = None) -> datetime | None:
    raw = data.get("expires_in")
    if not isinstance(raw, str | int | float):
        return None
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return None
    return (now or datetime.now(UTC)) + timedelta(seconds=seconds)


def _token_response(response: httpx.Response) -> MarqTokens:
    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
        except ValueError:
            body = {}
        if isinstance(body, dict):
            raw = body.get("error_description") or body.get("error")
            detail = f": {raw}" if isinstance(raw, str) and raw else ""
        raise MarqAuthError(f"Marq token request failed with HTTP {response.status_code}{detail}")
    try:
        data = response.json()
    except ValueError as exc:
        raise MarqAuthError("Marq token response was not JSON") from exc
    if not isinstance(data, dict):
        raise MarqAuthError("Marq token response had unexpected structure")
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not isinstance(access, str) or not access:
        raise MarqAuthError("Marq token response omitted access_token")
    if not isinstance(refresh, str) or not refresh:
        raise MarqAuthError("Marq token response omitted refresh_token")
    return MarqTokens(access, refresh, _expiry(data))


def exchange_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 10.0,
) -> MarqTokens:
    """Exchange one authorization code for Marq tokens."""
    with httpx.Client(transport=transport, timeout=timeout) as client:
        try:
            response = client.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
            )
        except httpx.HTTPError as exc:
            raise MarqAuthError(f"could not reach the Marq token endpoint: {exc}") from exc
    return _token_response(response)


def _items(data: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = data.get(key) or data.get("results") or data.get("data") or []
    else:
        rows = []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _job_id(data: dict[str, Any]) -> str:
    for key in ("id", "jobId", "job_id"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, int):
            return str(value)
    job = data.get("exportJob")
    if isinstance(job, dict):
        return _job_id(job)
    raise MarqExportError("Marq export job response omitted its job id")


def _job_status(data: dict[str, Any]) -> str:
    for key in ("status", "state"):
        value = data.get(key)
        if isinstance(value, str):
            return value.lower()
    job = data.get("exportJob")
    if isinstance(job, dict):
        return _job_status(job)
    return ""


def _download_url(data: dict[str, Any]) -> str | None:
    for key in ("downloadUrl", "download_url", "url"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("file", "result", "export"):
        nested = data.get(key)
        if isinstance(nested, dict):
            found = _download_url(nested)
            if found:
                return found
    job = data.get("exportJob")
    if isinstance(job, dict):
        return _download_url(job)
    return None


class MarqClient:
    """Authenticated Marq API client with immediate rotated-token persistence."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        access_token: str,
        refresh_token: str,
        expires_at: datetime | None,
        persist_tokens: TokenPersisted,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 5.0,
        poll_timeout: float = 120.0,
        sleep: Sleep = time.sleep,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_at = expires_at
        self.persist_tokens = persist_tokens
        self.poll_interval = poll_interval
        self.max_poll_interval = max_poll_interval
        self.poll_timeout = poll_timeout
        self.sleep = sleep
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout,
            base_url=API_BASE_URL,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MarqClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _refresh(self) -> None:
        try:
            response = self._client.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                },
            )
        except httpx.HTTPError as exc:
            raise MarqAuthError(f"could not refresh the Marq token: {exc}") from exc
        tokens = _token_response(response)
        # Marq invalidates the old pair immediately; the rotation is durable before
        # this client object is allowed to expose or use the new pair.
        self.persist_tokens(
            tokens.access_token,
            tokens.refresh_token,
            tokens.expires_at,
            self.refresh_token,
        )
        self.access_token = tokens.access_token
        self.refresh_token = tokens.refresh_token
        self.expires_at = tokens.expires_at

    def _ensure_token(self) -> None:
        expires = self.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires is not None and expires <= datetime.now(UTC) + TOKEN_REFRESH_MARGIN:
            self._refresh()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        self._ensure_token()
        try:
            response = self._client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {self.access_token}"},
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise MarqApiError(f"could not reach the Marq API: {exc}") from exc
        if response.status_code == 401:
            self._refresh()
            try:
                response = self._client.request(
                    method,
                    path,
                    headers={"Authorization": f"Bearer {self.access_token}"},
                    **kwargs,
                )
            except httpx.HTTPError as exc:
                raise MarqApiError(f"could not reach the Marq API: {exc}") from exc
        if response.status_code >= 400:
            raise MarqApiError(f"Marq API request failed with HTTP {response.status_code}")
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise MarqApiError("Marq API response was not JSON") from exc

    def list_folders(self, *, parent: str = "home") -> list[dict[str, Any]]:
        return _items(self._json("GET", "/folders", params={"parent": parent}), "folders")

    def list_projects(
        self,
        *,
        parent: str | None = None,
        search: str | None = None,
        sort: str = "lastModified",
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {"sort": sort}
        if parent:
            params["parent"] = parent
        if search:
            params["search"] = search
        return _items(self._json("GET", "/projects", params=params), "projects")

    def create_export_job(self, project_id: str, *, dpi: str = "150") -> str:
        data = self._json(
            "POST",
            f"/projects/{quote(project_id, safe='')}/exportJobs",
            json={"fileType": "PDF", "dpi": dpi},
        )
        if not isinstance(data, dict):
            raise MarqExportError("Marq export job response had unexpected structure")
        return _job_id(data)

    def export_job(self, job_id: str) -> dict[str, Any]:
        data = self._json("GET", f"/exportJobs/{quote(job_id, safe='')}")
        if not isinstance(data, dict):
            raise MarqExportError("Marq export job status had unexpected structure")
        return data

    def wait_for_export(self, job_id: str) -> str:
        """Poll one export job and return its HTTPS download URL."""
        deadline = time.monotonic() + self.poll_timeout
        delay = self.poll_interval
        while True:
            data = self.export_job(job_id)
            status = _job_status(data)
            if status in {"complete", "completed", "done", "success", "succeeded"}:
                url = _download_url(data)
                if url:
                    return url
                raise MarqExportError("completed Marq export omitted its download URL")
            if status in {"error", "failed", "failure", "cancelled", "canceled"}:
                raise MarqExportError(f"Marq export job failed with status {status!r}")
            if time.monotonic() >= deadline:
                raise MarqExportError(
                    f"Marq export job did not finish within {self.poll_timeout:.0f} seconds"
                )
            remaining = max(0.0, deadline - time.monotonic())
            self.sleep(min(delay, remaining))
            delay = min(delay * 2, self.max_poll_interval)

    def download_pdf(self, url: str, dest: Path) -> Path:
        """Download an exported PDF enforcing HTTPS and the 25 MiB size cap.

        Redirects are followed manually so a downgrade to plain HTTP is rejected
        rather than silently followed.
        """

        def validated_url(value: str) -> str:
            try:
                parts = urlsplit(value)
            except ValueError as exc:
                raise MarqExportError("Marq export download URL is invalid") from exc
            if parts.scheme != "https" or not parts.netloc:
                raise MarqExportError("Marq export download URL must use https")
            return value

        current = validated_url(url)
        self._ensure_token()
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            for _redirects in range(6):
                redirect_to: str | None = None
                with self._client.stream("GET", current, follow_redirects=False) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise MarqExportError("Marq PDF download redirect omitted its location")
                        redirect_to = validated_url(urljoin(current, location))
                    else:
                        if response.status_code >= 400:
                            raise MarqExportError(
                                f"Marq PDF download failed with HTTP {response.status_code}"
                            )
                        length = response.headers.get("content-length")
                        try:
                            declared = int(length) if length else 0
                        except ValueError:
                            declared = 0
                        if declared > MAX_PDF_BYTES:
                            raise MarqExportError("Marq PDF exceeds the 25 MiB size limit")
                        written = 0
                        with dest.open("wb") as output:
                            for chunk in response.iter_bytes():
                                written += len(chunk)
                                if written > MAX_PDF_BYTES:
                                    raise MarqExportError("Marq PDF exceeds the 25 MiB size limit")
                                output.write(chunk)
                        return dest
                assert redirect_to is not None
                current = redirect_to
            raise MarqExportError("Marq PDF download redirected too many times")
        except httpx.HTTPError as exc:
            dest.unlink(missing_ok=True)
            raise MarqExportError(f"could not download the Marq PDF: {exc}") from exc
        except MarqExportError:
            dest.unlink(missing_ok=True)
            raise

    def export_pdf(self, project_id: str, dest: Path, *, dpi: str = "150") -> Path:
        job_id = self.create_export_job(project_id, dpi=dpi)
        url = self.wait_for_export(job_id)
        return self.download_pdf(url, dest)
