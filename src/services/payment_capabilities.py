"""Возможности платёжных провайдеров, нужные админскому UI."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from enums import PayAction
from models.payment_providers import PaymentProvidersModel
from models.system_scripts import SystemScriptsModel


async def check_available_by_provider(
    session: AsyncSession, providers: Iterable[str]
) -> dict[str, bool]:
    """Вернуть ``{slug: bool}``: объявлено ли у активного скрипта действие check."""
    slugs = {slug for slug in providers if slug}
    if not slugs:
        return {}
    rows = list(
        await session.scalars(
            select(PaymentProvidersModel).where(
                PaymentProvidersModel.slug.in_(slugs)
            )
        )
    )
    script_ids = {row.script_id for row in rows if row.script_id}
    scripts = (
        {
            script.id: script
            for script in (
                await session.scalars(
                    select(SystemScriptsModel).where(
                        SystemScriptsModel.id.in_(script_ids)
                    )
                )
            ).all()
        }
        if script_ids
        else {}
    )
    out: dict[str, bool] = {}
    for provider in rows:
        script = scripts.get(provider.script_id) if provider.script_id else None
        if script is None or not script.is_active:
            out[provider.slug] = False
            continue
        actions = script.actions or []
        out[provider.slug] = not actions or PayAction.CHECK in actions
    return out


__all__ = ["check_available_by_provider"]
