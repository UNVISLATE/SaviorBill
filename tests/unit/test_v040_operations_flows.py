"""v0.4.0 async operations: payment pipeline, service handlers, compensation, outbox."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.sql import Select

from enums import (
    Delivery,
    OperationKind,
    OperationStatus,
    PayStatus,
    PayTarget,
    PriceType,
    UsvcStatus,
)
from models.operations import OperationModel
from models.scheduled_tasks import ScheduledTaskModel
from models.service import ServiceModel
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.orders import OrderRenewRequest
from services import operation_flows, service_operations  # noqa: F401 - register handlers
from services.billing_executor import BillingExecutor
from services.trigger_events import enqueue_trigger_event as outbox_event
from utils.datetime_utils import utc_now
from lifecycle.triggers import TriggerDispatcher

pytestmark = pytest.mark.unit


def _op(**kw):
    now = datetime.now(timezone.utc)
    base = dict(
        id=1,
        account_id=1,
        actor_id=None,
        kind=OperationKind.SERVICE_RENEW,
        target_type="user_service",
        target_id=10,
        status=OperationStatus.PENDING,
        request_payload={},
        result_payload=None,
        error_code=None,
        error_message=None,
        idempotency_key=None,
        request_hash=None,
        created_at=now,
        started_at=None,
        finished_at=None,
        updated_at=now,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _payment(**kw):
    base = dict(
        id=5,
        account_id=1,
        provider="testprov",
        amount=Decimal("100.00"),
        currency="RUB",
        base_amount=Decimal("100.00"),
        base_currency="RUB",
        fx_rate=Decimal("1"),
        status=PayStatus.PENDING,
        target=PayTarget.BALANCE,
        user_svc_id=None,
        external_id=None,
        public_data={},
        private_data={},
        created_at=datetime.now(timezone.utc),
        paid_at=None,
        lua_script_version=None,
    )
    base.update(kw)
    return UserPaymentsModel(**base)


def _entity(stmt):
    if isinstance(stmt, Select):
        try:
            desc = stmt.column_descriptions
            if desc:
                return desc[0].get("entity")
        except Exception:
            return None
    return None


class State:
    def __init__(self, **kw):
        self.op = None
        self.payment = None
        self.usvc = None
        self.service = None
        self.acc = None
        self.promo = None
        self.promo_use = None
        self.promo_reservation = None
        self.added = []
        self.commits = 0
        self.rollbacks = 0
        for k, v in kw.items():
            setattr(self, k, v)


class FakeSession:
    def __init__(self, state: State):
        self.state = state

    async def scalar(self, stmt, *args, **kwargs):
        ent = _entity(stmt)
        if ent is OperationModel:
            return self.state.op
        if ent is UserPaymentsModel:
            return self.state.payment
        if ent is UserServicesModel:
            return self.state.usvc
        if ent is ServiceModel:
            return self.state.service
        if ent is UserModel:
            return self.state.acc
        return None

    async def scalars(self, stmt, *args, **kwargs):
        ent = _entity(stmt)
        rows = []
        if ent is OperationModel and self.state.op is not None:
            rows = [self.state.op]
        return SimpleNamespace(all=lambda: rows)

    async def get(self, model, pk, **kwargs):
        if model is OperationModel:
            return self.state.op
        if model is UserPaymentsModel:
            return self.state.payment
        if model is UserServicesModel:
            return self.state.usvc
        if model is ServiceModel:
            return self.state.service
        if model is UserModel:
            return self.state.acc
        return None

    def add(self, obj):
        self.state.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.state.commits += 1

    async def rollback(self):
        self.state.rollbacks += 1

    async def execute(self, stmt, *args, **kwargs):
        return SimpleNamespace(scalar_one_or_none=lambda: None)


class FakeSM:
    def __init__(self, state: State):
        self.state = state

    def __call__(self):
        return self

    async def __aenter__(self):
        return FakeSession(self.state)

    async def __aexit__(self, *args):
        return False


class FakeExecutor:
    def __init__(
        self,
        *,
        bus=None,
        pay_mngr=None,
        usvc_mngr=None,
        settings=None,
    ):
        self.vk = AsyncMock()
        self.cfg = SimpleNamespace(
            BILLING_PAY_RECHECK_AFTER=60,
            BILLING_PAY_RECHECK_MAX=3,
            BILLING_PAY_RECHECK_INTERVAL=60,
            SETTINGS_CACHE_TTL=1,
            SECRETS_KEY=None,
        )
        self.bus = bus or SimpleNamespace(call=AsyncMock(return_value={}))
        self.pay_mngr = pay_mngr
        self.usvc_mngr = usvc_mngr
        self.settings = settings or SimpleNamespace(get_int=AsyncMock(return_value=60))

    async def _pay_mngr(self, session):
        return self.pay_mngr

    async def _bus(self, session):
        return self.bus

    async def _usvc_mngr(self, session):
        return self.usvc_mngr

    def _settings_mngr(self, session):
        return self.settings


def _fake_pay_mngr():
    return SimpleNamespace(
        _provider=AsyncMock(return_value=SimpleNamespace(script_version=None)),
        _script=AsyncMock(return_value=(SimpleNamespace(), "pay.lua", 1, None)),
        _secrets=lambda prov: {},
        _release_promo_reservation=AsyncMock(),
        _cancel_unpaid_order=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_payment_create_operation_runs_lua_and_finishes(monkeypatch):
    payment = _payment()
    op = _op(
        id=1,
        kind=OperationKind.PAYMENT_CREATE,
        target_type="payment",
        target_id=5,
        request_payload={"return_url": None},
    )
    state = State(op=op, payment=payment, acc=SimpleNamespace(id=1))
    sm = FakeSM(state)
    bus = SimpleNamespace(
        call=AsyncMock(
            return_value={
                "public": {"pay_url": "https://pay.example/5"},
                "private": {"external_id": "ext-5"},
            }
        )
    )
    ex = FakeExecutor(bus=bus, pay_mngr=_fake_pay_mngr())
    monkeypatch.setattr(
        "services.operation_flows._build_payment_payload",
        lambda *a, **k: ({"script": "pay.lua"}, "run_script:test"),
    )
    recheck = AsyncMock()
    monkeypatch.setattr(
        "services.operation_flows.schedule_payment_recheck", recheck
    )
    audit = AsyncMock()
    monkeypatch.setattr("services.operation_flows.audit", audit)

    await operation_flows.run_operation(ex, sm, 1)

    assert op.status == OperationStatus.SUCCEEDED
    assert op.result_payload["payment_url"] == "https://pay.example/5"
    assert payment.public_data["pay_url"] == "https://pay.example/5"
    assert payment.external_id == "ext-5"
    assert payment.payment_url == "https://pay.example/5"
    recheck.assert_awaited_once()
    events = []
    for call in ex.vk.publish.await_args_list:
        events.append(json.loads(call.args[1])["event"])
    assert "operation.updated" in events
    assert "payment.updated" in events


@pytest.mark.asyncio
async def test_payment_create_operation_without_url_fails_and_compensates(monkeypatch):
    payment = _payment(status=PayStatus.PENDING)
    op = _op(
        id=2,
        kind=OperationKind.PAYMENT_CREATE,
        target_type="payment",
        target_id=5,
    )
    state = State(op=op, payment=payment, acc=SimpleNamespace(id=1))
    bus = SimpleNamespace(call=AsyncMock(return_value={"public": {}, "private": {}}))
    pay_mngr = _fake_pay_mngr()
    ex = FakeExecutor(bus=bus, pay_mngr=pay_mngr)
    monkeypatch.setattr(
        "services.operation_flows._build_payment_payload",
        lambda *a, **k: ({"script": "pay.lua"}, None),
    )
    monkeypatch.setattr(
        "services.operation_flows.schedule_payment_recheck", AsyncMock()
    )
    monkeypatch.setattr("services.operation_flows.audit", AsyncMock())

    await operation_flows.run_operation(ex, FakeSM(state), 2)

    assert op.status == OperationStatus.FAILED
    assert op.error_code == "no_payment_url"
    assert payment.status == PayStatus.FAILED
    assert payment.private_data["create_failed_compensated"] is True
    assert "payment URL" in payment.private_data["error"]


@pytest.mark.asyncio
async def test_payment_create_operation_unexpected_error_retries(monkeypatch):
    payment = _payment()
    op = _op(
        id=3,
        kind=OperationKind.PAYMENT_CREATE,
        target_type="payment",
        target_id=5,
    )
    state = State(op=op, payment=payment, acc=SimpleNamespace(id=1))
    bus = SimpleNamespace(call=AsyncMock(side_effect=RuntimeError("lua down")))
    ex = FakeExecutor(bus=bus, pay_mngr=_fake_pay_mngr())
    monkeypatch.setattr(
        "services.operation_flows._build_payment_payload",
        lambda *a, **k: ({"script": "pay.lua"}, None),
    )

    with pytest.raises(RuntimeError, match="lua down"):
        await operation_flows.run_operation(ex, FakeSM(state), 3)

    assert op.status == OperationStatus.PROCESSING
    assert op.error_code == "retry_error"
    assert "lua down" in op.error_message


@pytest.mark.asyncio
async def test_service_renew_failure_compensates_balance_charge(monkeypatch):
    op = _op(
        id=4,
        kind=OperationKind.SERVICE_RENEW,
        status=OperationStatus.PROCESSING,
        target_id=10,
        account_id=1,
        request_payload={
            "source": "balance",
            "charged_bonus": "5.00",
            "charged_balance": "20.00",
            "promocode_id": None,
        },
    )
    usvc = SimpleNamespace(
        id=10, account_id=1, service_id=2, price=Decimal("100.00")
    )
    acc = SimpleNamespace(
        id=1,
        login="u1",
        balance=Decimal("1.00"),
        bonus_balance=Decimal("2.00"),
    )
    state = State(op=op, usvc=usvc, acc=acc)
    ex = FakeExecutor()
    monkeypatch.setattr(
        "services.service_operations.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("services.service_operations.audit", AsyncMock())

    await operation_flows._finish_status(
        ex,
        FakeSM(state),
        4,
        status_value=OperationStatus.FAILED,
        error_code="lua_failed",
        error_message="lua boom",
    )

    assert op.status == OperationStatus.FAILED
    assert op.error_code == "lua_failed"
    assert acc.balance == Decimal("21.00")
    assert acc.bonus_balance == Decimal("7.00")


@pytest.mark.asyncio
async def test_service_auto_renew_operation_success_resets_and_emits_event(monkeypatch):
    old_exp = utc_now() + timedelta(days=1)
    op = _op(
        id=6,
        kind=OperationKind.SERVICE_AUTO_RENEW,
        status=OperationStatus.PROCESSING,
        target_id=10,
        account_id=1,
        request_payload={
            "source": "balance",
            "duration": 3600,
            "price": "100.00",
            "charged_bonus": "0",
            "charged_balance": "100.00",
            "via": "auto_renew",
        },
    )
    usvc = SimpleNamespace(
        id=10,
        account_id=1,
        service_id=2,
        status=UsvcStatus.ACTIVE,
        expires_at=old_exp,
        duration=3600,
        price=Decimal("100.00"),
        order_config={},
        pending_order_config=None,
        pending_apply_at=None,
        auto_renew_attempts=2,
        auto_renew_last_error="err",
        private_data={},
    )
    svc = SimpleNamespace(
        id=2,
        price=Decimal("100.00"),
        duration=3600,
        price_type=PriceType.FIXED,
        pricing_config={},
        delivery=Delivery.KEY,
        is_active=True,
        settings={},
    )
    acc = SimpleNamespace(id=1, login="u1", balance=Decimal("0"), bonus_balance=Decimal("0"))
    state = State(op=op, usvc=usvc, service=svc, acc=acc)
    usvc_mngr = SimpleNamespace(schedule_auto_renew_if_enabled=AsyncMock())
    ex = FakeExecutor(usvc_mngr=usvc_mngr)
    monkeypatch.setattr(
        "services.service_operations.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("services.service_operations.audit", AsyncMock())

    await operation_flows.run_operation(ex, FakeSM(state), 6)

    assert op.status == OperationStatus.SUCCEEDED
    assert usvc.expires_at == old_exp + timedelta(seconds=3600)
    assert usvc.auto_renew_attempts == 0
    assert usvc.auto_renew_last_error is None
    tasks = [o for o in state.added if isinstance(o, ScheduledTaskModel)]
    assert any(
        t.task_kind == "trigger_event"
        and t.payload.get("event") == "service.auto_renew.success"
        for t in tasks
    )
    assert any(t.task_kind == "svc_expire" for t in tasks)


@pytest.mark.asyncio
async def test_auto_renew_compensation_reschedules_and_emits_failure(monkeypatch):
    op = _op(
        id=7,
        kind=OperationKind.SERVICE_AUTO_RENEW,
        status=OperationStatus.PROCESSING,
        target_id=10,
        account_id=1,
        request_payload={
            "source": "balance",
            "price": "100.00",
            "charged_bonus": "0",
            "charged_balance": "100.00",
        },
    )
    usvc = SimpleNamespace(
        id=10,
        account_id=1,
        service_id=2,
        price=Decimal("100.00"),
        auto_renew_attempts=0,
        auto_renew_last_error=None,
        expires_at=utc_now() + timedelta(hours=20),
    )
    acc = SimpleNamespace(
        id=1, login="u1", balance=Decimal("0"), bonus_balance=Decimal("0")
    )
    state = State(op=op, usvc=usvc, acc=acc)
    ex = FakeExecutor()
    monkeypatch.setattr(
        "services.service_operations.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("services.service_operations.audit", AsyncMock())
    reschedule = AsyncMock()
    monkeypatch.setattr(
        "services.service_operations.schedule_auto_renew", reschedule
    )

    await operation_flows._finish_status(
        ex,
        FakeSM(state),
        7,
        status_value=OperationStatus.FAILED,
        error_code="lua_failed",
        error_message="boom",
    )

    assert op.status == OperationStatus.FAILED
    assert acc.balance == Decimal("100.00")
    assert usvc.auto_renew_attempts == 1
    assert usvc.auto_renew_last_error == "operation_failed"
    reschedule.assert_awaited_once()
    tasks = [o for o in state.added if isinstance(o, ScheduledTaskModel)]
    assert any(
        t.task_kind == "trigger_event"
        and t.payload.get("event") == "service.auto_renew.failed"
        for t in tasks
    )


@pytest.mark.asyncio
async def test_service_upgrade_operation_applies_new_config(monkeypatch):
    op = _op(
        id=8,
        kind=OperationKind.SERVICE_UPGRADE,
        status=OperationStatus.PROCESSING,
        target_id=10,
        account_id=1,
        request_payload={
            "source": "balance",
            "new_config": {"tier": {"code": "pro"}, "settings": {}},
            "new_price": "200.00",
            "old_config": {"tier": {"code": "basic"}},
            "old_price": "100.00",
        },
    )
    usvc = SimpleNamespace(
        id=10,
        account_id=1,
        service_id=2,
        status=UsvcStatus.ACTIVE,
        expires_at=utc_now() + timedelta(days=1),
        duration=3600,
        price=Decimal("100.00"),
        order_config={"tier": {"code": "basic"}},
        pending_order_config=None,
        pending_apply_at=None,
        private_data={},
    )
    svc = SimpleNamespace(
        id=2,
        price=Decimal("100.00"),
        duration=3600,
        price_type=PriceType.TIERED,
        pricing_config={},
        delivery=Delivery.KEY,
        is_active=True,
        settings={},
    )
    acc = SimpleNamespace(id=1, login="u1", balance=Decimal("0"), bonus_balance=Decimal("0"))
    state = State(op=op, usvc=usvc, service=svc, acc=acc)
    ex = FakeExecutor(usvc_mngr=SimpleNamespace(schedule_auto_renew_if_enabled=AsyncMock()))
    monkeypatch.setattr(
        "services.service_operations.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("services.service_operations.audit", AsyncMock())

    await operation_flows.run_operation(ex, FakeSM(state), 8)

    assert op.status == OperationStatus.SUCCEEDED
    assert usvc.order_config == {"tier": {"code": "pro"}, "settings": {}}
    assert usvc.price == Decimal("200.00")
    tasks = [o for o in state.added if isinstance(o, ScheduledTaskModel)]
    assert any(t.task_kind == "svc_expire" for t in tasks)


@pytest.mark.asyncio
async def test_enqueue_trigger_event_writes_transactional_outbox(monkeypatch):
    captured: dict = {}

    async def _upsert(self, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("services.trigger_events.ScheduledTasksMngr.upsert", _upsert)
    await outbox_event(
        AsyncMock(),
        "order.created",
        {"order": {"id": 1}},
        event_id="order:1:created",
    )

    assert captured["dedup_key"] == "trg:order:1:created"
    assert captured["task_kind"] == "trigger_event"
    assert captured["ref_id"] is None
    assert captured["payload"] == {
        "event": "order.created",
        "ctx": {"order": {"id": 1}},
        "event_id": "order:1:created",
    }


@pytest.mark.asyncio
async def test_exec_trigger_event_propagates_action_failure_for_retry():
    dispatcher = SimpleNamespace(fire=AsyncMock(return_value=0))
    ex = FakeExecutor()
    ex._dispatcher = AsyncMock(return_value=dispatcher)
    ex._bus = AsyncMock(return_value=None)
    state = State()
    sm = FakeSM(state)

    await BillingExecutor.exec_trigger_event(ex, sm, {"event": "x", "ctx": {"a": 1}})
    dispatcher.fire.assert_awaited_once_with("x", {"a": 1}, raise_on_failure=True)
    assert state.commits == 1

    dispatcher.fire = AsyncMock(side_effect=RuntimeError("action failed"))
    with pytest.raises(RuntimeError, match="action failed"):
        await BillingExecutor.exec_trigger_event(
            ex, sm, {"event": "x", "ctx": {}}
        )


@pytest.mark.asyncio
async def test_trigger_dispatcher_strict_mode_raises_on_failed_action():
    action = SimpleNamespace(run=AsyncMock(return_value=False))
    triggers = SimpleNamespace(s=None, by_event=AsyncMock(return_value=[]))
    dispatcher = TriggerDispatcher(triggers, {"lua": action})
    row = SimpleNamespace(id=1, cond={}, action="lua", config={})

    assert await dispatcher.fire("evt", {}, rows=[row]) == 0
    with pytest.raises(RuntimeError, match="trigger delivery failed"):
        await dispatcher.fire("evt", {}, rows=[row], raise_on_failure=True)


@pytest.mark.asyncio
async def test_delivery_operation_terminal_transitions_are_guarded():
    op = _op(id=77, kind=OperationKind.SERVICE_CREATE, target_type="user_service", target_id=10)
    state = State(op=op)
    ex = BillingExecutor(AsyncMock(), SimpleNamespace())
    session = FakeSession(state)

    touched = await ex._mark_delivery_operation_processing(session, 77)
    assert touched is op
    assert op.status == OperationStatus.PROCESSING
    assert op.started_at is not None

    done = await ex._finish_delivery_operation(
        session,
        77,
        status=OperationStatus.SUCCEEDED,
        result_payload={"order_id": 10, "status": "active"},
    )
    assert done is op
    assert op.status == OperationStatus.SUCCEEDED
    assert op.finished_at is not None

    ignored = await ex._finish_delivery_operation(
        session,
        77,
        status=OperationStatus.FAILED,
        error_code="late",
    )
    assert ignored is None
    assert op.status == OperationStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_renew_endpoint_idempotency_returns_existing_operation_without_charge(monkeypatch):
    from api.v1.user.services import renew_user_service
    from schemas.operations import Operation

    body = OrderRenewRequest()
    req_hash = __import__("services.operations", fromlist=["hash_operation_request"]).hash_operation_request(
        {"service_id": 10, **body.model_dump(mode="json")}
    )
    existing = _op(
        id=42,
        kind=OperationKind.SERVICE_RENEW,
        target_id=10,
        idempotency_key="idem-key-12345",
        request_hash=req_hash,
    )
    monkeypatch.setattr(
        "api.v1.user.services.find_operation_by_idempotency",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(
        "api.v1.user.services.Operation.from_model",
        lambda m: SimpleNamespace(id=m.id),
    )
    lock = AsyncMock()
    monkeypatch.setattr("api.v1.user.services.lock_account", lock)
    session = AsyncMock()
    usvc_mngr = SimpleNamespace(s=session)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(valkey=None, settings=SimpleNamespace(PROMO_RESERVATION_TTL_SEC=600)))
    )
    response = SimpleNamespace(headers={})

    result = await renew_user_service(
        service_id=10,
        body=body,
        request=request,
        response=response,
        idempotency_key="idem-key-12345",
        acc=SimpleNamespace(id=1),
        usvc_mngr=usvc_mngr,
        svc_mngr=SimpleNamespace(s=session),
        promo_mngr=SimpleNamespace(),
    )

    assert result.id == 42
    assert response.headers["Location"] == "/api/v1/user/operations/42"
    lock.assert_awaited_once()
    session.scalar.assert_not_awaited()
    session.commit.assert_not_awaited()
