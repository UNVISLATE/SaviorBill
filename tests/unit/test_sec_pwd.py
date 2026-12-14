"""Юнит-тесты безопасности паролей (argon2id)."""

import pytest

from security.sec.pwd import (
    argon2_concurrency,
    configure_argon2,
    hash_pass,
    needs_rehash,
    resolve_preset,
    verify_pass,
)

pytestmark = pytest.mark.unit


def test_hash_is_not_plaintext_and_salted():
    h1 = hash_pass("secret123")
    h2 = hash_pass("secret123")
    # Хэш не равен паролю и солится: два хэша одного пароля различаются.
    assert h1 != "secret123"
    assert h1 != h2
    assert h1.startswith("$argon2id$")


def test_verify_correct_and_wrong():
    h = hash_pass("correct horse")
    assert verify_pass(h, "correct horse") is True
    assert verify_pass(h, "wrong") is False


def test_verify_does_not_raise_on_garbage():
    # Кривой хэш не должен ронять приложение исключением.
    assert verify_pass("not-a-hash", "whatever") is False


def test_needs_rehash_false_for_fresh_hash():
    assert needs_rehash(hash_pass("x")) is False
    assert needs_rehash("garbage") is True


def test_presets_and_rehash_after_change():
    try:
        configure_argon2(preset="owasp", concurrency=1)
        old = hash_pass("secret")
        assert verify_pass(old, "secret") is True
        assert needs_rehash(old) is False
        configure_argon2(preset="heavy", concurrency=1)
        assert needs_rehash(old) is True
        assert verify_pass(old, "secret") is True
    finally:
        configure_argon2(preset="medium", concurrency=1)


def test_custom_requires_all_values():
    with pytest.raises(ValueError):
        resolve_preset("custom", memory_kib=32768)
    with pytest.raises(ValueError):
        resolve_preset(
            "custom", memory_kib=1024, time_cost=2, parallelism=2
        )


def test_auto_concurrency_respects_memory(monkeypatch):
    import security.sec.pwd as pwd

    try:
        monkeypatch.setattr(pwd, "effective_cpus", lambda: 8)
        monkeypatch.setattr(pwd, "_memory_limit_bytes", lambda: 200 * 1024 * 1024)
        configure_argon2(preset="heavy", concurrency="auto")
        assert 1 <= argon2_concurrency() <= 2
    finally:
        configure_argon2(preset="medium", concurrency=1)
