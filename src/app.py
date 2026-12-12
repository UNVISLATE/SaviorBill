import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import RedirectResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from lifespan import lifespan
from core.config import AppConfig, APP_NAME, APP_VERSION
from api.docs import router as docs_router
from api.health import router as health_router
from middleware.request_tracker import RequestTrackerMiddleware
from security.csrf import CookieCSRFMiddleware
from telemetry.otel import install_access_log_filter, setup_observability

settings = AppConfig()


logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
)
install_access_log_filter()


DESCRIPTION = (
    "**SaviorBill** is an event-driven billing service.\n\n"
    f"Media uploads, conversion, and file delivery are handled by **mediaworker**. "
    f"Its OpenAPI docs are available at [{settings.media_docs_url}]({settings.media_docs_url})."
    if settings.DOCS_ENABLED
    else "**SaviorBill** is an event-driven billing service."
)

TAGS_META = [
    {"name": "auth", "description": "Registration, login, JWT tokens, logout."},
    {"name": "oauth", "description": "Sign-in via external OAuth providers."},
    {"name": "catalog", "description": "Public service catalog and catalog tree."},
    {
        "name": "user",
        "description": "User profile, services, payments, and connections.",
    },
    {
        "name": "promocodes",
        "description": "Promo code redemption.",
    },
    {"name": "callback", "description": "Payment and OAuth callbacks."},
    {"name": "media", "description": "Media upload and processing status."},
    {"name": "admin: me", "description": "Current admin profile."},
    {"name": "admin: users", "description": "User list and editing."},
    {"name": "admin: roles", "description": "Roles and RBAC permissions."},
    {"name": "admin: services", "description": "Catalog service management."},
    {"name": "admin: catalogs", "description": "Service catalog management."},
    {"name": "admin: orders", "description": "Issued services and manual delivery."},
    {"name": "admin: operations", "description": "Operational review queue."},
    {"name": "admin: purchases", "description": "Payments and providers."},
    {"name": "admin: promo", "description": "Promo catalogs and code issuance."},
    {"name": "admin: oauth", "description": "OAuth provider management."},
    {"name": "admin: lua", "description": "Lua script upload and editing."},
    {"name": "admin: email", "description": "Email templates."},
    {
        "name": "admin: triggers",
        "description": "Triggers: event to action.",
    },
    {"name": "admin: audit", "description": "Financial and admin audit log."},
    {
        "name": "admin: tasks/media",
        "description": "Media task journal tail (mediaworker convert/preview/thumb).",
    },
    {
        "name": "admin: tasks/lua",
        "description": "LuaWorker task journal tail (sent/ok/error).",
    },
    {
        "name": "admin: analytics",
        "description": "Basic and advanced analytics.",
    },
]

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description=DESCRIPTION,
    openapi_tags=TAGS_META,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if settings.DOCS_ENABLED else None,
)

app.include_router(health_router, prefix="/api")
app.include_router(docs_router, prefix="/api")

if settings.DOCS_ENABLED:
    @app.get("/docs", include_in_schema=False)
    async def root_docs_redirect():
        return RedirectResponse(url="/api/docs", status_code=307)

    @app.get("/redoc", include_in_schema=False)
    async def root_redoc_redirect():
        return RedirectResponse(url="/api/redoc", status_code=307)

# Метрики Prometheus + трейсинг OpenTelemetry (по флагам METRICS_ENABLED/OTEL_ENABLED).
setup_observability(app, settings, APP_NAME, APP_VERSION)

if settings.cors_origins_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Сквозной трекер запросов (Ray ID), защита от атак и логирование ошибок.
app.add_middleware(RequestTrackerMiddleware)

# Defense-in-depth поверх SameSite=Strict на auth-cookie (см. security/csrf.py).
app.add_middleware(CookieCSRFMiddleware, cfg=settings)

# Доверять X-Forwarded-For/-Proto только если явно сконфигурирован список
# реверс-прокси — иначе `request.client.host` (реальный TCP-peer) остаётся
# единственным источником IP клиента (см. dependencies/ratelimit.py).
if settings.trusted_proxies_list:
    app.add_middleware(
        ProxyHeadersMiddleware, trusted_hosts=settings.trusted_proxies_list
    )

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=settings.HOST, port=settings.PORT)
