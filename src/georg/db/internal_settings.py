# SPDX-License-Identifier: AGPL-3.0-only
"""Reserved non-configuration keys stored in the generic settings table."""

SERVICE_SHARE_SETTING_PREFIX = "service_share:"


def is_internal_setting_key(key: str) -> bool:
    """Whether a settings-table key is operational state, not a config override."""
    return key.startswith(SERVICE_SHARE_SETTING_PREFIX)
