"""Диагностические дампы Lua-скриптов (формат A)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, JSON, String, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now


class LuaDiagnosticModel(Base):
    """Метаданные сохранённого дампа; сам JSON лежит в приватном каталоге."""

    __tablename__ = "lua_diagnostics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        index=True,
        nullable=False,
    )
    script_id: Mapped[int | None] = mapped_column(
        ForeignKey("lua_scripts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    script_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="error")
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    peak_memory_kb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)


__all__ = ["LuaDiagnosticModel"]
