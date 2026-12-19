"""Админ: операционная очередь (REVIEW, REFUNDING, STOP, выдача)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from enums import PayAction, PayTarget, UsvcStatus
from models.admin_tasks import AdminTaskModel, AdminTasksMngr
from models.operations import OperationModel
from models.payment_providers import PaymentProvidersModel
from models.service import ServiceModel
from models.system_scripts import SystemScriptsModel
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.admin_task import AdminTask, AdminTaskIgnore, AdminTaskResolve
from schemas.operations import OperationAdmin
from schemas.page import Page
from security.rbac import has_perm
from services.audit import audit

router = APIRouter()

_ACTIVE = ("open", "in_progress")


async def _enrich_tasks(
    session: AsyncSession, rows: list[AdminTaskModel]
) -> list[AdminTask]:
    """Добавить в задачи контекст платежа/заказа/пользователя для таблицы."""
    payment_ids = {t.ref_id for t in rows if t.ref_type == "payment" and t.ref_id}
    payments = {
        p.id: p
        for p in (
            await session.scalars(
                select(UserPaymentsModel).where(UserPaymentsModel.id.in_(payment_ids))
            )
        ).all()
    } if payment_ids else {}

    provider_slugs = {p.provider for p in payments.values()}
    providers = {
        p.slug: p
        for p in (
            await session.scalars(
                select(PaymentProvidersModel).where(
                    PaymentProvidersModel.slug.in_(provider_slugs)
                )
            )
        ).all()
    } if provider_slugs else {}

    script_ids = {p.script_id for p in providers.values() if p.script_id}
    scripts = {
        s.id: s
        for s in (
            await session.scalars(
                select(SystemScriptsModel).where(SystemScriptsModel.id.in_(script_ids))
            )
        ).all()
    } if script_ids else {}

    usvc_ids = {t.ref_id for t in rows if t.ref_type == "user_service" and t.ref_id}
    usvc_ids.update(p.user_svc_id for p in payments.values() if p.user_svc_id)
    usvcs = {
        u.id: u
        for u in (
            await session.scalars(
                select(UserServicesModel).where(UserServicesModel.id.in_(usvc_ids))
            )
        ).all()
    } if usvc_ids else {}

    service_ids = {u.service_id for u in usvcs.values()}
    services = {
        s.id: s
        for s in (
            await session.scalars(
                select(ServiceModel).where(ServiceModel.id.in_(service_ids))
            )
        ).all()
    } if service_ids else {}

    account_ids = {u.account_id for u in usvcs.values()}
    account_ids.update(p.account_id for p in payments.values())
    account_ids.update(t.handled_by for t in rows if t.handled_by)
    accounts = {
        a.id: a
        for a in (
            await session.scalars(
                select(UserModel).where(UserModel.id.in_(account_ids))
            )
        ).all()
    } if account_ids else {}

    out: list[AdminTask] = []
    for task in rows:
        item = AdminTask.from_model(task)
        if not item.last_error and isinstance(task.payload, dict):
            payload_error = task.payload.get("error")
            if payload_error:
                item.last_error = str(payload_error)[:512]
        if task.handled_by:
            handler = accounts.get(task.handled_by)
            item.handled_by_login = handler.login if handler else None
        payment: UserPaymentsModel | None = None
        if task.ref_type == "payment" and task.ref_id:
            payment = payments.get(task.ref_id)
            if payment is not None:
                private = payment.private_data or {}
                if not item.last_error:
                    raw_error = (
                        private.get("check_error")
                        or private.get("fulfillment_error")
                        or private.get("refund_error")
                        or private.get("provider_error")
                    )
                    if raw_error:
                        item.last_error = str(raw_error)[:512]
                item.payment_id = payment.id
                item.payment_status = payment.status
                item.payment_amount = str(payment.amount)
                item.payment_currency = payment.currency
                item.payment_provider = payment.provider
                item.payment_target = payment.target
                item.payment_created_at = payment.created_at
                item.payment_paid_at = payment.paid_at
                item.payment_base_amount = (
                    str(payment.base_amount)
                    if payment.base_amount is not None
                    else None
                )
                item.payment_base_currency = payment.base_currency
                item.payment_external_id = payment.external_id
                account = accounts.get(payment.account_id)
                item.account_id = account.id if account else payment.account_id
                item.account_login = account.login if account else None
                usvc = usvcs.get(payment.user_svc_id) if payment.user_svc_id else None
                if usvc is not None:
                    item.order_status = usvc.status
                    item.order_price = str(usvc.price)
        elif task.ref_type == "user_service" and task.ref_id:
            usvc = usvcs.get(task.ref_id)
            if usvc is not None:
                item.order_status = usvc.status
                item.order_price = str(usvc.price)
                usvc_error = getattr(usvc, "error", None)
                if not item.last_error and usvc_error:
                    item.last_error = str(usvc_error)[:512]

        usvc = usvcs.get(task.ref_id) if task.ref_type == "user_service" else None
        if usvc is None and payment is not None and payment.user_svc_id:
            usvc = usvcs.get(payment.user_svc_id)
        if usvc is not None:
            item.order_id = usvc.id
            item.service_id = usvc.service_id
            service = services.get(usvc.service_id)
            item.service_name = service.name if service else None
            account = accounts.get(usvc.account_id)
            item.account_id = account.id if account else usvc.account_id
            item.account_login = account.login if account else None

        if payment is not None:
            status_ok = payment.status in ("paid", "review")
            provider = providers.get(payment.provider)
            script = scripts.get(provider.script_id) if provider and provider.script_id else None
            supported_actions = (
                (script.actions or []) if script and script.is_active else None
            )
            supports_refund = bool(
                supported_actions is not None
                and (not supported_actions or PayAction.REFUND in supported_actions)
            )
            item.payment_provider_refund_available = bool(status_ok and supports_refund)
            item.payment_check_available = bool(
                supported_actions is not None
                and (not supported_actions or PayAction.CHECK in supported_actions)
            )
            service_active = usvc is not None and usvc.status in (
                UsvcStatus.ACTIVE,
                UsvcStatus.PROVISIONING,
            )
            item.payment_balance_refund_available = bool(
                status_ok
                and payment.target == PayTarget.SERVICE
                and not (payment.private_data or {}).get("settlement_credit")
                and not service_active
            )
        out.append(item)
    return out


def _has_required_perm(request: Request, acc: UserModel, perm: str | None) -> bool:
    if not perm:
        return True
    app_token = getattr(request.state, "app_token", None)
    if app_token is not None:
        return has_perm(app_token.perms_tree, perm)
    if acc.role is not None and acc.role.key == "owner":
        return True
    return has_perm(acc.role.perms if acc.role else None, perm)


async def _get_task_or_404(session: AsyncSession, task_id: int):
    task = await AdminTasksMngr(session).by_id(task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "operation task not found")
    return task


@router.get(
    "/jobs",
    response_model=Page[OperationAdmin],
    dependencies=[Depends(require_perm("operations.read"))],
    summary="Async operations",
    description="Durable asynchronous operations (payment/service actions) with filters.",
)
async def list_operation_jobs(
    status_filter: str | None = Query(default=None, alias="status"),
    kind: str | None = Query(default=None),
    target_type: str | None = Query(default=None),
    target_id: int | None = Query(default=None),
    account_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> Page[OperationAdmin]:
    stmt = select(OperationModel)
    if status_filter:
        statuses = tuple(s.strip() for s in status_filter.split(",") if s.strip())
        if statuses:
            stmt = stmt.where(OperationModel.status.in_(statuses))
    if kind:
        stmt = stmt.where(OperationModel.kind == kind)
    if target_type:
        stmt = stmt.where(OperationModel.target_type == target_type)
    if target_id is not None:
        stmt = stmt.where(OperationModel.target_id == target_id)
    if account_id is not None:
        stmt = stmt.where(OperationModel.account_id == account_id)
    total = int(
        await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    )
    rows = list(
        (
            await session.scalars(
                stmt.order_by(OperationModel.id.desc()).limit(limit).offset(offset)
            )
        ).all()
    )
    return Page(
        items=[OperationAdmin.from_model(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(rows) < total,
    )


@router.get(
    "/jobs/{operation_id}",
    response_model=OperationAdmin,
    dependencies=[Depends(require_perm("operations.read"))],
    summary="Async operation details",
)
async def get_operation_job(
    operation_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> OperationAdmin:
    op = await session.get(OperationModel, operation_id)
    if op is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "operation not found")
    return OperationAdmin.from_model(op)


@router.get(
    "",
    response_model=Page[AdminTask],
    dependencies=[Depends(require_perm("operations.read"))],
    summary="Operations queue",
    description="Open operational tasks that require an admin decision.",
)
async def list_operations(
    request: Request,
    status_filter: str | None = Query(
        default=None,
        alias="status",
        description="Comma-separated statuses; default open,in_progress",
    ),
    task_type: str | None = Query(default=None),
    q: str | None = Query(default=None, description="Поиск по типу/клиенту/услуге/причине"),
    sort: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> Page[AdminTask]:
    statuses = (
        tuple(s.strip() for s in status_filter.split(",") if s.strip())
        if status_filter
        else _ACTIVE
    )
    rows = await AdminTasksMngr(session).list(
        statuses=statuses,
        task_type=task_type,
        limit=500,
    )
    visible = [
        row for row in rows if _has_required_perm(request, acc, row.required_perm)
    ]
    if sort:
        desc = sort.startswith("-")
        key = sort.lstrip("-")
        if key == "created_at":
            visible.sort(key=lambda row: row.created_at, reverse=desc)
        elif key == "severity":
            order = {"critical": 0, "error": 1, "warning": 2, "info": 3}
            visible.sort(key=lambda row: order.get(row.severity, 9), reverse=desc)
        elif key == "task_type":
            visible.sort(key=lambda row: row.task_type, reverse=desc)

    items = await _enrich_tasks(session, visible)
    if q:
        needle = q.strip().lower()
        items = [
            item
            for item in items
            if needle
            in " ".join(
                str(part)
                for part in (
                    item.task_type,
                    item.account_login,
                    item.account_id,
                    item.service_name,
                    item.service_id,
                    item.payment_id,
                    item.order_id,
                    item.payload.get("reason") if item.payload else None,
                    item.last_error,
                )
                if part is not None
            ).lower()
        ]

    total = len(items)
    page = items[offset : offset + limit]
    return Page(
        items=page,
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(page) < total,
    )


@router.get(
    "/summary",
    dependencies=[Depends(require_perm("operations.read"))],
    summary="Operations queue counters",
)
async def operations_summary(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> dict[str, int]:
    rows = await AdminTasksMngr(session).list(statuses=_ACTIVE, limit=500)
    visible = [
        row for row in rows if _has_required_perm(request, acc, row.required_perm)
    ]
    return {
        "visible": len(visible),
        "open": sum(1 for row in visible if row.status == "open"),
        "in_progress": sum(1 for row in visible if row.status == "in_progress"),
        "critical": sum(
            1 for row in visible if row.severity in ("critical", "error")
        ),
    }


@router.get(
    "/{task_id}",
    response_model=AdminTask,
    dependencies=[Depends(require_perm("operations.read"))],
    summary="Operation details",
)
async def get_operation(
    request: Request,
    task_id: int,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> AdminTask:
    task = await _get_task_or_404(session, task_id)
    if not _has_required_perm(request, acc, task.required_perm):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"insufficient permissions: {task.required_perm}",
        )
    return (await _enrich_tasks(session, [task]))[0]


@router.post(
    "/{task_id}/resolve",
    response_model=AdminTask,
    dependencies=[Depends(require_perm("operations.resolve"))],
    summary="Resolve operation",
)
async def resolve_operation(
    request: Request,
    task_id: int,
    body: AdminTaskResolve,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> AdminTask:
    task = await _get_task_or_404(session, task_id)
    if task.status not in _ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "operation is already closed")
    if not _has_required_perm(request, acc, task.required_perm):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"insufficient permissions: {task.required_perm}",
        )
    await AdminTasksMngr(session, vk=request.app.state.valkey).resolve(
        task,
        actor_id=acc.id,
        resolution=body.resolution,
        notes=body.notes,
    )
    await audit(
        session,
        action="admin_task.resolve",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="admin_task",
        target_id=str(task.id),
        ip=request.client.host if request.client else None,
        meta={"task_type": task.task_type, "resolution": body.resolution},
    )
    await session.commit()
    return (await _enrich_tasks(session, [task]))[0]


@router.post(
    "/{task_id}/ignore",
    response_model=AdminTask,
    dependencies=[Depends(require_perm("operations.resolve"))],
    summary="Ignore operation",
)
async def ignore_operation(
    request: Request,
    task_id: int,
    body: AdminTaskIgnore,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> AdminTask:
    task = await _get_task_or_404(session, task_id)
    if task.status not in _ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "operation is already closed")
    if not _has_required_perm(request, acc, task.required_perm):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"insufficient permissions: {task.required_perm}",
        )
    await AdminTasksMngr(session, vk=request.app.state.valkey).ignore(
        task, actor_id=acc.id, notes=body.notes
    )
    await audit(
        session,
        action="admin_task.ignore",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="admin_task",
        target_id=str(task.id),
        ip=request.client.host if request.client else None,
        meta={"task_type": task.task_type},
    )
    await session.commit()
    return (await _enrich_tasks(session, [task]))[0]


__all__ = ["router"]
