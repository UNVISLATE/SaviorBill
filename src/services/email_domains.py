"""Email domain access policy: blacklist or whitelist mode."""

from __future__ import annotations

from fastapi import HTTPException, status

from models.banned_email_domains import (
    KIND_ALLOWED,
    KIND_BLOCKED,
    BannedEmailDomainsMngr,
)

EMAIL_DOMAIN_MODE_KEY = "email_domains.mode"
MODE_BLACKLIST = "blacklist"
MODE_WHITELIST = "whitelist"


def normalize_mode(raw: str | None) -> str:
    return MODE_WHITELIST if str(raw or "").strip().lower() == MODE_WHITELIST else MODE_BLACKLIST


def kind_for_mode(mode: str) -> str:
    return KIND_ALLOWED if normalize_mode(mode) == MODE_WHITELIST else KIND_BLOCKED


async def get_email_domain_mode(settings) -> str:  # noqa: ANN001 - SystemSettingsMngr | mock
    if settings is None or not hasattr(settings, "get"):
        return MODE_BLACKLIST
    raw = await settings.get(EMAIL_DOMAIN_MODE_KEY, MODE_BLACKLIST)
    return normalize_mode(raw)


def email_domain_error(message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_400_BAD_REQUEST,
        detail={"code": "email_domain_not_allowed", "message": message},
    )


async def ensure_email_domain_allowed(
    mngr: BannedEmailDomainsMngr,
    settings,  # noqa: ANN001 - SystemSettingsMngr | mock
    email: str,
    *,
    detail: str,
) -> None:
    """Raise 400 if email domain is rejected by the active mode."""
    mode = await get_email_domain_mode(settings)
    if mode == MODE_WHITELIST:
        if not await mngr.is_allowed(email):
            raise email_domain_error(detail)
        return
    if await mngr.is_banned(email):
        raise email_domain_error(detail)


__all__ = [
    "EMAIL_DOMAIN_MODE_KEY",
    "MODE_BLACKLIST",
    "MODE_WHITELIST",
    "normalize_mode",
    "kind_for_mode",
    "get_email_domain_mode",
    "email_domain_error",
    "ensure_email_domain_allowed",
]
