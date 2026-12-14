"""Durable idempotency-key claim helpers for create endpoints."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.idempotency import IdempotencyKeyModel
from utils.datetime_utils import utc_now


async def claim_idempotency_key(
    session: AsyncSession,
    *,
    account_id: int,
    scope: str,
    key: str,
    request_hash: str,
    ttl_sec: int,
) -> tuple[IdempotencyKeyModel | None, IdempotencyKeyModel | None]:
    """Reserve a key or return the committed existing row.

    The insert and the order/outbox must live in the same transaction. If two
    requests race, PostgreSQL blocks the second insert on the unique index until
    the first commits; the loser then reads the winner's response.
    """
    now = utc_now()
    expires_at = now + timedelta(seconds=max(60, int(ttl_sec)))
    bind = session.get_bind()
    is_postgres = bind is not None and bind.dialect.name == "postgresql"

    for _ in range(2):
        if is_postgres:
            stmt = (
                pg_insert(IdempotencyKeyModel)
                .values(
                    account_id=account_id,
                    scope=scope,
                    key=key,
                    request_hash=request_hash,
                    expires_at=expires_at,
                    created_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=["account_id", "scope", "key"]
                )
                .returning(IdempotencyKeyModel.id)
            )
            new_id = await session.scalar(stmt)
            if new_id is not None:
                row = await session.get(IdempotencyKeyModel, int(new_id))
                return row, None
        else:
            existing = await session.scalar(
                select(IdempotencyKeyModel).where(
                    IdempotencyKeyModel.account_id == account_id,
                    IdempotencyKeyModel.scope == scope,
                    IdempotencyKeyModel.key == key,
                )
            )
            if existing is None:
                row = IdempotencyKeyModel(
                    account_id=account_id,
                    scope=scope,
                    key=key,
                    request_hash=request_hash,
                    expires_at=expires_at,
                    created_at=now,
                )
                session.add(row)
                await session.flush()
                return row, None

        existing = await session.scalar(
            select(IdempotencyKeyModel).where(
                IdempotencyKeyModel.account_id == account_id,
                IdempotencyKeyModel.scope == scope,
                IdempotencyKeyModel.key == key,
            )
        )
        if existing is None:
            continue
        if existing.expires_at <= now:
            await session.delete(existing)
            await session.flush()
            continue
        return None, existing

    return None, None


__all__ = ["claim_idempotency_key"]
