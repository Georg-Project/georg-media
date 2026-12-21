# SPDX-License-Identifier: AGPL-3.0-only
"""Web-form hardening for ``env:NAME`` secret references.

In hosted and multi-church deployments a web admin must not be able to reference
arbitrary server environment variables: typing ``env:NAME`` into a secret field and
pointing the configuration at an attacker-controlled host would exfiltrate the
server's environment. ``env:NAME`` references remain fully supported when seeded
from ``georg.toml`` (headless/IaC self-hosted operators); the web UI only ever
accepts literal secret values, which are stored encrypted under ``GEORG_SECRETS_KEY``.
"""

from urllib.parse import urlsplit

from georg.core.config import SECRET_PREFIX

ENV_REF_FORM_ERROR: str = (
    "Environment-variable references (env:NAME) cannot be entered through the web UI: "
    "in hosted deployments they would expose server environment secrets. Configure "
    "them in georg.toml on the server instead, or enter the secret value directly here."
)

HOST_SWAP_ERROR: str = (
    "The stored secret is never sent to a different host. Enter the secret value "
    "directly when changing the target host or endpoint."
)


def is_env_ref_input(raw: str) -> bool:
    """True when a web form input tries to reference a server environment variable."""
    return raw.strip().lower().startswith(SECRET_PREFIX)


def url_host_key(url: str) -> str:
    """Canonical scheme://host[:port] identity for comparing secret targets."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = parts.hostname.lower() if parts.hostname else ""
    if scheme not in ("http", "https") or not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and port != default_port:
        host += f":{port}"
    return f"{scheme}://{host}"
