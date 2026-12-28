"""Tests for blacklist/whitelist email domain policy."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from models.banned_email_domains import BannedEmailDomainsMngr
from services.email_domains import (
    MODE_BLACKLIST,
    MODE_WHITELIST,
    ensure_email_domain_allowed,
    kind_for_mode,
    normalize_mode,
)

pytestmark = pytest.mark.unit


def _settings(mode: str):
    return SimpleNamespace(get=AsyncMock(return_value=mode))


def test_normalize_mode_defaults_to_blacklist():
    assert normalize_mode(None) == MODE_BLACKLIST
    assert normalize_mode("") == MODE_BLACKLIST
    assert normalize_mode("  WHITELIST ") == MODE_WHITELIST
    assert kind_for_mode("whitelist") == "allowed"
    assert kind_for_mode("blacklist") == "blocked"


def test_candidate_domains_keep_label_boundaries():
    assert BannedEmailDomainsMngr._candidate_domains("mail.example.com") == [
        "mail.example.com",
        "example.com",
        "com",
    ]
    assert "badexample.com" not in BannedEmailDomainsMngr._candidate_domains(
        "mail.example.com"
    )


@pytest.mark.asyncio
async def test_blacklist_mode_rejects_banned_domain():
    mngr = SimpleNamespace(is_banned=AsyncMock(return_value=True), is_allowed=AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await ensure_email_domain_allowed(
            mngr, _settings("blacklist"), "a@spam.test", detail="not allowed"
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "email_domain_not_allowed"
    mngr.is_allowed.assert_not_called()


@pytest.mark.asyncio
async def test_whitelist_mode_requires_allowed_domain():
    mngr = SimpleNamespace(is_banned=AsyncMock(return_value=True), is_allowed=AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as exc:
        await ensure_email_domain_allowed(
            mngr, _settings("whitelist"), "a@other.test", detail="not allowed"
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "email_domain_not_allowed"
    mngr.is_banned.assert_not_called()

    mngr.is_allowed = AsyncMock(return_value=True)
    await ensure_email_domain_allowed(
        mngr, _settings("whitelist"), "a@mail.example.com", detail="not allowed"
    )
    mngr.is_allowed.assert_awaited_once_with("a@mail.example.com")


@pytest.mark.asyncio
async def test_missing_settings_falls_back_to_blacklist():
    mngr = SimpleNamespace(is_banned=AsyncMock(return_value=False), is_allowed=AsyncMock(return_value=False))
    await ensure_email_domain_allowed(mngr, None, "a@example.com", detail="not allowed")
    mngr.is_banned.assert_awaited_once_with("a@example.com")
