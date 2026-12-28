"""Сборка пользовательского роутера (/api/v1/user)."""

from fastapi import APIRouter

from .events import router as events_router
from .gdpr import router as gdpr_router
from .idempotency import router as idempotency_router
from .me import router as me_router
from .media import router as media_router
from .oauth import router as oauth_router
from .notifications import router as notifications_router
from .operations import router as operations_router
from .purchases import router as purchases_router
from .services import router as services_router
from .sessions import router as sessions_router
from .twofa import router as twofa_router
from .verify import router as verify_router

router = APIRouter(prefix="/api/v1/user", tags=["user"])
router.include_router(me_router)
router.include_router(events_router)
router.include_router(twofa_router)
router.include_router(media_router)
router.include_router(services_router)
router.include_router(sessions_router)
router.include_router(purchases_router)
router.include_router(operations_router)
router.include_router(idempotency_router)
router.include_router(oauth_router)
router.include_router(verify_router)
router.include_router(notifications_router)
router.include_router(gdpr_router)

__all__ = ["router"]
