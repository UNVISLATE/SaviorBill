"""Проверка доступности действия check у платёжного скрипта."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import models.admin_tasks as admin_tasks_module
import services.billing_executor as billing_executor_module
from dependencies.payment import PayMngr
from enums import PayStatus, PayTarget, UsvcStatus
from services.billing_executor import BillingExecutor

pytestmark = pytest.mark.unit


def _mngr(script: SimpleNamespace | None) -> PayMngr:
    session = AsyncMock()
    session.get = AsyncMock(return_value=script)
    mngr = PayMngr(session=session, bus=MagicMock(), box=MagicMock())
    mngr._provider = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(script_id=7)
    )
    return mngr


def _executor(vk, cfg) -> BillingExecutor:
    cfg.BILLING_PAY_RECHECK_MAX = getattr(cfg, "BILLING_PAY_RECHECK_MAX", 5)
    cfg.BILLING_PAY_RECHECK_INTERVAL = getattr(
        cfg, "BILLING_PAY_RECHECK_INTERVAL", 300
    )
    cfg.BILLING_PAY_RECHECK_AFTER = getattr(cfg, "BILLING_PAY_RECHECK_AFTER", 900)
    executor = BillingExecutor(vk=vk, cfg=cfg)
    executor._settings_mngr = MagicMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(
            get_int=AsyncMock(side_effect=lambda _key, default: default)
        )
    )
    return executor


def test_recheck_delay_uses_config() -> None:
    mngr = PayMngr(
        session=AsyncMock(),
        bus=MagicMock(),
        box=MagicMock(),
        cfg=SimpleNamespace(BILLING_PAY_RECHECK_AFTER=42),
    )
    assert mngr._recheck_after_seconds() == 42


def test_recheck_delay_requires_config() -> None:
    mngr = PayMngr(session=AsyncMock(), bus=MagicMock(), box=MagicMock())
    with pytest.raises(RuntimeError):
        mngr._recheck_after_seconds()


def test_recheck_delay_uses_admin_setting_override() -> None:
    mngr = PayMngr(
        session=AsyncMock(),
        bus=MagicMock(),
        box=MagicMock(),
        cfg=SimpleNamespace(BILLING_PAY_RECHECK_AFTER=900),
        recheck_after_sec=120,
    )
    assert mngr._recheck_after_seconds() == 120


@pytest.mark.asyncio
async def test_supports_action_when_check_is_declared() -> None:
    mngr = _mngr(
        SimpleNamespace(
            is_active=True,
            actions=["create", "callback", "check"],
        )
    )
    assert await mngr.supports_action("demo", "check") is True


@pytest.mark.asyncio
async def test_supports_action_without_check_or_inactive_script() -> None:
    mngr = _mngr(
        SimpleNamespace(
            is_active=True,
            actions=["create", "callback"],
        )
    )
    assert await mngr.supports_action("demo", "check") is False

    mngr = _mngr(
        SimpleNamespace(
            is_active=False,
            actions=["create", "callback", "check"],
        )
    )
    assert await mngr.supports_action("demo", "check") is False


@pytest.mark.asyncio
async def test_recheck_without_check_action_routes_to_review(monkeypatch) -> None:
    vk = AsyncMock()
    cfg = SimpleNamespace(BILLING_ATTEMPTS_KEY="billing:pay_attempts")
    executor = _executor(vk, cfg)

    payment = SimpleNamespace(
        id=42,
        provider="demo",
        status=PayStatus.PENDING,
        private_data={},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    fake_mngr = SimpleNamespace(supports_action=AsyncMock(return_value=False))
    executor._pay_mngr = AsyncMock(return_value=fake_mngr)  # type: ignore[method-assign]

    opened: dict = {}

    class FakeTasksMngr:
        def __init__(self, session, vk=None):
            opened["session"] = session
            opened["vk"] = vk

        async def open(self, **kwargs):
            opened["kwargs"] = kwargs

    monkeypatch.setattr(admin_tasks_module, "AdminTasksMngr", FakeTasksMngr)
    monkeypatch.setattr(billing_executor_module, "audit", AsyncMock())

    await executor.exec_pay_recheck(session, payment.id)

    assert payment.status == PayStatus.REVIEW
    assert payment.private_data["review_reason"] == "check_unsupported"
    assert opened["kwargs"]["payload"] == {"reason": "check_unsupported"}
    vk.hdel.assert_awaited_once_with("billing:pay_attempts", str(payment.id))


@pytest.mark.asyncio
async def test_capability_error_routes_to_review(monkeypatch) -> None:
    vk = AsyncMock()
    cfg = SimpleNamespace(BILLING_ATTEMPTS_KEY="billing:pay_attempts")
    executor = _executor(vk, cfg)

    payment = SimpleNamespace(
        id=45,
        provider="missing",
        status=PayStatus.PENDING,
        private_data={},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    fake_mngr = SimpleNamespace(
        supports_action=AsyncMock(
            side_effect=HTTPException(404, "payment provider not found")
        )
    )
    executor._pay_mngr = AsyncMock(return_value=fake_mngr)  # type: ignore[method-assign]

    opened: dict = {}

    class FakeTasksMngr:
        def __init__(self, session, vk=None):
            pass

        async def open(self, **kwargs):
            opened["kwargs"] = kwargs

    monkeypatch.setattr(admin_tasks_module, "AdminTasksMngr", FakeTasksMngr)
    monkeypatch.setattr(billing_executor_module, "audit", AsyncMock())

    await executor.exec_pay_recheck(session, payment.id)

    assert payment.status == PayStatus.REVIEW
    assert payment.private_data["review_reason"] == "check_error"
    assert "payment provider not found" in payment.private_data["check_error"]
    assert opened["kwargs"]["payload"] == {"reason": "check_error"}
    assert "payment provider not found" in opened["kwargs"]["last_error"]
    vk.hdel.assert_awaited_once_with("billing:pay_attempts", str(payment.id))


@pytest.mark.asyncio
async def test_transient_capability_error_is_not_reviewed() -> None:
    vk = AsyncMock()
    cfg = SimpleNamespace(BILLING_ATTEMPTS_KEY="billing:pay_attempts")
    executor = _executor(vk, cfg)

    payment = SimpleNamespace(
        id=46,
        provider="demo",
        status=PayStatus.PENDING,
        private_data={},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    fake_mngr = SimpleNamespace(
        supports_action=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    executor._pay_mngr = AsyncMock(return_value=fake_mngr)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="database unavailable"):
        await executor.exec_pay_recheck(session, payment.id)

    assert payment.status == PayStatus.PENDING
    vk.hdel.assert_not_awaited()


@pytest.mark.asyncio
async def test_recheck_error_routes_to_review(monkeypatch) -> None:
    vk = AsyncMock()
    vk.hincrby = AsyncMock(return_value=5)
    cfg = SimpleNamespace(
        BILLING_ATTEMPTS_KEY="billing:pay_attempts",
        BILLING_PAY_RECHECK_MAX=5,
        BILLING_PAY_RECHECK_INTERVAL=300,
    )
    executor = _executor(vk, cfg)

    payment = SimpleNamespace(
        id=44,
        provider="demo",
        status=PayStatus.PENDING,
        private_data={},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    fake_mngr = SimpleNamespace(
        supports_action=AsyncMock(return_value=True),
        recheck=AsyncMock(side_effect=RuntimeError("provider timeout")),
    )
    executor._pay_mngr = AsyncMock(return_value=fake_mngr)  # type: ignore[method-assign]

    opened: dict = {}

    class FakeTasksMngr:
        def __init__(self, session, vk=None):
            opened["called"] = True

        async def open(self, **kwargs):
            opened["kwargs"] = kwargs

    monkeypatch.setattr(admin_tasks_module, "AdminTasksMngr", FakeTasksMngr)
    monkeypatch.setattr(billing_executor_module, "audit", AsyncMock())

    await executor.exec_pay_recheck(session, payment.id)

    assert payment.status == PayStatus.REVIEW
    assert payment.private_data["review_reason"] == "check_error"
    assert payment.private_data["check_error"] == "provider timeout"
    assert opened["kwargs"]["payload"] == {"reason": "check_error"}
    assert opened["kwargs"]["last_error"] == "provider timeout"


@pytest.mark.asyncio
async def test_recheck_unpaid_cancels_without_review(monkeypatch) -> None:
    vk = AsyncMock()
    vk.hincrby = AsyncMock(return_value=5)
    cfg = SimpleNamespace(
        BILLING_ATTEMPTS_KEY="billing:pay_attempts",
        BILLING_PAY_RECHECK_MAX=5,
        BILLING_PAY_RECHECK_INTERVAL=300,
    )
    executor = _executor(vk, cfg)

    payment = SimpleNamespace(
        id=43,
        provider="demo",
        status=PayStatus.PENDING,
        private_data={},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)

    async def fake_recheck(row):
        row.private_data["check_result"] = "unpaid"
        return row

    fake_mngr = SimpleNamespace(
        supports_action=AsyncMock(return_value=True),
        recheck=AsyncMock(side_effect=fake_recheck),
        cancel_unpaid=AsyncMock(
            side_effect=lambda row: setattr(row, "status", PayStatus.CANCELLED)
        ),
    )
    executor._pay_mngr = AsyncMock(return_value=fake_mngr)  # type: ignore[method-assign]

    opened: dict = {}

    class FakeTasksMngr:
        def __init__(self, session, vk=None):
            opened["called"] = True

        async def open(self, **kwargs):
            opened["kwargs"] = kwargs

    monkeypatch.setattr(admin_tasks_module, "AdminTasksMngr", FakeTasksMngr)
    monkeypatch.setattr(billing_executor_module, "audit", AsyncMock())

    await executor.exec_pay_recheck(session, payment.id)

    assert payment.status == PayStatus.CANCELLED
    fake_mngr.cancel_unpaid.assert_awaited_once_with(payment)
    assert "kwargs" not in opened
    vk.hdel.assert_awaited_once_with("billing:pay_attempts", str(payment.id))


@pytest.mark.asyncio
async def test_cancel_unpaid_cancels_pending_order_and_releases_keys(
    monkeypatch,
) -> None:
    payment = SimpleNamespace(
        id=46,
        account_id=1,
        target=PayTarget.SERVICE,
        user_svc_id=7,
        status=PayStatus.PENDING,
        amount=Decimal("10.00"),
        currency="RUB",
        private_data={},
    )
    usvc = SimpleNamespace(
        id=7,
        service_id=3,
        status=UsvcStatus.PENDING,
        error=None,
        private_data={},
    )
    session = AsyncMock()
    async def _get(model, pk, **kw):
        if getattr(model, "__name__", "") == "UserServicesModel":
            return usvc
        return None
    session.get = AsyncMock(side_effect=_get)
    session.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    session.flush = AsyncMock()
    monkeypatch.setattr(
        "services.trigger_events.enqueue_trigger_event", AsyncMock()
    )

    released: dict = {}

    class FakeKeysMngr:
        def __init__(self, session, box):
            pass

        async def release_for_order(self, order_id):
            released["order_id"] = order_id
            return []

    import models.service_keys as service_keys_module

    monkeypatch.setattr(service_keys_module, "ServiceKeysMngr", FakeKeysMngr)
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())

    await mngr.cancel_unpaid(payment)

    assert payment.status == PayStatus.CANCELLED
    assert usvc.status == UsvcStatus.CANCELLED
    assert usvc.error == "payment_unpaid"
    assert released == {"order_id": 7}
