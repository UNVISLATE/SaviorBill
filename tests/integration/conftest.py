"""Фикстуры интеграционных тестов.

Тесты гоняются против ПОДНЯТОГО стека (Postgres + Valkey + LuaWorker + billing):
HTTP-вызовы идут на ``BASE_URL`` (контейнер billing), а сидинг данных — напрямую
в БД через async-движок SQLAlchemy. Поэтому раннер должен иметь сетевой доступ
и к billing, и к Postgres (см. deploy/test/docker-compose.yml).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

import httpx
import pytest
import pytest_asyncio
import valkey.asyncio as valkey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from core.config import AppConfig
from lua.bus import LuaBus, LuaError
from security.sec.box import SecBox
from security.sec.secrets.resolve import resolve_secrets

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
CALLBACK_SECRET = os.environ.get("PAY_CALLBACK_SECRET", "test-callback-secret")

T = TypeVar("T")


async def wait_until(
    factory: Callable[[], Awaitable[T]],
    predicate: Callable[[T], bool],
    *,
    timeout: float = 30.0,
    interval: float = 0.25,
) -> T:
    """Опрашивать ``factory`` пока ``predicate`` не станет истинным либо не выйдет время.

    Нужен для тестов против async-обработки (lua-воркер, billing-loop): на медленном
    CI терминальное состояние наступает не мгновенно, поэтому вместо единичной
    проверки статуса ждём его достижения.

    :arg factory: корутина-фабрика, дающая свежий результат на каждой итерации.
    :arg predicate: условие завершения ожидания над результатом factory.
    :arg timeout: предел ожидания в секундах.
    :arg interval: пауза между попытками в секундах.
    :return: последний результат factory, удовлетворивший predicate.
    :raises AssertionError: если за timeout условие не выполнено.
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    last: Any = None
    while True:
        last = await factory()
        if predicate(last):
            return last
        if loop.time() >= deadline:
            raise AssertionError(
                f"wait_until: условие не выполнено за {timeout}s (последнее={last!r})"
            )
        await asyncio.sleep(interval)


@pytest.fixture(scope="session")
def cfg() -> AppConfig:
    config = AppConfig()
    resolve_secrets(config)
    return config


