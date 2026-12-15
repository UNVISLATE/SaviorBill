"""DI для каталога: услуги, каталоги и Lua-скрипты."""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.db import get_db_session
from dependencies.sec import get_secbox, make_secbox
from models.service import ServiceMngr
from models.service_attachment import ServiceAttachmentMngr
from models.service_catalogs import ServiceCatalogsMngr
from models.service_keys import ServiceKeysMngr
from models.system_scripts import SystemScriptsMngr
from core.config import AppConfig
from security.sec.box import SecBox
from utils.storage import StorageSvc


def _scripts_dir(request: Request) -> str:
    cfg: AppConfig = request.app.state.settings
    return cfg.LUA_SCRIPTS_DIR


async def get_service_mngr(session: AsyncSession = Depends(get_db_session)) -> ServiceMngr:
    return ServiceMngr(session)


async def get_attachment_mngr(
    session: AsyncSession = Depends(get_db_session),
) -> ServiceAttachmentMngr:
    return ServiceAttachmentMngr(session)


async def get_catalog_mngr(
    session: AsyncSession = Depends(get_db_session),
) -> ServiceCatalogsMngr:
    return ServiceCatalogsMngr(session)


async def get_servicekeys_mngr(
    session: AsyncSession = Depends(get_db_session),
    box: SecBox = Depends(get_secbox),
) -> ServiceKeysMngr:
    return ServiceKeysMngr(session, box)


async def get_script_mngr(
    request: Request, session: AsyncSession = Depends(get_db_session)
) -> SystemScriptsMngr:
    return SystemScriptsMngr(session, _scripts_dir(request))


async def get_storage(request: Request) -> StorageSvc:
    return StorageSvc(request.app.state.settings)


__all__ = [
    "ServiceMngr",
    "ServiceAttachmentMngr",
    "ServiceCatalogsMngr",
    "ServiceKeysMngr",
    "SystemScriptsMngr",
    "get_service_mngr",
    "get_attachment_mngr",
    "get_catalog_mngr",
    "get_servicekeys_mngr",
    "get_script_mngr",
    "get_storage",
]
