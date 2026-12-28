"""Админ: запрещённые для регистрации email-домены (/api/v1/admin/settings/email-domains)."""

from __future__ import annotations

import csv
import io
import re
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_banned_domains_mngr
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from models.banned_email_domains import (
    KIND_BLOCKED,
    BannedEmailDomainModel,
    BannedEmailDomainsMngr,
)
from models.user import UserModel
from schemas.banned_email_domains import (
    BannedEmailDomain,
    BannedEmailDomainBulkDeleteRequest,
    BannedEmailDomainCreate,
    BannedEmailDomainImportItem,
    BannedEmailDomainImportPreview,
    BannedEmailDomainsBulkRequest,
    EmailDomainsModeIn,
    EmailDomainsModeOut,
)
from schemas.page import Page
from services.audit import audit
from services.email_domains import (
    EMAIL_DOMAIN_MODE_KEY,
    get_email_domain_mode,
    kind_for_mode,
    normalize_mode,
)
from utils.pagination import PageParams, apply_sort, page_params, paginate_search, q_param, sort_param

router = APIRouter()
_SORT_FIELDS = {"domain", "created_at"}
_DOMAIN_RE = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
_MAX_REMOTE_BYTES = 3_000_000
_MAX_REMOTE_LINES = 200_000
_REMOTE_HOST = "raw.githubusercontent.com"


def _normalize_domain(value: str) -> str | None:
    domain = value.strip().lower().rstrip(".")
    return domain if _DOMAIN_RE.fullmatch(domain) else None


def _parse_domains(raw_text: str) -> list[tuple[int, str, str | None]]:
    rows: list[tuple[int, str, str | None]] = []
    for line_number, row in enumerate(csv.reader(io.StringIO(raw_text)), start=1):
        if not row or not any(cell.strip() for cell in row):
            continue
        value = row[0].strip()
        reason = row[1].strip() or None if len(row) > 1 else None
        rows.append((line_number, value, reason))
    return rows


async def _preview(
    raw_text: str, session: AsyncSession, *, kind: str = KIND_BLOCKED
) -> BannedEmailDomainImportPreview:
    parsed = _parse_domains(raw_text)
    existing = set(
        await session.scalars(
            select(BannedEmailDomainModel.domain).where(
                BannedEmailDomainModel.kind == kind
            )
        )
    )
    seen: set[str] = set()
    items: list[BannedEmailDomainImportItem] = []
    counts = {"new": 0, "existing": 0, "duplicate": 0, "invalid": 0}
    for line, value, row_reason in parsed:
        domain = _normalize_domain(value)
        if domain is None:
            item = BannedEmailDomainImportItem(
                line=line, value=value, status="invalid", reason="invalid domain"
            )
        elif domain in seen:
            item = BannedEmailDomainImportItem(
                line=line, value=value, domain=domain, status="duplicate"
            )
        elif domain in existing:
            seen.add(domain)
            item = BannedEmailDomainImportItem(
                line=line, value=value, domain=domain, status="existing"
            )
        else:
            seen.add(domain)
            item = BannedEmailDomainImportItem(
                line=line, value=value, domain=domain, status="new", reason=row_reason
            )
        counts[item.status] += 1
        items.append(item)
    return BannedEmailDomainImportPreview(
        items=items,
        new_count=counts["new"],
        existing_count=counts["existing"],
        duplicate_count=counts["duplicate"],
        invalid_count=counts["invalid"],
    )


async def _load_bulk_text(body: BannedEmailDomainsBulkRequest) -> str:
    if body.raw_text.strip() and body.source_url:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "provide either raw_text or source_url, not both",
        )
    if body.raw_text.strip():
        return body.raw_text
    if not body.source_url:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "raw_text or source_url is required")

    parsed = urlparse(body.source_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.hostname.lower() != _REMOTE_HOST:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"source_url must use https://{_REMOTE_HOST}",
        )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            follow_redirects=False,
            headers={"User-Agent": "SaviorBill admin domain importer"},
        ) as client:
            async with client.stream("GET", body.source_url) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"text/plain", "text/csv", "application/octet-stream"}:
                    raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source file must be plain text or CSV")
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > _MAX_REMOTE_BYTES:
                    raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "source file is too large")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > _MAX_REMOTE_BYTES:
                        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "source file is too large")
                    chunks.append(chunk)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"source file could not be fetched: {exc}") from exc
    try:
        text = b"".join(chunks).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source file must be UTF-8 text") from exc
    if "\x00" in text or len(text.splitlines()) > _MAX_REMOTE_LINES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "source file contains invalid content")
    return text


