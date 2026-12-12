"""Юнит-тесты одноразового legacy-переноса секретов."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bootstrap.legacy import (
    LEGACY_CHECKSUM,
    LEGACY_NAME,
    SECRET_COLUMNS,
    LegacyShapeError,
    _classify,
    run,
)
from core.config import AppConfig

pytestmark = pytest.mark.unit


def test_secret_columns_cover_all_known_encrypted_fields():
    names = {(c.table, c.column) for c in SECRET_COLUMNS}
    assert ("digi_keys", "value") in names
    assert ("settings", "value") in names
    assert ("pay_providers", "secrets_enc") in names
    assert ("oauth_cfg", "secrets_enc") in names
    assert ("fx_sources", "api_key_enc") in names
    assert ("accounts", "totp_secret") in names


def test_classify_current_legacy_and_plaintext():
    assert _classify("enc:v1:abc") == "current"
    assert _classify("enc:abc") == "legacy_enc"
    assert _classify("raw-secret") == "plaintext"


def test_classify_unknown_envelope_version_fails_closed():
    with pytest.raises(LegacyShapeError):
        _classify("enc:v2:abc")


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class _BeginCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, checksum):
        self.scalar = AsyncMock(side_effect=["bootstrap_migrations", checksum])
        self.execute = AsyncMock()

    def begin(self):
        return _BeginCtx()


def _sm(session):
    return lambda: _SessionCtx(session)


@pytest.mark.asyncio
async def test_run_applies_and_writes_marker(monkeypatch):
    session = _FakeSession(checksum=None)
    monkeypatch.setattr(
        "bootstrap.legacy._collect",
        AsyncMock(return_value=({"service_keys": 1}, [
            ("service_keys", "7", "value", "enc:v1:new")
        ])),
    )

    result = await run(AppConfig(), _sm(session), dry_run=False)

    assert result["status"] == "applied"
    assert result["rows"] == 1
    marker = [
        call for call in session.execute.await_args_list
        if "INSERT INTO bootstrap_migrations" in str(call.args[0])
    ]
    assert marker and marker[0].args[1]["checksum"] == LEGACY_CHECKSUM


@pytest.mark.asyncio
async def test_run_skips_when_marker_matches(monkeypatch):
    session = _FakeSession(checksum=LEGACY_CHECKSUM)
    collect = AsyncMock()
    monkeypatch.setattr("bootstrap.legacy._collect", collect)

    result = await run(AppConfig(), _sm(session), dry_run=False)

    assert result == {"status": "skipped", "name": LEGACY_NAME}
    collect.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_refuses_changed_checksum(monkeypatch):
    session = _FakeSession(checksum="other")

    with pytest.raises(RuntimeError):
        await run(AppConfig(), _sm(session), dry_run=False)


@pytest.mark.asyncio
async def test_dry_run_does_not_write_rows_or_marker(monkeypatch):
    session = _FakeSession(checksum=None)
    monkeypatch.setattr(
        "bootstrap.legacy._collect",
        AsyncMock(return_value=({"settings": 1}, [
            ("settings", "smtp.pass", "value", "enc:v1:new")
        ])),
    )

    result = await run(AppConfig(), _sm(session), dry_run=True)

    assert result["status"] == "dry-run"
    assert result["rows"] == 1
    assert not any(
        "UPDATE" in str(call.args[0]) or "INSERT INTO bootstrap_migrations" in str(call.args[0])
        for call in session.execute.await_args_list
    )
