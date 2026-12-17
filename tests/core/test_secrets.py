# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for AES-256-GCM secret encryption, key rotation, AAD binding, and dbsecret refs."""

from pathlib import Path

import pytest

from georg.core.errors import ConfigError
from georg.core.secrets import (
    FORMAT_VERSION,
    SECRETS_KEY_ENV,
    SECRETS_KEY_FILE_ENV,
    SecretBox,
    db_secret_ref,
    generate_key,
    load_secret_box,
    parse_db_secret_ref,
    parse_keys,
    resolve_with,
)


def test_encrypt_decrypt_round_trip_with_format_version_and_random_nonce() -> None:
    box = SecretBox.from_raw(generate_key())
    ct1 = box.encrypt({"key": "super-secret"}, module_config_id=7, version_number=1)
    ct2 = box.encrypt({"key": "super-secret"}, module_config_id=7, version_number=1)
    assert ct1 is not None and ct2 is not None
    assert ct1[0] == FORMAT_VERSION
    assert ct1 != ct2  # random 96-bit nonce
    assert box.decrypt(ct1, module_config_id=7, version_number=1) == {"key": "super-secret"}
    assert box.decrypt(ct2, module_config_id=7, version_number=1) == {"key": "super-secret"}


def test_empty_secrets_returns_none() -> None:
    box = SecretBox.from_raw(generate_key())
    assert box.encrypt({}, module_config_id=1, version_number=1) is None


def test_aad_binds_ciphertext_to_module_and_version() -> None:
    box = SecretBox.from_raw(generate_key())
    ct = box.encrypt({"password": "pw"}, module_config_id=3, version_number=2)
    assert ct is not None
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt(ct, module_config_id=3, version_number=3)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt(ct, module_config_id=4, version_number=2)


def test_key_list_rotation_encrypts_with_first_and_decrypts_with_any() -> None:
    old_key = generate_key()
    new_key = generate_key()
    old_box = SecretBox.from_raw(old_key)
    rotated_box = SecretBox.from_raw(f"{new_key}, {old_key}")
    new_only_box = SecretBox.from_raw(new_key)

    old_ct = old_box.encrypt({"key": "legacy"}, module_config_id=1, version_number=1)
    assert old_ct is not None
    assert rotated_box.decrypt(old_ct, module_config_id=1, version_number=1) == {"key": "legacy"}

    new_ct = rotated_box.encrypt({"key": "fresh"}, module_config_id=1, version_number=2)
    assert new_ct is not None
    assert new_only_box.decrypt(new_ct, module_config_id=1, version_number=2) == {"key": "fresh"}
    with pytest.raises(ConfigError):
        old_box.decrypt(new_ct, module_config_id=1, version_number=2)


def test_corrupt_or_bad_version_ciphertext_rejected() -> None:
    box = SecretBox.from_raw(generate_key())
    ct = box.encrypt({"k": "v"}, module_config_id=1, version_number=1)
    assert ct is not None
    with pytest.raises(ConfigError, match="unsupported"):
        box.decrypt(bytes([0x02]) + ct[1:], module_config_id=1, version_number=1)
    with pytest.raises(ConfigError, match="truncated"):
        box.decrypt(b"\x01short", module_config_id=1, version_number=1)
    tampered = bytearray(ct)
    tampered[-1] ^= 0xFF
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt(bytes(tampered), module_config_id=1, version_number=1)


def test_load_secret_box_from_env_and_file(tmp_path: Path) -> None:
    assert load_secret_box({}) is None

    k = generate_key()
    box = load_secret_box({SECRETS_KEY_ENV: k})
    assert box is not None

    key_file = tmp_path / "secrets.key"
    key_file.write_text(f"{k}\n", encoding="utf-8")
    box2 = load_secret_box({SECRETS_KEY_FILE_ENV: str(key_file)})
    assert box2 is not None

    with pytest.raises(ConfigError, match="cannot read"):
        load_secret_box({SECRETS_KEY_FILE_ENV: str(tmp_path / "missing.key")})
    with pytest.raises(ConfigError):
        parse_keys("not-a-valid-key")


def test_db_secret_ref_round_trip_and_resolve_with(monkeypatch: pytest.MonkeyPatch) -> None:
    ref = db_secret_ref(42, "credentials_json")
    assert ref == "dbsecret:42:credentials_json"
    assert parse_db_secret_ref(ref) == (42, "credentials_json")
    assert parse_db_secret_ref("env:FOO") is None
    with pytest.raises(ConfigError, match="malformed"):
        parse_db_secret_ref("dbsecret:bad:field")

    monkeypatch.setenv("TEST_PLAIN_SECRET", "from-env")
    assert resolve_with("env:TEST_PLAIN_SECRET") == "from-env"
    assert resolve_with("literal") == "literal"
    with pytest.raises(ConfigError, match="cannot resolve database secret"):
        resolve_with(ref)
    assert resolve_with(ref, lambda v: f"resolved({v})") == f"resolved({ref})"
