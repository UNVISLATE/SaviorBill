"""DI для загрузки медиа: хранилище и менеджер записей."""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.db import get_db_session
from models.system_media import SystemMediaMngr
from models.worker_jobs import WorkerJobsMngr
from core.config import AppConfig
from utils.storage import StorageSvc


async def get_storage_svc(request: Request) -> StorageSvc:
    cfg: AppConfig = request.app.state.settings
    return StorageSvc(cfg)


async def get_media_mngr(
    session: AsyncSession = Depends(get_db_session),
) -> SystemMediaMngr:
    return SystemMediaMngr(session)


async def get_worker_jobs_mngr(
    session: AsyncSession = Depends(get_db_session),
) -> WorkerJobsMngr:
    return WorkerJobsMngr(session)


__all__ = ["get_storage_svc", "get_media_mngr", "get_worker_jobs_mngr"]
