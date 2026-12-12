"""Операционная очередь админки: платежи, возвраты, услуги, ключи."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    func,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now

_ACTIVE = ("open", "in_progress")


class AdminTaskModel(Base):
    """Задача, которую должен разобрать админ с нужным правом."""

    __tablename__ = "admin_tasks"
    __table_args__ = (
        Index(
            "uq_admin_tasks_active_dedup",
            "dedup_key",
            unique=True,
            postgresql_where=text("status IN ('open', 'in_progress')"),
            sqlite_where=text("status IN ('open', 'in_progress')"),
        ),
        Index("ix_admin_tasks_status_type", "status", "task_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )

    dedup_key: Mapped[str] = mapped_column(String(160), nullable=False)
    task_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(16), default="open", server_default="open", nullable=False, index=True
    )
    severity: Mapped[str] = mapped_column(
        String(16), default="warning", server_default="warning", nullable=False
    )
    ref_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    required_perm: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    resolved_by: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolution: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class AdminTasksMngr:
    """Создание и закрытие операционных задач."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    @staticmethod
    def _dedup(task_type: str, ref_type: str | None, ref_id: int | None) -> str:
        return f"{task_type}:{ref_type or '-'}:{ref_id if ref_id is not None else '-'}"

    async def open(
        self,
        *,
        task_type: str,
        ref_type: str | None = None,
        ref_id: int | None = None,
        payload: dict | None = None,
        severity: str = "warning",
        required_perm: str | None = None,
        last_error: str | None = None,
    ) -> AdminTaskModel:
        dedup_key = self._dedup(task_type, ref_type, ref_id)
        existing = await self.s.scalar(
            select(AdminTaskModel)
            .where(
                AdminTaskModel.dedup_key == dedup_key,
                AdminTaskModel.status.in_(_ACTIVE),
            )
            .limit(1)
        )
        if existing is not None:
            existing.payload = payload or existing.payload
            existing.severity = severity
            existing.required_perm = required_perm
            existing.last_error = last_error
            existing.updated_at = utc_now()
            await self.s.flush()
            return existing

        task = AdminTaskModel(
            dedup_key=dedup_key,
            task_type=task_type,
            ref_type=ref_type,
            ref_id=ref_id,
            payload=payload or {},
            severity=severity,
            required_perm=required_perm,
            last_error=last_error,
        )
        self.s.add(task)
        await self.s.flush()
        return task

    async def by_id(self, task_id: int) -> AdminTaskModel | None:
        return await self.s.get(AdminTaskModel, task_id)

    async def list(
        self,
        *,
        statuses: tuple[str, ...] = _ACTIVE,
        task_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AdminTaskModel]:
        stmt = (
            select(AdminTaskModel)
            .where(AdminTaskModel.status.in_(statuses))
            .order_by(AdminTaskModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        if task_type:
            stmt = stmt.where(AdminTaskModel.task_type == task_type)
        rows = await self.s.scalars(stmt)
        return list(rows)

    async def resolve(
        self,
        task: AdminTaskModel,
        *,
        actor_id: int,
        resolution: str,
        notes: str | None = None,
    ) -> AdminTaskModel:
        task.status = "resolved"
        task.resolution = resolution
        task.notes = notes
        task.resolved_by = actor_id
        task.resolved_at = utc_now()
        await self.s.flush()
        return task

    async def ignore(
        self,
        task: AdminTaskModel,
        *,
        actor_id: int,
        notes: str | None = None,
    ) -> AdminTaskModel:
        task.status = "ignored"
        task.resolution = "ignored"
        task.notes = notes
        task.resolved_by = actor_id
        task.resolved_at = utc_now()
        await self.s.flush()
        return task


__all__ = ["AdminTaskModel", "AdminTasksMngr"]