@pytest_asyncio.fixture
async def engine(cfg: AppConfig) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(cfg.db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        yield client


@pytest_asyncio.fixture(scope="session", autouse=True)
async def clean_stale_triggers(cfg: AppConfig) -> AsyncIterator[None]:
    """Очистить триггеры перед тестами, чтобы остаточные записи в персистентной БД не ломали тесты."""
    eng = create_async_engine(cfg.db_url)
    try:
        async with eng.begin() as c:
            await c.execute(text("DELETE FROM triggers"))
        yield
    except Exception:
        yield
    finally:
        await eng.dispose()


@pytest_asyncio.fixture(scope="session", autouse=True)
async def worker_ready(cfg: AppConfig) -> AsyncIterator[None]:
    """Прогреть lua-воркер до старта интеграционных тестов.

    На холодном стеке consumer-группа воркера и его соединение готовы не мгновенно.
    Гоняем тривиальную ``eval``-задачу через шину, пока воркер не ответит — так
    убираем гонку «задача ушла раньше готовности воркера» на медленном CI.
    """
    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
    bus = LuaBus(
        vk,
        cfg.LUA_TASK_STREAM,
        cfg.LUA_RESP_STREAM,
        default_timeout=5,
        signing_key=cfg.BUS_SIGNING_KEY,
    )
    loop = asyncio.get_event_loop()
    deadline = loop.time() + 60.0
    try:
        while True:
            try:
                res = await bus.call("eval", {"code": "return 1", "data": {}})
                if res.get("result") == 1:
                    break
            except LuaError:
                pass
            if loop.time() >= deadline:
                raise RuntimeError("lua-воркер не готов за 60s — прерываю тесты")
            await asyncio.sleep(0.5)
        yield
    finally:
        await vk.aclose()


def uniq(prefix: str) -> str:
    """Уникальный суффикс, чтобы тесты не конфликтовали на персистентной БД."""
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest_asyncio.fixture
async def new_user(http: httpx.AsyncClient):
    """Зарегистрировать нового пользователя, вернуть (login, password, tokens)."""

    async def _make(ref_code: str | None = None):
        login = uniq("user")
        pwd = "secret123"
        payload = {"login": login, "email": f"{login}@test.io", "password": pwd}
        if ref_code:
            payload["ref_code"] = ref_code
        r = await http.post("/api/v1/auth/register", json=payload)
        r.raise_for_status()
        return login, pwd, r.json()

    return _make


@pytest_asyncio.fixture
async def seed(engine: AsyncEngine, cfg: AppConfig):
    """Набор хелперов сидинга прямо в БД (возвращают созданные id)."""

    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)

    class Seeder:
        async def _bust_cache(self) -> None:
            try:
                keys = []
                async for k in vk.scan_iter(match="cache:catalog:*"):
                    keys.append(k)
                if keys:
                    await vk.delete(*keys)
            except Exception:
                pass
        async def key_service(self, price: str = "10.00", keys: int = 2) -> int:
            slug = uniq("key_svc")
            async with engine.begin() as c:
                sid = await c.scalar(
                    text(
                        "INSERT INTO services (slug,name,price,currency,delivery,params,is_active) "
                        "VALUES (:slug,'Key svc',:price,'RUB','key','{}',true) RETURNING id"
                    ),
                    {"slug": slug, "price": price},
                )
                for i in range(keys):
                    await c.execute(
                        text(
                            "INSERT INTO digi_keys (service_id,value,is_used) "
                            "VALUES (:sid,:val,false)"
                        ),
                        {
                            "sid": sid,
                            "val": SecBox(cfg.SECRETS_KEY).seal(f"KEY-{slug}-{i}"),
                        },
                    )
            await self._bust_cache()
            return sid

        async def discount_promo(
            self,
            service_id: int,
            *,
            percent: str = "10",
            max_uses: int = 1,
            per_user: int | None = None,
        ) -> str:
            """Промокод-скидка на услугу; возвращает сам код."""
            code = uniq("PROMO").upper()
            async with engine.begin() as c:
                cat_id = await c.scalar(
                    text(
                        "INSERT INTO promo_catalogs "
                        "(name,slug,kind,discount_type,value,service_id,per_user,is_active) "
                        "VALUES (:name,:slug,'discount','percent',:v,:sid,:pu,true) "
                        "RETURNING id"
                    ),
                    {
                        "name": f"Promo {code}",
                        "slug": uniq("promo_cat"),
                        "v": percent,
                        "sid": service_id,
                        "pu": per_user,
                    },
                )
                await c.execute(
                    text(
                        "INSERT INTO promocodes (code,catalog_id,max_uses,used_count,is_active) "
                        "VALUES (:code,:cat,:mu,0,true)"
                    ),
                    {"code": code, "cat": cat_id, "mu": max_uses},
                )
            return code

        async def lua_service(self, price: str = "5.00") -> int:
            slug = uniq("lua_svc")
            async with engine.begin() as c:
                script_id = await c.scalar(
                    text(
                        "INSERT INTO lua_scripts (slug,name,kind,filename,is_active) "
                        "VALUES (:slug,'demo','service','services/demo_service.lua',true) "
                        "RETURNING id"
                    ),
                    {"slug": uniq("script")},
                )
                sid = await c.scalar(
                    text(
                        "INSERT INTO services (slug,name,price,currency,delivery,lua_script_id,params,is_active) "
                        "VALUES (:slug,'Lua svc',:price,'RUB','lua',:script,'{\"message\":\"hi\"}',true) "
                        "RETURNING id"
                    ),
                    {"slug": slug, "price": price, "script": script_id},
                )
            await self._bust_cache()
            return sid

        async def lua_service_timed(
            self, price: str = "5.00", duration: int = 2
        ) -> int:
            """Срочная lua-услуга на базовом action-шаблоне (для теста истечения).

            :arg price: цена услуги.
            :arg duration: срок действия в секундах (в settings.duration).
            :return: id созданной услуги.
            """
            slug = uniq("timed_svc")
            settings = json.dumps({"duration": duration})
            async with engine.begin() as c:
                script_id = await c.scalar(
                    text(
                        "INSERT INTO lua_scripts (slug,name,kind,filename,is_active) "
                        "VALUES (:slug,'base','service','services/service_lua.lua',true) "
                        "RETURNING id"
                    ),
                    {"slug": uniq("script")},
                )
                sid = await c.scalar(
                    text(
                        "INSERT INTO services "
                        "(slug,name,price,currency,delivery,lua_script_id,params,settings,duration,is_active) "
                        "VALUES (:slug,'Timed svc',:price,'RUB','lua',:script,'{}',:settings,:dur,true) "
                        "RETURNING id"
                    ),
                    {
                        "slug": slug,
                        "price": price,
                        "script": script_id,
                        "settings": settings,
                        "dur": duration,
                    },
                )
            await self._bust_cache()
            return sid

        async def pay_provider(self, secret: str = "test-callback-secret") -> str:
            """Создать платёжного провайдера на демо-скриптах (init + callback).

            Секреты шифруются тем же ключом, что и runtime: strict SecBox
            больше не пропускает raw-значения.

            :arg secret: общий секрет для проверки подписи в демо-колбэке.
            :return: slug созданного провайдера.
            """
            slug = uniq("prov")
            sealed = SecBox(cfg.SECRETS_KEY).seal(json.dumps({"secret": secret}))
            async with engine.begin() as c:
                script_id = await c.scalar(
                    text(
                        "INSERT INTO lua_scripts "
                        "(slug,name,kind,filename,is_active,actions) "
                        "VALUES (:slug,'demo-pay','payment','payments/demo_payment.lua',"
                        'true,\'["create","callback","check","refund"]\') '
                        "RETURNING id"
                    ),
                    {"slug": uniq("pay")},
                )
                await c.execute(
                    text(
                        "INSERT INTO pay_providers "
                        "(slug,title,enabled,secrets_enc,currency,script_id,extra) "
                        "VALUES (:slug,'Demo',true,:sec,'RUB',:script,'{}')"
                    ),
                    {
                        "slug": slug,
                        "sec": sealed,
                        "script": script_id,
                    },
                )
            return slug

        async def make_admin(self, login: str) -> None:
            async with engine.begin() as c:
                await c.execute(
                    text(
                        "UPDATE accounts SET role_id=(SELECT id FROM roles WHERE name='admin') "
                        "WHERE login=:login"
                    ),
                    {"login": login},
                )

        async def verify_user(self, login: str) -> None:
            """Перевести аккаунт из guest в user (как после подтверждения email).

            Новые регистрации получают guest (см. dependencies/oauth.py,
            models/user.py) — с D3 (PLAN.md) у guest нет прав на медиа-
            загрузку вообще, поэтому тестам, проверяющим загрузку медиа
            обычным пользователем, нужен явно верифицированный аккаунт.
            """
            async with engine.begin() as c:
                await c.execute(
                    text(
                        "UPDATE accounts SET role_id=(SELECT id FROM roles WHERE key='user') "
                        "WHERE login=:login"
                    ),
                    {"login": login},
                )

    try:
        yield Seeder()
    finally:
        await vk.aclose()