@router.get(
    "/mode",
    response_model=EmailDomainsModeOut,
    dependencies=[Depends(require_perm("settings.email_domains.read"))],
    summary="Get email domain mode",
)
async def get_email_domains_mode(
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> EmailDomainsModeOut:
    return EmailDomainsModeOut(mode=await get_email_domain_mode(settings))


@router.put(
    "/mode",
    response_model=EmailDomainsModeOut,
    summary="Set email domain mode",
)
async def set_email_domains_mode(
    body: EmailDomainsModeIn,
    request: Request,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    acc: UserModel = Depends(require_perm("settings.email_domains.edit")),
) -> EmailDomainsModeOut:
    mode = normalize_mode(body.mode)
    await settings.set(EMAIL_DOMAIN_MODE_KEY, mode)
    await audit(
        settings.s,
        action="email_domain.mode_update",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="email_domain",
        target_id=None,
        ip=request.client.host if request.client else None,
        meta={"mode": mode},
    )
    await settings.s.commit()
    return EmailDomainsModeOut(mode=mode)


@router.get(
    "",
    response_model=Page[BannedEmailDomain],
    dependencies=[Depends(require_perm("settings.email_domains.read"))],
    summary="List email domains for current mode",
)
async def list_banned_domains(
    pp: PageParams = Depends(page_params),
    q: str | None = Depends(q_param),
    sort: str | None = Depends(sort_param),
    session: AsyncSession = Depends(get_db_session),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> Page[BannedEmailDomain]:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    stmt = select(BannedEmailDomainModel).where(BannedEmailDomainModel.kind == kind)
    stmt = apply_sort(
        stmt,
        BannedEmailDomainModel,
        sort,
        _SORT_FIELDS,
    )
    if sort is None:
        stmt = stmt.order_by(BannedEmailDomainModel.domain)
    items, total, has_more = await paginate_search(
        session,
        stmt,
        BannedEmailDomainModel,
        BannedEmailDomain.from_model,
        limit=pp.limit,
        offset=pp.offset,
        q=q,
        search_fields=("domain", "reason"),
    )
    return Page(
        items=items,
        total=total,
        limit=pp.limit,
        offset=pp.offset,
        has_more=has_more,
    )


@router.post(
    "",
    response_model=BannedEmailDomain,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_perm("settings.email_domains.edit"))],
    summary="Ban an email domain",
    description="Registration attempts with an email on this domain will be rejected.",
)
async def add_banned_domain(
    body: BannedEmailDomainCreate,
    mngr: BannedEmailDomainsMngr = Depends(get_banned_domains_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> BannedEmailDomain:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    row = await mngr.add(body.domain, body.reason, kind=kind)
    await mngr.s.commit()
    return BannedEmailDomain.from_model(row)


@router.post(
    "/bulk/preview",
    response_model=BannedEmailDomainImportPreview,
    dependencies=[Depends(require_perm("settings.email_domains.edit"))],
    summary="Preview bulk email-domain import",
)
async def preview_banned_domains(
    body: BannedEmailDomainsBulkRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> BannedEmailDomainImportPreview:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    return await _preview(await _load_bulk_text(body), session, kind=kind)


@router.post(
    "/bulk",
    response_model=BannedEmailDomainImportPreview,
    status_code=status.HTTP_201_CREATED,
    summary="Import email domains in bulk",
)
async def import_banned_domains(
    body: BannedEmailDomainsBulkRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    mngr: BannedEmailDomainsMngr = Depends(get_banned_domains_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    acc: UserModel = Depends(require_perm("settings.email_domains.edit")),
) -> BannedEmailDomainImportPreview:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    preview = await _preview(await _load_bulk_text(body), session, kind=kind)
    for item in preview.items:
        if item.status != "new" or item.domain is None:
            continue
        await mngr.add(item.domain, item.reason or body.reason, kind=kind)
    await audit(
        session,
        action="email_domain.bulk_import",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="email_domain",
        target_id=None,
        ip=request.client.host if request.client else None,
        meta={
            "kind": kind,
            "new": preview.new_count,
            "existing": preview.existing_count,
            "duplicate": preview.duplicate_count,
            "invalid": preview.invalid_count,
        },
    )
    await session.commit()
    return preview


@router.delete(
    "/{domain}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_perm("settings.email_domains.edit"))],
    summary="Unban an email domain",
)
async def remove_banned_domain(
    domain: str,
    mngr: BannedEmailDomainsMngr = Depends(get_banned_domains_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> None:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    ok = await mngr.remove(domain, kind=kind)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "domain not found")
    await mngr.s.commit()


@router.post(
    "/bulk/delete",
    response_model=dict[str, int],
    summary="Remove email domains in bulk",
)
async def remove_banned_domains(
    body: BannedEmailDomainBulkDeleteRequest,
    request: Request,
    mngr: BannedEmailDomainsMngr = Depends(get_banned_domains_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    acc: UserModel = Depends(require_perm("settings.email_domains.edit")),
) -> dict[str, int]:
    kind = kind_for_mode(await get_email_domain_mode(settings))
    normalized = {_normalize_domain(value) for value in body.domains}
    domains = {value for value in normalized if value is not None}
    removed = 0
    for domain in domains:
        if await mngr.remove(domain, kind=kind):
            removed += 1
    await audit(
        mngr.s,
        action="email_domain.bulk_delete",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="email_domain",
        target_id=None,
        ip=request.client.host if request.client else None,
        meta={"kind": kind, "requested": len(body.domains), "removed": removed},
    )
    await mngr.s.commit()
    return {"requested": len(body.domains), "removed": removed}


__all__ = ["router"]
