"""Админ: операционная очередь (REVIEW, REFUNDING, STOP, выдача)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from models.admin_tasks import AdminTasksMngr
from models.user import UserModel
from schemas.admin_task import AdminTask, AdminTaskIgnore, AdminTaskResolve
from security.rbac import has_perm
from services.audit import audit

router = APIRouter()

_ACTIVE = ("open", "in_progress")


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
    "",
    response_model=list[AdminTask],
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
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(get_current_acc),
) -> list[AdminTask]:
    statuses = (
        tuple(s.strip() for s in status_filter.split(",") if s.strip())
        if status_filter
        else _ACTIVE
    )
    rows = await AdminTasksMngr(session).list(
        statuses=statuses,
        task_type=task_type,
        limit=limit,
        offset=offset,
    )
    return [
        AdminTask.from_model(row)
        for row in rows
        if _has_required_perm(request, acc, row.required_perm)
    ]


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
    return AdminTask.from_model(task)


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
    await AdminTasksMngr(session).resolve(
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
    return AdminTask.from_model(task)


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
    await AdminTasksMngr(session).ignore(task, actor_id=acc.id, notes=body.notes)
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
    return AdminTask.from_model(task)


__all__ = ["router"]
